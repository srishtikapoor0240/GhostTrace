import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from ghosttrace import (
    BASELINE_SAMPLES,
    WARMUP_SAMPLES,
    DEMO_SERVICE,
    GhostTraceStore,
    HEARTBEAT_STALE_SECONDS,
    LAB_FAULT_ENDPOINT,
    normalize_endpoint,
    robust_profile,
)


class GhostTraceDetectionTests(unittest.TestCase):
    def setUp(self):
        self.store = GhostTraceStore(":memory:", seed_demo=False)
        self.service = "test-service"
        self.endpoint = "/api/test"

    def tearDown(self):
        self.store.close()

    def add_values(self, values, metric="latency_ms", endpoint=None, service=None):
        endpoint = endpoint or (self.endpoint if metric == "latency_ms" else "process")
        service = service or self.service
        return self.store.add_metrics(
            [
                {
                    "metric": metric,
                    "value": value,
                    "endpoint": endpoint,
                    "service": service,
                }
                for value in values
            ]
        )

    def train_baseline(self):
        self.add_values([900] * WARMUP_SAMPLES)
        self.add_values([100 + (index % 3) for index in range(BASELINE_SAMPLES)])
        dashboard = self.store.dashboard(self.service, self.endpoint)
        self.assertEqual(dashboard["baselines"]["latency_ms"]["state"], "ready")

    def test_baseline_uses_median_mad_and_upper_bound(self):
        profile = robust_profile([100, 101, 100, 99, 100])
        self.assertEqual(profile, {"median": 100, "mad": 0, "upper": 130})

    def test_warmup_and_minimum_sample_count_precede_baseline(self):
        self.add_values([1000] * WARMUP_SAMPLES)
        self.add_values([100] * (BASELINE_SAMPLES - 1))
        dashboard = self.store.dashboard(self.service, self.endpoint)
        self.assertEqual(dashboard["baselines"]["latency_ms"]["state"], "warming_up")

        self.add_values([100])
        dashboard = self.store.dashboard(self.service, self.endpoint)
        self.assertEqual(dashboard["baselines"]["latency_ms"]["state"], "ready")
        self.assertEqual(
            dashboard["baselines"]["latency_ms"]["sample_count"], BASELINE_SAMPLES
        )
        self.assertEqual(dashboard["alerts"], [])

    def test_unstable_rising_training_window_is_not_learned(self):
        self.add_values([1000] * WARMUP_SAMPLES)
        self.add_values([100 + index * 6 for index in range(BASELINE_SAMPLES)])
        dashboard = self.store.dashboard(self.service, self.endpoint)
        self.assertEqual(
            dashboard["baselines"]["latency_ms"]["state"], "checking_stability"
        )
        self.assertEqual(dashboard["alerts"], [])

    def test_sustained_degradation_creates_alert_with_evidence(self):
        self.train_baseline()
        self.add_values([160, 170, 180])

        alerts = self.store.dashboard(self.service, self.endpoint)["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["endpoint"], self.endpoint)
        self.assertEqual(len(alerts[0]["evidence"]), 3)
        self.assertEqual(alerts[0]["severity"], "medium")
        self.assertIsNone(alerts[0]["resolved_at"])

    def test_error_rate_has_an_independent_alert_series(self):
        self.add_values(
            [0] * (WARMUP_SAMPLES + BASELINE_SAMPLES),
            metric="error_rate_pct",
            endpoint="application",
        )
        self.add_values(
            [2, 4, 6], metric="error_rate_pct", endpoint="application"
        )

        dashboard = self.store.dashboard(self.service, self.endpoint)
        self.assertEqual(dashboard["baselines"]["error_rate_pct"]["state"], "ready")
        self.assertEqual(len(dashboard["alerts"]), 1)
        self.assertEqual(dashboard["alerts"][0]["metric"], "error_rate_pct")
        self.assertIsNone(dashboard["alerts"][0]["deviation_pct"])

    def test_single_spike_does_not_create_alert(self):
        self.train_baseline()
        self.add_values([180, 100, 100])
        self.assertEqual(self.store.dashboard(self.service, self.endpoint)["alerts"], [])

    def test_recovery_resolves_active_alert(self):
        self.train_baseline()
        self.add_values([160, 170, 180])
        self.assertEqual(len(self.store.dashboard(self.service, self.endpoint)["alerts"]), 1)

        self.add_values([100, 100, 100])
        self.assertEqual(self.store.dashboard(self.service, self.endpoint)["alerts"], [])
        self.assertIsNotNone(self.store.list_alerts(status="resolved")[0]["resolved_at"])

    def test_lab_baseline_readiness_requires_each_series(self):
        readiness = self.store.lab_baseline_readiness(self.service)
        self.assertEqual(set(readiness), {"latency", "memory", "memory_peak", "error_rate"})
        self.assertFalse(any(readiness.values()))

        self.add_values(
            [1000] * WARMUP_SAMPLES + [100 + index % 2 for index in range(BASELINE_SAMPLES)],
            endpoint=LAB_FAULT_ENDPOINT,
        )
        self.add_values(
            [1000] * WARMUP_SAMPLES + [70 + index % 2 for index in range(BASELINE_SAMPLES)],
            metric="memory_mb",
        )
        self.add_values(
            [1000] * WARMUP_SAMPLES + [75 + index % 2 for index in range(BASELINE_SAMPLES)],
            metric="memory_peak_mb",
        )
        self.add_values(
            [0] * (WARMUP_SAMPLES + BASELINE_SAMPLES),
            metric="error_rate_pct",
            endpoint="application",
        )
        self.assertTrue(all(self.store.lab_baseline_readiness(self.service).values()))

    def test_batch_keeps_alerts_when_later_readings_recover(self):
        self.train_baseline()
        self.add_values([160, 170, 180, 100, 100, 100])
        statuses = [
            row["status"]
            for row in self.store.connection.execute("SELECT status FROM alerts")
        ]
        self.assertEqual(statuses, ["resolved"])

    def test_batch_is_atomic_when_one_reading_is_invalid(self):
        with self.assertRaisesRegex(ValueError, "finite, non-negative"):
            self.store.add_metrics(
                [
                    {"metric": "latency_ms", "value": 100, "endpoint": self.endpoint},
                    {"metric": "memory_mb", "value": float("nan"), "endpoint": "process"},
                ]
            )
        self.assertEqual(self.store.list_metrics(), [])

    def test_observation_timestamp_is_preserved_and_routes_are_normalized(self):
        observed_at = "2024-06-01T12:00:00.123+02:00"
        records = self.store.add_metrics(
            [
                {
                    "metric": "latency_ms",
                    "value": 20,
                    "endpoint": "/users/123?token=hidden",
                    "service": self.service,
                    "timestamp": observed_at,
                },
                {
                    "metric": "latency_ms",
                    "value": 22,
                    "endpoint": "/users/456",
                    "service": self.service,
                    "timestamp": observed_at,
                },
            ]
        )
        self.assertEqual(normalize_endpoint("/users/123"), "/users/:id")
        self.assertEqual(
            normalize_endpoint("/users/123?token=hidden"),
            "/users/:id",
        )
        self.assertEqual(records[0]["endpoint"], "/users/:id")
        self.assertEqual(records[1]["endpoint"], "/users/:id")
        self.assertEqual(records[0]["timestamp"], "2024-06-01T10:00:00.123Z")
        self.assertGreater(
            datetime.fromisoformat(records[0]["received_at"].replace("Z", "+00:00")),
            datetime.fromisoformat(records[0]["timestamp"].replace("Z", "+00:00")),
        )

    def test_heartbeat_tracks_reporting_and_stale_services(self):
        self.store.heartbeat(self.service)
        status = self.store.dashboard(self.service)["service_status"][self.service]
        self.assertTrue(status["reporting"])
        self.assertIsNotNone(status["last_seen"])

        stale = datetime.now(timezone.utc) - timedelta(
            seconds=HEARTBEAT_STALE_SECONDS + 1
        )
        self.store.connection.execute(
            "UPDATE services SET last_seen = ? WHERE service = ?",
            (stale.isoformat(timespec="milliseconds").replace("+00:00", "Z"), self.service),
        )
        status = self.store.dashboard(self.service)["service_status"][self.service]
        self.assertFalse(status["reporting"])

    def test_alert_listing_can_filter_or_return_all_services(self):
        self.train_baseline()
        self.add_values([160, 170, 180])
        self.add_values([900] * WARMUP_SAMPLES, service="other-service")
        self.add_values(
            [100 + (index % 3) for index in range(BASELINE_SAMPLES)],
            service="other-service",
        )
        self.add_values([160, 170, 180], service="other-service")

        self.assertEqual(len(self.store.list_alerts()), 2)
        self.assertEqual(
            len(self.store.list_alerts(service=self.service, endpoint=self.endpoint)), 1
        )
        self.assertEqual(len(self.store.list_alerts(status="resolved")), 0)

    def test_reset_demo_preserves_real_application_data(self):
        self.add_values([50], service="real-app")
        self.store.reset_demo()
        self.assertEqual(
            len(self.store.list_metrics(service="real-app")),
            1,
        )
        self.assertEqual(
            len(self.store.list_metrics(500, service=DEMO_SERVICE)),
            4 * (WARMUP_SAMPLES + BASELINE_SAMPLES + 3),
        )

    def test_existing_database_migrates_received_timestamp_column(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "legacy.db")
            legacy_timestamp = datetime.now(timezone.utc).isoformat(
                timespec="milliseconds"
            ).replace("+00:00", "Z")
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    service TEXT NOT NULL,
                    metric TEXT NOT NULL,
                    value REAL NOT NULL,
                    endpoint TEXT NOT NULL,
                    status_code INTEGER,
                    response_bytes INTEGER,
                    memory_kind TEXT
                )
                """
            )
            connection.execute(
                """
                INSERT INTO metrics (timestamp, service, metric, value, endpoint)
                VALUES (?, 'legacy-app', 'latency_ms', 1, '/')
                """,
                (legacy_timestamp,),
            )
            connection.commit()
            connection.close()

            migrated = GhostTraceStore(path, seed_demo=False)
            try:
                record = migrated.list_metrics(service="legacy-app")[0]
                self.assertEqual(record["received_at"], record["timestamp"])
                self.assertIn("legacy-app", migrated.dashboard()["sources"])
            finally:
                migrated.close()

    def test_existing_demo_data_is_refreshed_without_touching_app_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "demo-upgrade.db")
            previous = GhostTraceStore(path, seed_demo=False)
            previous.add_metrics(
                [
                    {
                        "service": "real-app",
                        "metric": "latency_ms",
                        "value": 20,
                        "endpoint": "/",
                    }
                ]
            )
            now = datetime.now(timezone.utc) - timedelta(minutes=5)
            previous._seed_series("memory_mb", "process", 240, 1.4, now)
            previous._seed_series("latency_ms", "/api/orders", 120, 1.2, now)
            previous.close()

            upgraded = GhostTraceStore(path)
            try:
                demo_metrics = {
                    row["metric"]
                    for row in upgraded.connection.execute(
                        "SELECT DISTINCT metric FROM metrics WHERE service = ?",
                        (DEMO_SERVICE,),
                    )
                }
                self.assertEqual(
                    demo_metrics,
                    {"memory_mb", "memory_peak_mb", "latency_ms", "error_rate_pct"},
                )
                self.assertEqual(
                    len(upgraded.list_metrics(service="real-app")),
                    1,
                )
            finally:
                upgraded.close()

    def test_sqlite_data_and_baseline_survive_store_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ghosttrace-test.db")
            persistent = GhostTraceStore(path, seed_demo=False)
            persistent.add_metrics(
                [
                    {
                        "metric": "memory_mb",
                        "value": 1000,
                        "endpoint": "process",
                        "service": self.service,
                    }
                    for _ in range(WARMUP_SAMPLES)
                ]
                + [
                    {
                        "metric": "memory_mb",
                        "value": 100 + (index % 2),
                        "endpoint": "process",
                        "service": self.service,
                    }
                    for index in range(BASELINE_SAMPLES)
                ]
            )
            persistent.close()

            reopened = GhostTraceStore(path, seed_demo=False)
            try:
                dashboard = reopened.dashboard(self.service)
                self.assertEqual(dashboard["baselines"]["memory_mb"]["state"], "ready")
                self.assertEqual(dashboard["summary"]["samples"], 25)
            finally:
                reopened.close()

    def test_demo_data_contains_all_metric_series_and_alerts(self):
        demo = GhostTraceStore(":memory:")
        try:
            dashboard = demo.dashboard()
            self.assertEqual(dashboard["summary"]["alert_count"], 4)
            self.assertEqual(len(dashboard["metrics"]["memory_mb"]), 28)
            self.assertEqual(len(dashboard["metrics"]["memory_peak_mb"]), 28)
            self.assertEqual(len(dashboard["metrics"]["error_rate_pct"]), 28)
        finally:
            demo.close()

    def test_retention_purges_old_samples_on_ingestion(self):
        self.store.connection.execute(
            """
            INSERT INTO metrics
                (timestamp, received_at, service, metric, value, endpoint)
            VALUES ('2000-01-01T00:00:00.000Z', '2000-01-01T00:00:00.000Z', ?, 'latency_ms', 1, ?)
            """,
            (self.service, self.endpoint),
        )
        self.store.retention_days = 30
        self.store._next_retention_cleanup = 0
        self.add_values([100])
        self.assertEqual(
            [row["value"] for row in self.store.list_metrics(service=self.service)],
            [100],
        )


if __name__ == "__main__":
    unittest.main()
