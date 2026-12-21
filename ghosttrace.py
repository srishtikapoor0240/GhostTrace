"""Local GhostTrace collector, SQLite store, baseline, and dashboard API."""

import json
import math
import os
import re
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)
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
DEMO_METRICS = {"memory_mb", "memory_peak_mb", "latency_ms", "error_rate_pct"}
HEARTBEAT_STALE_SECONDS = 30
LAB_MAX_REQUESTS = 10
LAB_MAX_DELAY_MS = 2000
LAB_BASELINE_REQUESTS = 30
LAB_FAULT_ENDPOINT = "/__ghosttrace/lab/fault"
LAB_MEMORY_SAMPLE_ENDPOINT = "/__ghosttrace/lab/sample-memory"
LAB_TARGETS = {
    "python-wsgi": {
        "label": "Python WSGI sample",
        "port": 8101,
        "app_id": "ghosttrace-python-wsgi-sample",
    },
    "node-http": {
        "label": "Node.js HTTP sample",
        "port": 8102,
        "app_id": "ghosttrace-node-http-sample",
    },
}
LAB_SCENARIOS = {"latency", "memory", "cpu", "errors"}


_UUID_SEGMENT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def normalize_endpoint(endpoint):
    if not endpoint.startswith("/"):
        return endpoint
    endpoint = urlparse(endpoint).path
    normalized = []
    for segment in endpoint.split("/"):
        is_identifier = (
            segment.isdigit()
            or bool(_UUID_SEGMENT.fullmatch(segment))
            or (len(segment) >= 16 and all(char in "0123456789abcdefABCDEF" for char in segment))
            or (
                len(segment) >= 8
                and any(char.isdigit() for char in segment)
                and all(char.isalnum() or char in "-_" for char in segment)
            )
        )
        normalized.append(":id" if is_identifier else segment)
    return "/".join(normalized)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self, request, response, code, message, headers, new_url
    ):
        del request, response, code, message, headers, new_url
        return None


_LOCAL_HTTP = build_opener(ProxyHandler({}), _NoRedirectHandler())


def _read_lab_identity(target_id):
    target = LAB_TARGETS.get(target_id)
    if target is None:
        raise ValueError("target must be one of the bundled GhostTrace sample apps")
    request = Request(
        "http://127.0.0.1:%s/__ghosttrace/lab/identity" % target["port"],
        headers={"Accept": "application/json"},
    )
    with _LOCAL_HTTP.open(request, timeout=1) as response:
        body = response.read(4097)
        if response.status != 200 or len(body) > 4096:
            raise ValueError("sample app returned an invalid identity response")
    try:
        identity = json.loads(body)
    except json.JSONDecodeError as error:
        raise ValueError("sample app returned invalid identity JSON") from error
    service = identity.get("service") if isinstance(identity, dict) else None
    if (
        not isinstance(identity, dict)
        or identity.get("app_id") != target["app_id"]
        or identity.get("instrumented") is not True
        or not isinstance(service, str)
        or not service.strip()
        or len(service) > 100
    ):
        raise ValueError("target is not a running, instrumented GhostTrace sample app")
    return {
        "id": target_id,
        "label": target["label"],
        "service": service,
        "port": target["port"],
        "instrumented": True,
    }


def _request_lab_target(target, path, timeout):
    request = Request(
        "http://127.0.0.1:%s%s" % (target["port"], path),
        headers={"Accept": "application/json"},
    )
    try:
        with _LOCAL_HTTP.open(request, timeout=timeout) as response:
            return response.status, response.read(4097)
    except HTTPError as error:
        return error.code, error.read(4097)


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
        if seed_demo:
            demo_metrics = {
                row["metric"]
                for row in self.connection.execute(
                    "SELECT DISTINCT metric FROM metrics WHERE service = ?",
                    (DEMO_SERVICE,),
                )
            }
            if not DEMO_METRICS.issubset(demo_metrics):
                self.reset_demo()

    def _create_schema(self):
        with self.lock:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    received_at TEXT NOT NULL,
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
                CREATE TABLE IF NOT EXISTS services (
                    service TEXT PRIMARY KEY,
                    last_seen TEXT NOT NULL
                );
                """
            )
            metric_columns = {
                row["name"]
                for row in self.connection.execute("PRAGMA table_info(metrics)")
            }
            if "received_at" not in metric_columns:
                self.connection.execute("ALTER TABLE metrics ADD COLUMN received_at TEXT")
                self.connection.execute(
                    "UPDATE metrics SET received_at = timestamp WHERE received_at IS NULL"
                )
            self.connection.execute(
                """
                INSERT OR IGNORE INTO services (service, last_seen)
                SELECT service, MAX(received_at) FROM metrics
                WHERE service != ? GROUP BY service
                """,
                (DEMO_SERVICE,),
            )

    def close(self):
        with self.lock:
            self.connection.close()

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
                    (timestamp, received_at, service, metric, value, endpoint, status_code,
                     response_bytes, memory_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    isoformat(now + timedelta(seconds=index * 10)),
                    isoformat(now + timedelta(seconds=index * 10)),
                    DEMO_SERVICE,
                    metric,
                    round(value, 2),
                    endpoint,
                    200 if metric == "latency_ms" else None,
                    900 if metric == "latency_ms" else None,
                    "synthetic"
                    if metric in ("memory_mb", "memory_peak_mb")
                    else None,
                ),
            )

    def reset_demo(self):
        with self.lock:
            self._purge_expired()
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(
                    "DELETE FROM alerts WHERE service = ?", (DEMO_SERVICE,)
                )
                self.connection.execute(
                    "DELETE FROM baselines WHERE service = ?", (DEMO_SERVICE,)
                )
                self.connection.execute(
                    "DELETE FROM metrics WHERE service = ?", (DEMO_SERVICE,)
                )
                now = utc_now() - timedelta(minutes=5)
                self._seed_series("memory_mb", "process", 240, 1.4, now)
                self._seed_series("memory_peak_mb", "process", 270, 1.5, now)
                self._seed_series("latency_ms", "/api/orders", 120, 1.2, now)
                self._seed_series("error_rate_pct", "application", 0.5, 0.03, now)
                self._evaluate_series(DEMO_SERVICE, "memory_mb", "process")
                self._evaluate_series(DEMO_SERVICE, "memory_peak_mb", "process")
                self._evaluate_series(DEMO_SERVICE, "latency_ms", "/api/orders")
                self._evaluate_series(DEMO_SERVICE, "error_rate_pct", "application")
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    @staticmethod
    def _validate_record(payload):
        metric = payload.get("metric")
        if metric not in (
            "memory_mb",
            "memory_peak_mb",
            "latency_ms",
            "error_rate_pct",
        ):
            raise ValueError(
                "metric must be 'memory_mb', 'memory_peak_mb', 'latency_ms', "
                "or 'error_rate_pct'"
            )
        value = payload.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("value must be a number")
        if not math.isfinite(value) or value < 0:
            raise ValueError("value must be a finite, non-negative number")
        if metric == "error_rate_pct" and value > 100:
            raise ValueError("error_rate_pct must be between 0 and 100")
        if metric in ("memory_mb", "memory_peak_mb"):
            default_endpoint = "process"
        elif metric == "error_rate_pct":
            default_endpoint = "application"
        else:
            default_endpoint = "/unknown"
        endpoint = payload.get("endpoint", default_endpoint)
        if not isinstance(endpoint, str) or not endpoint.strip() or len(endpoint) > 200:
            raise ValueError("endpoint must be a non-empty string of at most 200 characters")
        service = payload.get("service", "manual")
        if not isinstance(service, str) or not service.strip() or len(service) > 100:
            raise ValueError("service must be a non-empty string of at most 100 characters")
        if service.strip() == DEMO_SERVICE:
            raise ValueError("service name is reserved for synthetic demo data")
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
        timestamp = payload.get("timestamp")
        if timestamp is None:
            timestamp = isoformat(utc_now())
        elif not isinstance(timestamp, str) or len(timestamp) > 64:
            raise ValueError("timestamp must be an ISO-8601 string")
        else:
            try:
                parsed_timestamp = datetime.fromisoformat(
                    timestamp.replace("Z", "+00:00")
                )
            except ValueError as error:
                raise ValueError("timestamp must be an ISO-8601 string") from error
            if parsed_timestamp.tzinfo is None:
                raise ValueError("timestamp must include a timezone")
            timestamp = isoformat(parsed_timestamp.astimezone(timezone.utc))
        return {
            "timestamp": timestamp,
            "service": service.strip(),
            "metric": metric,
            "value": round(float(value), 3),
            "endpoint": normalize_endpoint(endpoint.strip()),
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

        received_at = isoformat(utc_now())
        for record in records:
            record["received_at"] = received_at

        with self.lock:
            self._purge_expired()
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                for record in records:
                    cursor = self.connection.execute(
                        """
                        INSERT INTO metrics
                            (timestamp, received_at, service, metric, value, endpoint, status_code,
                             response_bytes, memory_kind)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record["timestamp"],
                            record["received_at"],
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
                    self.connection.execute(
                        """
                        INSERT INTO services (service, last_seen) VALUES (?, ?)
                        ON CONFLICT(service) DO UPDATE SET last_seen = excluded.last_seen
                        """,
                        (record["service"], received_at),
                    )
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise
        return records

    def heartbeat(self, service):
        if not isinstance(service, str) or not service.strip() or len(service) > 100:
            raise ValueError("service must be a non-empty string of at most 100 characters")
        service = service.strip()
        if service == DEMO_SERVICE:
            raise ValueError("demo data cannot send heartbeats")
        last_seen = isoformat(utc_now())
        with self.lock:
            self.connection.execute(
                """
                INSERT INTO services (service, last_seen) VALUES (?, ?)
                ON CONFLICT(service) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (service, last_seen),
            )
        return {"service": service, "last_seen": last_seen}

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
                    """
                    SELECT service FROM metrics
                    UNION
                    SELECT service FROM services
                    ORDER BY service
                    """
                )
            ]
            now = utc_now()
            service_status = {}
            for row in self.connection.execute(
                "SELECT service, last_seen FROM services"
            ):
                last_seen = row["last_seen"]
                parsed_last_seen = datetime.fromisoformat(
                    last_seen.replace("Z", "+00:00")
                )
                service_status[row["service"]] = {
                    "last_seen": last_seen,
                    "reporting": (
                        now - parsed_last_seen
                    ).total_seconds() <= HEARTBEAT_STALE_SECONDS,
                    "demo": False,
                }
            if DEMO_SERVICE in sources:
                service_status[DEMO_SERVICE] = {
                    "last_seen": None,
                    "reporting": False,
                    "demo": True,
                }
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
                    "service_status": service_status,
                    "selected_service": None,
                    "endpoints": [],
                    "selected_endpoint": None,
                    "metrics": {
                        "memory_mb": [],
                        "memory_peak_mb": [],
                        "latency_ms": [],
                        "error_rate_pct": [],
                    },
                    "baselines": {
                        metric: self._serialize_baseline(None, 0)
                        for metric in (
                            "memory_mb",
                            "memory_peak_mb",
                            "latency_ms",
                            "error_rate_pct",
                        )
                    },
                    "alerts": [],
                    "summary": {
                        "memory_mb": None,
                        "memory_peak_mb": None,
                        "latency_ms": None,
                        "error_rate_pct": None,
                        "alert_count": 0,
                        "samples": 0,
                    },
                }

            metric_endpoints = {
                "memory_mb": "process",
                "memory_peak_mb": "process",
                "latency_ms": selected_endpoint,
                "error_rate_pct": "application",
            }
            metrics = {}
            baselines = {}
            for metric, series_endpoint in metric_endpoints.items():
                rows = (
                    self._series_rows(selected_service, metric, series_endpoint)
                    if series_endpoint
                    else []
                )
                metrics[metric] = [dict(row) for row in rows[-80:]]
                baseline = (
                    self._get_baseline(selected_service, metric, series_endpoint)
                    if series_endpoint
                    else None
                )
                baselines[metric] = self._serialize_baseline(baseline, len(rows))
            alerts = self.list_alerts(service=selected_service)
            sample_count = self.connection.execute(
                "SELECT COUNT(*) AS count FROM metrics WHERE service = ?",
                (selected_service,),
            ).fetchone()["count"]
            summary = {
                metric: rows[-1]["value"] if rows else None
                for metric, rows in metrics.items()
            }
            summary["alert_count"] = len(alerts)
            summary["samples"] = sample_count
            return {
                "sources": sources,
                "service_status": service_status,
                "selected_service": selected_service,
                "endpoints": endpoints,
                "selected_endpoint": selected_endpoint,
                "metrics": metrics,
                "baselines": baselines,
                "alerts": alerts,
                "summary": summary,
            }

    def list_alerts(self, service=None, endpoint=None, status="active", count=100):
        if status not in ("active", "resolved", "all"):
            raise ValueError("status must be 'active', 'resolved', or 'all'")
        count = min(max(int(count), 1), 500)
        conditions = []
        parameters = []
        if service:
            conditions.append("service = ?")
            parameters.append(service)
        if endpoint:
            conditions.append("endpoint = ?")
            parameters.append(normalize_endpoint(endpoint))
        if status != "all":
            conditions.append("status = ?")
            parameters.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        parameters.append(count)
        with self.lock:
            rows = self.connection.execute(
                "SELECT * FROM alerts"
                + where
                + " ORDER BY started_at DESC LIMIT ?",
                parameters,
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "service": row["service"],
                    "metric": row["metric"],
                    "endpoint": row["endpoint"],
                    "started_at": row["started_at"],
                    "resolved_at": row["resolved_at"],
                    "status": row["status"],
                    "severity": self._incident_severity(row),
                    "baseline": row["baseline"],
                    "threshold": row["threshold"],
                    "observed": row["observed"],
                    "deviation_pct": (
                        row["deviation_pct"] if row["baseline"] else None
                    ),
                    "evidence": json.loads(row["evidence_json"]),
                }
                for row in rows
            ]

    @staticmethod
    def _incident_severity(row):
        baseline = row["baseline"]
        observed = row["observed"]
        threshold = row["threshold"]
        if baseline <= 0 or observed >= max(threshold, baseline) * 2:
            return "high"
        if (
            observed >= max(threshold, baseline) * 1.5
            or observed >= threshold * 1.25
        ):
            return "medium"
        return "low"

    def lab_baseline_readiness(self, service):
        with self.lock:
            return {
                "latency": self._get_baseline(
                    service, "latency_ms", LAB_FAULT_ENDPOINT
                )
                is not None,
                "memory": self._get_baseline(
                    service, "memory_mb", "process"
                )
                is not None,
                "memory_peak": self._get_baseline(
                    service, "memory_peak_mb", "process"
                )
                is not None,
                "error_rate": self._get_baseline(
                    service, "error_rate_pct", "application"
                )
                is not None,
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
    lab_run_lock = threading.Lock()

    class GhostTraceHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            if parsed.path == "/api/lab/targets":
                targets = []
                for target_id, target_config in LAB_TARGETS.items():
                    try:
                        identity = _read_lab_identity(target_id)
                        readiness = store.lab_baseline_readiness(identity["service"])
                        targets.append(
                            {
                                **identity,
                                "available": True,
                                "baseline_ready": all(readiness.values()),
                                "baselines": readiness,
                            }
                        )
                    except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
                        targets.append(
                            {
                                "id": target_id,
                                "label": target_config["label"],
                                "available": False,
                                "reason": str(error),
                            }
                        )
                return self._json_response(200, {"targets": targets})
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
                try:
                    alerts = store.list_alerts(
                        service=query.get("service", [None])[0],
                        endpoint=query.get("endpoint", [None])[0],
                        status=query.get("status", ["active"])[0],
                        count=query.get("count", ["100"])[0],
                    )
                except ValueError as error:
                    return self._json_response(400, {"error": str(error)})
                return self._json_response(200, {"alerts": alerts})
            if parsed.path == "/":
                return self._static_response("index.html", "text/html; charset=utf-8")
            if parsed.path == "/app.js":
                return self._static_response("app.js", "text/javascript; charset=utf-8")
            if parsed.path == "/styles.css":
                return self._static_response("styles.css", "text/css; charset=utf-8")
            static_pages = {
                "/lab": ("lab.html", "text/html; charset=utf-8"),
                "/lab.html": ("lab.html", "text/html; charset=utf-8"),
                "/lab.js": ("lab.js", "text/javascript; charset=utf-8"),
                "/incidents": ("incidents.html", "text/html; charset=utf-8"),
                "/incidents.html": ("incidents.html", "text/html; charset=utf-8"),
                "/incidents.js": ("incidents.js", "text/javascript; charset=utf-8"),
                "/incident": ("incident.html", "text/html; charset=utf-8"),
                "/incident.html": ("incident.html", "text/html; charset=utf-8"),
                "/incident.js": ("incident.js", "text/javascript; charset=utf-8"),
            }
            if parsed.path in static_pages:
                filename, content_type = static_pages[parsed.path]
                return self._static_response(filename, content_type)
            return self._json_response(404, {"error": "Not found"})

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/api/lab/prepare", "/api/lab/run"):
                return self._lab_action(parsed.path)
            if parsed.path == "/api/demo/reset":
                try:
                    payload = self._read_payload()
                except (ValueError, json.JSONDecodeError) as error:
                    return self._json_response(400, {"error": str(error)})
                if not isinstance(payload, dict) or payload.get("confirm") is not True:
                    return self._json_response(
                        400, {"error": "explicit confirmation is required"}
                    )
                store.reset_demo()
                return self._json_response(200, {"ok": True})
            if parsed.path == "/api/heartbeat":
                try:
                    payload = self._read_payload()
                    if not isinstance(payload, dict):
                        raise ValueError("request body must be a JSON object")
                    heartbeat = store.heartbeat(payload.get("service"))
                except (ValueError, json.JSONDecodeError) as error:
                    return self._json_response(400, {"error": str(error)})
                return self._json_response(200, heartbeat)
            if parsed.path != "/api/metrics":
                return self._json_response(404, {"error": "Not found"})
            try:
                payload = self._read_payload()
                metrics = payload.get("metrics") if isinstance(payload, dict) else None
                if metrics is None:
                    metrics = [payload]
                records = store.add_metrics(metrics)
            except (ValueError, json.JSONDecodeError) as error:
                return self._json_response(400, {"error": str(error)})
            return self._json_response(201, {"accepted": len(records), "metrics": records})

        def _lab_action(self, path):
            if not lab_run_lock.acquire(blocking=False):
                return self._json_response(
                    409, {"error": "another bounded lab action is already running"}
                )
            try:
                return self._run_lab_action(path)
            finally:
                lab_run_lock.release()

        def _run_lab_action(self, path):
            try:
                payload = self._read_payload()
            except (ValueError, json.JSONDecodeError) as error:
                return self._json_response(400, {"error": str(error)})
            if not isinstance(payload, dict):
                return self._json_response(400, {"error": "request body must be a JSON object"})
            target_id = payload.get("target")
            if not isinstance(target_id, str) or target_id not in LAB_TARGETS:
                return self._json_response(
                    400, {"error": "target must be one of the bundled GhostTrace sample apps"}
                )
            try:
                target = _read_lab_identity(target_id)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
                return self._json_response(
                    503, {"error": "sample target is unavailable: %s" % error}
                )

            if path == "/api/lab/prepare":
                readiness = store.lab_baseline_readiness(target["service"])
                if all(readiness.values()):
                    return self._json_response(
                        409,
                        {
                            "error": "this target already has a fixed healthy baseline; it was not changed",
                            "baselines": readiness,
                        },
                    )
                warmup_path = LAB_FAULT_ENDPOINT + "?" + urlencode(
                    {"scenario": "warmup"}
                )
                for _ in range(LAB_BASELINE_REQUESTS):
                    try:
                        status, _ = _request_lab_target(
                            LAB_TARGETS[target_id], warmup_path, timeout=3
                        )
                    except (URLError, TimeoutError, OSError) as error:
                        return self._json_response(
                            503, {"error": "could not prepare sample baseline: %s" % error}
                        )
                    if status != 200:
                        return self._json_response(
                            502, {"error": "sample app rejected baseline preparation"}
                        )
                    try:
                        status, _ = _request_lab_target(
                            LAB_TARGETS[target_id],
                            LAB_MEMORY_SAMPLE_ENDPOINT,
                            timeout=3,
                        )
                    except (URLError, TimeoutError, OSError) as error:
                        return self._json_response(
                            503, {"error": "could not sample baseline memory: %s" % error}
                        )
                    if status != 200:
                        return self._json_response(
                            502, {"error": "sample app rejected baseline memory sampling"}
                        )
                deadline = time.monotonic() + 8
                readiness = store.lab_baseline_readiness(target["service"])
                while not all(readiness.values()) and time.monotonic() < deadline:
                    time.sleep(0.1)
                    readiness = store.lab_baseline_readiness(target["service"])
                if not all(readiness.values()):
                    return self._json_response(
                        503,
                        {
                            "error": "baseline telemetry did not arrive in time",
                            "baselines": readiness,
                        },
                    )
                return self._json_response(
                    200,
                    {
                        "target": target,
                        "requests": LAB_BASELINE_REQUESTS,
                        "memory_samples": LAB_BASELINE_REQUESTS,
                        "baselines": readiness,
                    },
                )

            scenario = payload.get("scenario")
            if not isinstance(scenario, str) or scenario not in LAB_SCENARIOS:
                return self._json_response(
                    400, {"error": "scenario must be latency, memory, cpu, or errors"}
                )
            request_count = payload.get("requests", 10)
            if (
                isinstance(request_count, bool)
                or not isinstance(request_count, int)
                or not 1 <= request_count <= LAB_MAX_REQUESTS
            ):
                return self._json_response(
                    400,
                    {"error": "requests must be an integer from 1 to %d" % LAB_MAX_REQUESTS},
                )
            delay_ms = payload.get("delay_ms", 700)
            if (
                isinstance(delay_ms, bool)
                or not isinstance(delay_ms, int)
                or not 50 <= delay_ms <= LAB_MAX_DELAY_MS
            ):
                return self._json_response(
                    400,
                    {"error": "delay_ms must be an integer from 50 to 2000"},
                )
            readiness = store.lab_baseline_readiness(target["service"])
            required = (
                ("memory", "memory_peak", "error_rate")
                if scenario == "memory"
                else ("error_rate",)
                if scenario == "errors"
                else ("latency", "error_rate")
            )
            if not all(readiness[key] for key in required):
                return self._json_response(
                    409,
                    {
                        "error": "prepare the sample baseline before running this scenario",
                        "baselines": readiness,
                    },
                )

            safe_target = LAB_TARGETS[target_id]
            if scenario == "memory":
                try:
                    status, _ = _request_lab_target(
                        safe_target, "/__ghosttrace/lab/clear-memory", timeout=3
                    )
                except (URLError, TimeoutError, OSError) as error:
                    return self._json_response(503, {"error": str(error)})
                if status != 200:
                    return self._json_response(502, {"error": "could not reset simulated memory"})

            query = urlencode({"scenario": scenario, "delay_ms": delay_ms})
            request_path = LAB_FAULT_ENDPOINT + "?" + query
            results = []
            started_at = isoformat(utc_now())
            request_timeout = max(delay_ms / 1000 + 1, 3)
            for _ in range(request_count):
                started = time.perf_counter()
                try:
                    status, body = _request_lab_target(
                        safe_target, request_path, timeout=request_timeout
                    )
                except (URLError, TimeoutError, OSError) as error:
                    return self._json_response(
                        502,
                        {
                            "error": "sample request failed: %s" % error,
                            "completed": len(results),
                            "results": results,
                        },
                    )
                results.append(
                    {
                        "status_code": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                        "response_bytes": len(body),
                    }
                )
                if scenario == "memory":
                    try:
                        sample_status, _ = _request_lab_target(
                            safe_target, LAB_MEMORY_SAMPLE_ENDPOINT, timeout=3
                        )
                    except (URLError, TimeoutError, OSError) as error:
                        return self._json_response(
                            502,
                            {
                                "error": "could not sample simulated memory: %s" % error,
                                "completed": len(results),
                                "results": results,
                            },
                        )
                    if sample_status != 200:
                        return self._json_response(
                            502,
                            {
                                "error": "sample app rejected simulated memory sampling",
                                "completed": len(results),
                                "results": results,
                            },
                        )
            return self._json_response(
                200,
                {
                    "run_id": str(uuid4()),
                    "target": target,
                    "scenario": scenario,
                    "requests": request_count,
                    "delay_ms": delay_ms,
                    "started_at": started_at,
                    "finished_at": isoformat(utc_now()),
                    "results": results,
                    "summary": {
                        "average_duration_ms": round(
                            sum(result["duration_ms"] for result in results)
                            / len(results),
                            2,
                        ),
                        "status_codes": sorted(
                            {result["status_code"] for result in results}
                        ),
                    },
                },
            )

        def _read_payload(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_BODY_BYTES:
                raise ValueError("request body must be between 1 and 65536 bytes")
            return json.loads(self.rfile.read(length))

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
