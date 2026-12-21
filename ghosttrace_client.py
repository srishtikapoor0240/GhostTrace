"""Low-overhead WSGI instrumentation and batched GhostTrace telemetry client."""

import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tracemalloc
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

try:
    import resource
except ImportError:
    resource = None


LOGGER = logging.getLogger("ghosttrace.agent")
_UUID_SEGMENT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def normalize_endpoint(endpoint):
    normalized = []
    for segment in endpoint.split("/"):
        is_identifier = (
            segment.isdigit()
            or bool(_UUID_SEGMENT.fullmatch(segment))
            or (
                len(segment) >= 16
                and all(char in "0123456789abcdefABCDEF" for char in segment)
            )
            or (
                len(segment) >= 8
                and any(char.isdigit() for char in segment)
                and all(char.isalnum() or char in "-_" for char in segment)
            )
        )
        normalized.append(":id" if is_identifier else segment)
    return "/".join(normalized)


def _utc_timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


class TelemetryAgent:
    def __init__(
        self,
        gateway_url=None,
        service=None,
        memory_interval=None,
        flush_interval=None,
        batch_size=None,
        heartbeat_interval=None,
        timeout=1.0,
    ):
        base_url = (gateway_url or os.environ.get(
            "GHOSTTRACE_URL", "http://127.0.0.1:8000"
        )).rstrip("/")
        self.metrics_url = base_url + "/api/metrics"
        self.service = service or os.environ.get(
            "GHOSTTRACE_SERVICE", "python-wsgi-app"
        )
        memory_interval = memory_interval or os.environ.get(
            "GHOSTTRACE_MEMORY_INTERVAL", "10"
        )
        flush_interval = flush_interval or os.environ.get(
            "GHOSTTRACE_FLUSH_INTERVAL", "2"
        )
        batch_size = batch_size or os.environ.get("GHOSTTRACE_BATCH_SIZE", "25")
        heartbeat_interval = heartbeat_interval or os.environ.get(
            "GHOSTTRACE_HEARTBEAT_INTERVAL", "10"
        )
        self.memory_interval = max(float(memory_interval), 0.1)
        self.flush_interval = max(float(flush_interval), 0.05)
        self.batch_size = max(int(batch_size), 1)
        self.heartbeat_interval = max(float(heartbeat_interval), 1.0)
        self.timeout = max(float(timeout), 0.1)
        self._queue = queue.Queue(maxsize=5000)
        self._stopping = threading.Event()
        self._dropped = 0
        self._request_outcomes = deque(maxlen=50)
        self._outcomes_lock = threading.Lock()
        self._uses_tracemalloc = resource is None
        if self._uses_tracemalloc and not tracemalloc.is_tracing():
            tracemalloc.start(1)
        self._worker = threading.Thread(
            target=self._run, name="ghosttrace-telemetry", daemon=True
        )
        self._worker.start()

    def record_request(
        self, endpoint, duration_ms, status_code, response_bytes, observed_at=None
    ):
        endpoint = normalize_endpoint(endpoint)
        observed_at = observed_at or _utc_timestamp()
        self._enqueue(
            {
                "metric": "latency_ms",
                "value": round(max(float(duration_ms), 0.0), 3),
                "endpoint": endpoint,
                "status_code": status_code,
                "response_bytes": response_bytes,
                "timestamp": observed_at,
            }
        )
        with self._outcomes_lock:
            self._request_outcomes.append(status_code >= 400)
            error_rate = sum(self._request_outcomes) * 100 / len(
                self._request_outcomes
            )
        self._enqueue(
            {
                "metric": "error_rate_pct",
                "value": round(error_rate, 3),
                "endpoint": "application",
                "status_code": status_code,
                "timestamp": observed_at,
            }
        )

    def _enqueue(self, metric):
        metric["service"] = self.service
        metric.setdefault("timestamp", _utc_timestamp())
        try:
            self._queue.put_nowait(metric)
        except queue.Full:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 100 == 0:
                LOGGER.warning("Telemetry queue full; %s readings dropped", self._dropped)

    def _current_rss_bytes(self):
        if sys.platform.startswith("darwin"):
            result = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(os.getpid())],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            return int(result.stdout.strip()) * 1024, "python_process_rss"
        statm = Path("/proc/self/statm")
        if statm.exists():
            resident_pages = int(statm.read_text().split()[1])
            return resident_pages * os.sysconf("SC_PAGE_SIZE"), "python_process_rss"
        if sys.platform.startswith("win"):
            if tracemalloc.is_tracing():
                current_bytes, _ = tracemalloc.get_traced_memory()
                return current_bytes, "python_tracemalloc_current"
            raise RuntimeError("current process memory measurement is unavailable")
        else:
            result = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(os.getpid())],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            return int(result.stdout.strip()) * 1024, "python_process_rss"

    def _memory_reading(self):
        try:
            current_bytes, memory_kind = self._current_rss_bytes()
        except (OSError, ValueError, subprocess.SubprocessError, IndexError) as error:
            LOGGER.warning("Could not read current process memory: %s", error)
            current_bytes = None
            memory_kind = None
        if current_bytes is not None:
            self._enqueue(
                {
                    "metric": "memory_mb",
                    "value": current_bytes / (1024 * 1024),
                    "endpoint": "process",
                    "memory_kind": memory_kind,
                }
            )

        if resource is not None:
            peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_bytes = peak_rss if sys.platform == "darwin" else peak_rss * 1024
            peak_kind = "python_peak_rss"
        else:
            _, rss_bytes = tracemalloc.get_traced_memory()
            peak_kind = "python_tracemalloc_peak"
        self._enqueue(
            {
                "metric": "memory_peak_mb",
                "value": rss_bytes / (1024 * 1024),
                "endpoint": "process",
                "memory_kind": peak_kind,
            }
        )

    def record_memory(self):
        self._memory_reading()

    def _send(self, batch):
        request = Request(
            self.metrics_url,
            data=json.dumps({"metrics": batch}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status not in (200, 201):
                    LOGGER.warning("GhostTrace rejected telemetry batch: HTTP %s", response.status)
                    return False
                return True
        except (URLError, TimeoutError, OSError) as error:
            LOGGER.warning("Could not send telemetry batch to GhostTrace: %s", error)
            return False

    def _send_heartbeat(self):
        request = Request(
            self.metrics_url.replace("/api/metrics", "/api/heartbeat"),
            data=json.dumps({"service": self.service}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status != 200:
                    LOGGER.warning(
                        "GhostTrace rejected heartbeat: HTTP %s", response.status
                    )
        except (URLError, TimeoutError, OSError) as error:
            LOGGER.warning("Could not send GhostTrace heartbeat: %s", error)

    def _run(self):
        pending = []
        retry_delay = 0.25
        retry_at = 0.0
        self.record_memory()
        next_memory = time.monotonic() + self.memory_interval
        next_flush = time.monotonic() + self.flush_interval
        next_heartbeat = time.monotonic() + self.heartbeat_interval
        while not self._stopping.is_set() or not self._queue.empty():
            now = time.monotonic()
            deadlines = [next_memory, next_flush, next_heartbeat]
            if pending:
                if len(pending) >= self.batch_size and retry_at <= now:
                    deadlines.append(now)
                else:
                    deadlines.append(max(next_flush, retry_at))
            timeout = max(0.01, min(deadlines) - now)
            try:
                if len(pending) < self.batch_size:
                    pending.append(self._queue.get(timeout=timeout))
                else:
                    self._stopping.wait(timeout)
            except queue.Empty:
                pass
            while len(pending) < self.batch_size:
                try:
                    pending.append(self._queue.get_nowait())
                except queue.Empty:
                    break

            now = time.monotonic()
            if now >= next_memory:
                self._memory_reading()
                next_memory = now + self.memory_interval
            if now >= next_heartbeat:
                self._send_heartbeat()
                next_heartbeat = now + self.heartbeat_interval
            if pending and now >= retry_at and (
                len(pending) >= self.batch_size or now >= next_flush
            ):
                if self._send(pending):
                    pending = []
                    retry_delay = 0.25
                    retry_at = 0.0
                    next_flush = now + self.flush_interval
                else:
                    retry_at = now + retry_delay
                    next_flush = retry_at
                    retry_delay = min(retry_delay * 2, 30.0)
        if pending:
            self._send(pending)

    def close(self, timeout=3.0):
        self._stopping.set()
        self._worker.join(timeout=max(timeout, 0.1))


class WSGITelemetryMiddleware:
    def __init__(self, application, agent):
        self.application = application
        self.agent = agent

    def __call__(self, environ, start_response):
        started = time.perf_counter()
        status_code = [500]
        endpoint = environ.get("PATH_INFO", "/")

        def capture_start_response(status, headers, exc_info=None):
            try:
                status_code[0] = int(status.split(" ", 1)[0])
            except (ValueError, IndexError):
                status_code[0] = 500
            return start_response(status, headers, exc_info)

        response = self.application(environ, capture_start_response)

        def measured_response():
            response_bytes = 0
            try:
                for chunk in response:
                    response_bytes += len(chunk)
                    yield chunk
            finally:
                close = getattr(response, "close", None)
                if close:
                    close()
                self.agent.record_request(
                    endpoint,
                    (time.perf_counter() - started) * 1000,
                    status_code[0],
                    response_bytes,
                    _utc_timestamp(),
                )

        return measured_response()


def instrument_wsgi(application, agent):
    return WSGITelemetryMiddleware(application, agent)
