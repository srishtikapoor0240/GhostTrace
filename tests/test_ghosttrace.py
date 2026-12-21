import os
import tempfile
import unittest

from ghosttrace import (
    BASELINE_SAMPLES,
    WARMUP_SAMPLES,
    GhostTraceStore,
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

    def test_demo_data_contains_memory_and_latency_alerts(self):
        demo = GhostTraceStore(":memory:")
        try:
            dashboard = demo.dashboard()
            self.assertEqual(dashboard["summary"]["alert_count"], 2)
            self.assertEqual(len(dashboard["metrics"]["memory_mb"]), 28)
        finally:
            demo.close()

    def test_retention_purges_old_samples_on_ingestion(self):
        self.store.connection.execute(
            """
            INSERT INTO metrics
                (timestamp, service, metric, value, endpoint)
            VALUES ('2000-01-01T00:00:00.000Z', ?, 'latency_ms', 1, ?)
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
