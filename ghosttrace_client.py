"""Low-overhead WSGI instrumentation and batched GhostTrace telemetry client."""

import json
import logging
import os
import queue
import sys
import threading
import time
import tracemalloc
from urllib.error import URLError
from urllib.request import Request, urlopen

try:
    import resource
except ImportError:
    resource = None


LOGGER = logging.getLogger("ghosttrace.agent")


class TelemetryAgent:
    def __init__(
        self,
        gateway_url=None,
        service=None,
        memory_interval=None,
        flush_interval=None,
        batch_size=None,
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
        self.memory_interval = max(float(memory_interval), 0.1)
        self.flush_interval = max(float(flush_interval), 0.05)
        self.batch_size = max(int(batch_size), 1)
        self.timeout = max(float(timeout), 0.1)
        self._queue = queue.Queue(maxsize=5000)
        self._stopping = threading.Event()
        self._dropped = 0
        self._uses_tracemalloc = resource is None
        if self._uses_tracemalloc and not tracemalloc.is_tracing():
            tracemalloc.start(1)
        self._worker = threading.Thread(
            target=self._run, name="ghosttrace-telemetry", daemon=True
        )
        self._worker.start()

    def record_request(self, endpoint, duration_ms, status_code, response_bytes):
        self._enqueue(
            {
                "metric": "latency_ms",
                "value": round(max(float(duration_ms), 0.0), 3),
                "endpoint": endpoint,
                "status_code": status_code,
                "response_bytes": response_bytes,
            }
        )

    def _enqueue(self, metric):
        metric["service"] = self.service
        try:
            self._queue.put_nowait(metric)
        except queue.Full:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 100 == 0:
                LOGGER.warning("Telemetry queue full; %s readings dropped", self._dropped)

    def _memory_reading(self):
        if resource is not None:
            peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            rss_bytes = peak_rss if sys.platform == "darwin" else peak_rss * 1024
            memory_kind = "python_peak_rss"
        else:
            current_bytes, _ = tracemalloc.get_traced_memory()
            rss_bytes = current_bytes
            memory_kind = "python_tracemalloc_current"
        self._enqueue(
            {
                "metric": "memory_mb",
                "value": rss_bytes / (1024 * 1024),
                "endpoint": "process",
                "memory_kind": memory_kind,
            }
        )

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
        except (URLError, TimeoutError, OSError) as error:
            LOGGER.warning("Could not send telemetry batch to GhostTrace: %s", error)

    def _run(self):
        pending = []
        next_memory = time.monotonic() + self.memory_interval
        next_flush = time.monotonic() + self.flush_interval
        while not self._stopping.is_set() or not self._queue.empty():
            now = time.monotonic()
            timeout = max(0.01, min(next_memory - now, next_flush - now))
            try:
                pending.append(self._queue.get(timeout=timeout))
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
            if pending and (len(pending) >= self.batch_size or now >= next_flush):
                self._send(pending)
                pending = []
                next_flush = now + self.flush_interval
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
                )

        return measured_response()


def instrument_wsgi(application, agent):
    return WSGITelemetryMiddleware(application, agent)
