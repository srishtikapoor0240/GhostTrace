"""A dependency-free starter implementation of the GhostTrace monitoring MVP."""

import json
import math
import random
import statistics
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
BASELINE_SAMPLES = 20
SUSTAINED_SAMPLES = 3
DEVIATION_FRACTION = 0.30


def utc_now():
    return datetime.now(timezone.utc)


def isoformat(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def robust_profile(values):
    """Return a median/MAD baseline and an upper bound for rising regressions."""
    if not values:
        return None
    median = statistics.median(values)
    deviations = [abs(value - median) for value in values]
    mad = statistics.median(deviations)
    upper = median + max(mad * 3, abs(median) * DEVIATION_FRACTION)
    return {"median": round(median, 2), "upper": round(upper, 2)}


class GhostTraceStore:
    def __init__(self):
        self.lock = threading.RLock()
        self.records = []
        self.alerts = []
        self.reset_demo()

    def reset_demo(self):
        with self.lock:
            self.records = []
            self.alerts = []
            random.seed(12)
            now = utc_now() - timedelta(minutes=39)
            for index in range(40):
                timestamp = now + timedelta(minutes=index)
                memory = 225 + index * 0.55 + random.uniform(-4, 4)
                latency = 118 + random.uniform(-12, 12)
                if index >= 37:
                    memory += (index - 36) * 75
                    latency += (index - 36) * 75
                self.records.append(
                    {
                        "timestamp": isoformat(timestamp),
                        "metric": "memory_mb",
                        "value": round(memory, 2),
                        "endpoint": "process",
                        "status_code": None,
                        "response_bytes": None,
                    }
                )
                self.records.append(
                    {
                        "timestamp": isoformat(timestamp),
                        "metric": "latency_ms",
                        "value": round(latency, 2),
                        "endpoint": "/api/orders",
                        "status_code": 200,
                        "response_bytes": 842,
                    }
                )
            self._evaluate_all()

    def add_record(self, payload):
        metric = payload.get("metric")
        endpoint = payload.get("endpoint", "process" if metric == "memory_mb" else "/unknown")
        value = payload.get("value")
        if metric not in ("memory_mb", "latency_ms"):
            raise ValueError("metric must be 'memory_mb' or 'latency_ms'")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("value must be a number")
        if not math.isfinite(value) or value < 0:
            raise ValueError("value must be a finite, non-negative number")
        if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 200:
            raise ValueError("endpoint must be a non-empty string of at most 200 characters")

        status_code = payload.get("status_code")
        if status_code is not None and (
            isinstance(status_code, bool) or not isinstance(status_code, int) or not 100 <= status_code <= 599
        ):
            raise ValueError("status_code must be an HTTP status code from 100 to 599")
        response_bytes = payload.get("response_bytes")
        if response_bytes is not None and (
            isinstance(response_bytes, bool) or not isinstance(response_bytes, int) or response_bytes < 0
        ):
            raise ValueError("response_bytes must be a non-negative integer")

        record = {
            "timestamp": isoformat(utc_now()),
            "metric": metric,
            "value": round(float(value), 2),
            "endpoint": endpoint.strip(),
            "status_code": status_code,
            "response_bytes": response_bytes,
        }
        with self.lock:
            self.records.append(record)
            self._evaluate_series(metric, endpoint.strip())
        return record

    def _series(self, metric, endpoint):
        return [
            record
            for record in self.records
            if record["metric"] == metric and record["endpoint"] == endpoint
        ]

    def _evaluate_all(self):
        keys = {(record["metric"], record["endpoint"]) for record in self.records}
        for metric, endpoint in keys:
            self._evaluate_series(metric, endpoint)

    def _evaluate_series(self, metric, endpoint):
        series = self._series(metric, endpoint)
        if len(series) < BASELINE_SAMPLES + SUSTAINED_SAMPLES:
            return
        reference = series[:-SUSTAINED_SAMPLES][-BASELINE_SAMPLES:]
        profile = robust_profile([record["value"] for record in reference])
        recent = series[-SUSTAINED_SAMPLES:]
        if not profile or not all(record["value"] > profile["upper"] for record in recent):
            return

        existing = next(
            (
                alert
                for alert in self.alerts
                if alert["metric"] == metric
                and alert["endpoint"] == endpoint
                and alert["status"] == "active"
            ),
            None,
        )
        if existing:
            return
        observed = recent[-1]["value"]
        deviation = ((observed - profile["median"]) / profile["median"] * 100) if profile["median"] else 0
        self.alerts.insert(
            0,
            {
                "id": str(uuid4()),
                "metric": metric,
                "endpoint": endpoint,
                "started_at": recent[0]["timestamp"],
                "status": "active",
                "severity": "high" if deviation >= 75 else "medium",
                "baseline": profile["median"],
                "threshold": profile["upper"],
                "observed": observed,
                "deviation_pct": round(deviation, 1),
                "evidence": recent,
            },
        )

    def dashboard(self):
        with self.lock:
            memory = self._series("memory_mb", "process")[-40:]
            latency = self._series("latency_ms", "/api/orders")[-40:]
            memory_profile = robust_profile(
                [record["value"] for record in memory[:-SUSTAINED_SAMPLES][-BASELINE_SAMPLES:]]
            )
            latency_profile = robust_profile(
                [record["value"] for record in latency[:-SUSTAINED_SAMPLES][-BASELINE_SAMPLES:]]
            )
            return {
                "metrics": {"memory_mb": memory, "latency_ms": latency},
                "baselines": {"memory_mb": memory_profile, "latency_ms": latency_profile},
                "alerts": list(self.alerts),
                "summary": {
                    "memory_mb": memory[-1]["value"] if memory else None,
                    "latency_ms": latency[-1]["value"] if latency else None,
                    "alert_count": sum(alert["status"] == "active" for alert in self.alerts),
                    "samples": len(self.records),
                },
            }

    def list_metrics(self, count=100):
        with self.lock:
            return list(reversed(self.records[-count:]))


STORE = GhostTraceStore()


class GhostTraceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/dashboard":
            return self._json_response(200, STORE.dashboard())
        if path == "/api/metrics":
            return self._json_response(200, {"metrics": STORE.list_metrics()})
        if path == "/api/alerts":
            return self._json_response(200, {"alerts": STORE.dashboard()["alerts"]})
        if path == "/":
            return self._static_response("index.html", "text/html; charset=utf-8")
        if path == "/app.js":
            return self._static_response("app.js", "text/javascript; charset=utf-8")
        if path == "/styles.css":
            return self._static_response("styles.css", "text/css; charset=utf-8")
        return self._json_response(404, {"error": "Not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/demo/reset":
            STORE.reset_demo()
            return self._json_response(200, {"ok": True})
        if path != "/api/metrics":
            return self._json_response(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16_384:
                raise ValueError("request body must be between 1 and 16384 bytes")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("request body must be a JSON object")
            record = STORE.add_record(payload)
        except (ValueError, json.JSONDecodeError) as error:
            return self._json_response(400, {"error": str(error)})
        return self._json_response(201, {"metric": record})

    def _json_response(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _static_response(self, filename, content_type):
        body = (ROOT / "static" / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        print("%s - %s" % (self.address_string(), format_string % args))


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 8000), GhostTraceHandler)
    print("GhostTrace is running at http://127.0.0.1:8000")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping GhostTrace.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
