import unittest

from ghosttrace import GhostTraceStore, robust_profile


class GhostTraceDetectionTests(unittest.TestCase):
    def setUp(self):
        self.store = GhostTraceStore()
        self.store.records = []
        self.store.alerts = []

    def add(self, value):
        return self.store.add_record(
            {"metric": "latency_ms", "value": value, "endpoint": "/api/test"}
        )

    def test_baseline_uses_median_and_robust_upper_bound(self):
        profile = robust_profile([100, 101, 100, 99, 100])
        self.assertEqual(profile, {"median": 100, "upper": 130})

    def test_sustained_degradation_creates_alert_with_evidence(self):
        for _ in range(24):
            self.add(100)
        for value in (150, 160, 170):
            self.add(value)

        alerts = self.store.dashboard()["alerts"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["endpoint"], "/api/test")
        self.assertEqual(len(alerts[0]["evidence"]), 3)

    def test_single_spike_does_not_create_alert(self):
        for _ in range(24):
            self.add(100)
        self.add(180)
        self.add(100)
        self.add(100)

        self.assertEqual(self.store.dashboard()["alerts"], [])

    def test_invalid_metric_value_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "finite, non-negative"):
            self.store.add_record(
                {"metric": "memory_mb", "value": float("nan"), "endpoint": "process"}
            )

    def test_demo_data_shows_both_memory_and_latency_alerts(self):
        dashboard = GhostTraceStore().dashboard()
        alerted_metrics = {alert["metric"] for alert in dashboard["alerts"]}
        self.assertEqual(alerted_metrics, {"memory_mb", "latency_ms"})


if __name__ == "__main__":
    unittest.main()
