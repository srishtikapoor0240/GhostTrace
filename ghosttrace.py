"""Local GhostTrace collector, SQLite store, baseline, and dashboard API."""

import json
import math
import os
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
DB_PATH = os.environ.get("GHOSTTRACE_DB_PATH", str(ROOT / "ghosttrace.db"))
DEFAULT_PORT = int(os.environ.get("GHOSTTRACE_PORT", "8000"))
WARMUP_SAMPLES = 5
BASELINE_SAMPLES = 20
CONFIRMATION_SAMPLES = 3
MAX_BATCH_SIZE = 100
MAX_BODY_BYTES = 64 * 1024
MAX_SERIES_ROWS = 5000
DEVIATION_FRACTION = 0.30
MAX_TRAINING_DRIFT = 0.20
DEMO_SERVICE = "GhostTrace Demo"


def utc_now():
    return datetime.now(timezone.utc)


def isoformat(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def robust_profile(values):
    if not values:
        return None
    median = statistics.median(values)
    mad = statistics.median(abs(value - median) for value in values)
    upper = median + max(mad * 3, abs(median) * DEVIATION_FRACTION)
    return {
        "median": round(median, 2),
        "mad": round(mad, 2),
        "upper": round(upper, 2),
    }


def is_stable_training_window(values):
    midpoint = len(values) // 2
    first_half = statistics.median(values[:midpoint])
    second_half = statistics.median(values[midpoint:])
    scale = max(abs(first_half), 1.0)
    return abs(second_half - first_half) / scale <= MAX_TRAINING_DRIFT


class GhostTraceStore:
    def __init__(self, db_path=None, seed_demo=True):
        self.lock = threading.RLock()
        self.db_path = db_path or DB_PATH
        self.retention_days = max(int(os.environ.get("GHOSTTRACE_RETENTION_DAYS", "30")), 1)
        self._next_retention_cleanup = 0.0
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None
        )
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        if self.db_path != ":memory:":
            self.connection.execute("PRAGMA journal_mode = WAL")
        self._create_schema()
        self._purge_expired(force=True)
        if seed_demo and self._metric_count() == 0:
            self.reset_demo()

    def _create_schema(self):
        with self.lock:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    service TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    endpoint TEXT NOT NULL,
                    status_code INTEGER,
                    response_bytes INTEGER,
                    memory_kind TEXT
                );
                CREATE INDEX IF NOT EXISTS metrics_series_idx
                    ON metrics(service, metric, endpoint, id);
                CREATE TABLE IF NOT EXISTS baselines (
                    service TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    trained_through_id INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL,
                    median REAL NOT NULL,
                    mad REAL NOT NULL,
                    upper_bound REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(service, metric, endpoint)
                );
                CREATE TABLE IF NOT EXISTS alerts (
                    id TEXT PRIMARY KEY,
                    service TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    baseline REAL NOT NULL,
                    threshold REAL NOT NULL,
                    observed REAL NOT NULL,
                    deviation_pct REAL NOT NULL,
                    evidence_json TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS alerts_active_idx
                    ON alerts(service, status, started_at);
                """
            )

    def close(self):
        with self.lock:
            self.connection.close()

    def _metric_count(self):
        row = self.connection.execute("SELECT COUNT(*) AS count FROM metrics").fetchone()
        return row["count"]

    def _purge_expired(self, force=False):
        now = time.monotonic()
        if not force and now < self._next_retention_cleanup:
            return
        cutoff = isoformat(utc_now() - timedelta(days=self.retention_days))
        with self.lock:
            self.connection.execute("DELETE FROM metrics WHERE timestamp < ?", (cutoff,))
            self.connection.execute("DELETE FROM alerts WHERE started_at < ?", (cutoff,))
            self._next_retention_cleanup = now + 3600

    def _seed_series(self, metric, endpoint, base, unit, now):
        warmup = [base * 1.8] * WARMUP_SAMPLES
        normal = [
            base + (index % 5 - 2) * unit
            for index in range(BASELINE_SAMPLES)
        ]
        anomalies = [base * 1.5, base * 1.65, base * 1.8]
        for index, value in enumerate(warmup + normal + anomalies):
            self.connection.execute(
                """
                INSERT INTO metrics
                    (timestamp, service, metric, value, endpoint, status_code,
                     response_bytes, memory_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    isoformat(now + timedelta(seconds=index * 10)),
                    DEMO_SERVICE,
                    metric,
                    round(value, 2),
                    endpoint,
                    200 if metric == "latency_ms" else None,
                    900 if metric == "latency_ms" else None,
                    "synthetic" if metric == "memory_mb" else None,
                ),
            )

    def reset_demo(self):
        with self.lock:
            self._purge_expired()
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute("DELETE FROM alerts")
                self.connection.execute("DELETE FROM baselines")
                self.connection.execute("DELETE FROM metrics")
                now = utc_now() - timedelta(minutes=5)
                self._seed_series("memory_mb", "process", 240, 1.4, now)
                self._seed_series("latency_ms", "/api/orders", 120, 1.2, now)
                self._evaluate_series(DEMO_SERVICE, "memory_mb", "process")
                self._evaluate_series(DEMO_SERVICE, "latency_ms", "/api/orders")
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    @staticmethod
    def _validate_record(payload):
        metric = payload.get("metric")
        if metric not in ("memory_mb", "latency_ms"):
            raise ValueError("metric must be 'memory_mb' or 'latency_ms'")
        value = payload.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("value must be a number")
        if not math.isfinite(value) or value < 0:
            raise ValueError("value must be a finite, non-negative number")
        default_endpoint = "process" if metric == "memory_mb" else "/unknown"
        endpoint = payload.get("endpoint", default_endpoint)
        if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 200:
            raise ValueError("endpoint must be a non-empty string of at most 200 characters")
        service = payload.get("service", "manual")
        if not isinstance(service, str) or not service.strip() or len(service) > 100:
            raise ValueError("service must be a non-empty string of at most 100 characters")
        status_code = payload.get("status_code")
        if status_code is not None and (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or not 100 <= status_code <= 599
        ):
            raise ValueError("status_code must be an HTTP status code from 100 to 599")
        response_bytes = payload.get("response_bytes")
        if response_bytes is not None and (
            isinstance(response_bytes, bool)
            or not isinstance(response_bytes, int)
            or response_bytes < 0
        ):
            raise ValueError("response_bytes must be a non-negative integer")
        memory_kind = payload.get("memory_kind")
        if memory_kind is not None and (
            not isinstance(memory_kind, str) or len(memory_kind) > 40
        ):
            raise ValueError("memory_kind must be a string of at most 40 characters")
        return {
            "timestamp": isoformat(utc_now()),
            "service": service.strip(),
            "metric": metric,
            "value": round(float(value), 3),
            "endpoint": endpoint.strip(),
            "status_code": status_code,
            "response_bytes": response_bytes,
            "memory_kind": memory_kind,
        }

    def add_metrics(self, payloads):
        if not isinstance(payloads, list) or not payloads:
            raise ValueError("metrics must be a non-empty list")
        if len(payloads) > MAX_BATCH_SIZE:
            raise ValueError("a batch may contain at most 100 metrics")
        records = []
        for payload in payloads:
            if not isinstance(payload, dict):
                raise ValueError("each metric must be a JSON object")
            records.append(self._validate_record(payload))

        with self.lock:
            self._purge_expired()
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                for record in records:
                    cursor = self.connection.execute(
                        """
                        INSERT INTO metrics
                            (timestamp, service, metric, value, endpoint, status_code,
                             response_bytes, memory_kind)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record["timestamp"],
                            record["service"],
                            record["metric"],
                            record["value"],
                            record["endpoint"],
                            record["status_code"],
                            record["response_bytes"],
                            record["memory_kind"],
                        ),
                    )
                    record["id"] = cursor.lastrowid
                    self._evaluate_series(
                        record["service"], record["metric"], record["endpoint"]
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return records

    def _series_rows(self, service, metric, endpoint):
        rows = self.connection.execute(
            """
            SELECT * FROM metrics
            WHERE service = ? AND metric = ? AND endpoint = ?
            ORDER BY id DESC LIMIT ?
            """,
            (service, metric, endpoint, MAX_SERIES_ROWS),
        ).fetchall()
        return list(reversed(rows))

    def _get_baseline(self, service, metric, endpoint):
        return self.connection.execute(
            """
            SELECT * FROM baselines
            WHERE service = ? AND metric = ? AND endpoint = ?
            """,
            (service, metric, endpoint),
        ).fetchone()

    def _evaluate_series(self, service, metric, endpoint):
        rows = self._series_rows(service, metric, endpoint)
        baseline = self._get_baseline(service, metric, endpoint)
        if baseline is None:
            eligible = rows[WARMUP_SAMPLES:]
            for offset in range(max(0, len(eligible) - BASELINE_SAMPLES + 1)):
                candidate = eligible[offset : offset + BASELINE_SAMPLES]
                values = [row["value"] for row in candidate]
                if not is_stable_training_window(values):
                    continue
                profile = robust_profile(values)
                self.connection.execute(
                    """
                    INSERT OR IGNORE INTO baselines
                        (service, metric, endpoint, trained_through_id, sample_count,
                         median, mad, upper_bound, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        service,
                        metric,
                        endpoint,
                        candidate[-1]["id"],
                        len(candidate),
                        profile["median"],
                        profile["mad"],
                        profile["upper"],
                        isoformat(utc_now()),
                    ),
                )
                baseline = self._get_baseline(service, metric, endpoint)
                break
        if baseline is None:
            return

        recent = self.connection.execute(
            """
            SELECT * FROM metrics
            WHERE service = ? AND metric = ? AND endpoint = ?
              AND id > ?
            ORDER BY id DESC LIMIT ?
            """,
            (
                service,
                metric,
                endpoint,
                baseline["trained_through_id"],
                CONFIRMATION_SAMPLES,
            ),
        ).fetchall()
        recent = list(reversed(recent))
        if len(recent) < CONFIRMATION_SAMPLES:
            return

        active = self.connection.execute(
            """
            SELECT id FROM alerts
            WHERE service = ? AND metric = ? AND endpoint = ? AND status = 'active'
            ORDER BY started_at DESC LIMIT 1
            """,
            (service, metric, endpoint),
        ).fetchone()
        confirmed = all(row["value"] > baseline["upper_bound"] for row in recent)
        recovered = all(row["value"] <= baseline["upper_bound"] for row in recent)
        if confirmed and active is None:
            observed = recent[-1]["value"]
            median = baseline["median"]
            deviation = (observed - median) / median * 100 if median else 0
            evidence = [dict(row) for row in recent]
            self.connection.execute(
                """
                INSERT INTO alerts
                    (id, service, metric, endpoint, started_at, status, baseline,
                     threshold, observed, deviation_pct, evidence_json)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    service,
                    metric,
                    endpoint,
                    recent[0]["timestamp"],
                    median,
                    baseline["upper_bound"],
                    observed,
                    round(deviation, 1),
                    json.dumps(evidence),
                ),
            )
        elif recovered and active is not None:
            self.connection.execute(
                "UPDATE alerts SET status = 'resolved', resolved_at = ? WHERE id = ?",
                (isoformat(utc_now()), active["id"]),
            )

    @staticmethod
    def _serialize_baseline(row, training_count):
        if row is not None:
            return {
                "state": "ready",
                "sample_count": row["sample_count"],
                "median": row["median"],
                "mad": row["mad"],
                "upper": row["upper_bound"],
                "trained_at": row["created_at"],
            }
        return {
            "state": "warming_up" if training_count < WARMUP_SAMPLES + BASELINE_SAMPLES else "checking_stability",
            "sample_count": training_count,
            "required_samples": WARMUP_SAMPLES + BASELINE_SAMPLES,
            "median": None,
            "mad": None,
            "upper": None,
            "trained_at": None,
        }

    def dashboard(self, service=None, endpoint=None):
        with self.lock:
            sources = [
                row["service"]
                for row in self.connection.execute(
                    "SELECT DISTINCT service FROM metrics ORDER BY service"
                )
            ]
            selected_service = service if service in sources else (
                DEMO_SERVICE if DEMO_SERVICE in sources else (sources[0] if sources else None)
            )
            endpoints = []
            if selected_service:
                endpoints = [
                    row["endpoint"]
                    for row in self.connection.execute(
                        """
                        SELECT DISTINCT endpoint FROM metrics
                        WHERE service = ? AND metric = 'latency_ms'
                        ORDER BY endpoint
                        """,
                        (selected_service,),
                    )
                ]
            selected_endpoint = endpoint if endpoint in endpoints else (
                "/api/orders" if "/api/orders" in endpoints else (endpoints[0] if endpoints else None)
            )
            if not selected_service:
                return {
                    "sources": sources,
                    "selected_service": None,
                    "endpoints": [],
                    "selected_endpoint": None,
                    "metrics": {"memory_mb": [], "latency_ms": []},
                    "baselines": {"memory_mb": self._serialize_baseline(None, 0),
                                  "latency_ms": self._serialize_baseline(None, 0)},
                    "alerts": [],
                    "summary": {"memory_mb": None, "latency_ms": None,
                                "alert_count": 0, "samples": 0},
                }

            memory_rows = self._series_rows(selected_service, "memory_mb", "process")[-80:]
            latency_rows = (
                self._series_rows(selected_service, "latency_ms", selected_endpoint)[-80:]
                if selected_endpoint else []
            )
            memory_baseline_row = self._get_baseline(selected_service, "memory_mb", "process")
            latency_baseline_row = (
                self._get_baseline(selected_service, "latency_ms", selected_endpoint)
                if selected_endpoint else None
            )
            memory_count = len(
                self._series_rows(selected_service, "memory_mb", "process")
            )
            latency_count = (
                len(self._series_rows(selected_service, "latency_ms", selected_endpoint))
                if selected_endpoint else 0
            )
            alerts = self.connection.execute(
                """
                SELECT * FROM alerts
                WHERE service = ? AND status = 'active'
                ORDER BY started_at DESC LIMIT 50
                """,
                (selected_service,),
            ).fetchall()
            sample_count = self.connection.execute(
                "SELECT COUNT(*) AS count FROM metrics WHERE service = ?",
                (selected_service,),
            ).fetchone()["count"]
            return {
                "sources": sources,
                "selected_service": selected_service,
                "endpoints": endpoints,
                "selected_endpoint": selected_endpoint,
                "metrics": {
                    "memory_mb": [dict(row) for row in memory_rows],
                    "latency_ms": [dict(row) for row in latency_rows],
                },
                "baselines": {
                    "memory_mb": self._serialize_baseline(memory_baseline_row, memory_count),
                    "latency_ms": self._serialize_baseline(latency_baseline_row, latency_count),
                },
                "alerts": [
                    {
                        "id": row["id"],
                        "service": row["service"],
                        "metric": row["metric"],
                        "endpoint": row["endpoint"],
                        "started_at": row["started_at"],
                        "status": row["status"],
                        "baseline": row["baseline"],
                        "threshold": row["threshold"],
                        "observed": row["observed"],
                        "deviation_pct": row["deviation_pct"],
                        "evidence": json.loads(row["evidence_json"]),
                    }
                    for row in alerts
                ],
                "summary": {
                    "memory_mb": memory_rows[-1]["value"] if memory_rows else None,
                    "latency_ms": latency_rows[-1]["value"] if latency_rows else None,
                    "alert_count": len(alerts),
                    "samples": sample_count,
                },
            }

    def list_metrics(self, count=100, service=None):
        count = min(max(int(count), 1), 500)
        with self.lock:
            if service:
                rows = self.connection.execute(
                    "SELECT * FROM metrics WHERE service = ? ORDER BY id DESC LIMIT ?",
                    (service, count),
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT * FROM metrics ORDER BY id DESC LIMIT ?", (count,)
                ).fetchall()
            return [dict(row) for row in rows]


def make_handler(store):
    class GhostTraceHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == "/api/dashboard":
                return self._json_response(
                    200,
                    store.dashboard(
                        query.get("service", [None])[0],
                        query.get("endpoint", [None])[0],
                    ),
                )
            if parsed.path == "/api/metrics":
                count = query.get("count", ["100"])[0]
                try:
                    metrics = store.list_metrics(count, query.get("service", [None])[0])
                except ValueError:
                    return self._json_response(400, {"error": "count must be an integer"})
                return self._json_response(200, {"metrics": metrics})
            if parsed.path == "/api/alerts":
                return self._json_response(
                    200, {"alerts": store.dashboard()["alerts"]}
                )
            if parsed.path == "/":
                return self._static_response("index.html", "text/html; charset=utf-8")
            if parsed.path == "/app.js":
                return self._static_response("app.js", "text/javascript; charset=utf-8")
            if parsed.path == "/styles.css":
                return self._static_response("styles.css", "text/css; charset=utf-8")
            return self._json_response(404, {"error": "Not found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/demo/reset":
                store.reset_demo()
                return self._json_response(200, {"ok": True})
            if parsed.path != "/api/metrics":
                return self._json_response(404, {"error": "Not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > MAX_BODY_BYTES:
                    raise ValueError("request body must be between 1 and 65536 bytes")
                payload = json.loads(self.rfile.read(length))
                metrics = payload.get("metrics") if isinstance(payload, dict) else None
                if metrics is None:
                    metrics = [payload]
                records = store.add_metrics(metrics)
            except (ValueError, json.JSONDecodeError) as error:
                return self._json_response(400, {"error": str(error)})
            return self._json_response(201, {"accepted": len(records), "metrics": records})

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

    return GhostTraceHandler


def main():
    store = GhostTraceStore()
    server = ThreadingHTTPServer(("127.0.0.1", DEFAULT_PORT), make_handler(store))
    print("GhostTrace is running at http://127.0.0.1:%s" % DEFAULT_PORT)
    print("SQLite database: %s" % store.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping GhostTrace.")
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
