import threading
import time
import unittest
from unittest.mock import patch

from ghosttrace_client import TelemetryAgent


class TelemetryAgentRetryTests(unittest.TestCase):
    def test_failed_batch_is_retained_and_retried_with_original_reading(self):
        attempts = []
        attempt_times = []
        delivered = threading.Event()

        def send_batch(_agent, batch):
            attempts.append((_agent.service, [dict(record) for record in batch]))
            attempt_times.append(time.monotonic())
            if len(attempts) < 3:
                return False
            delivered.set()
            return True

        with patch.object(TelemetryAgent, "_send", send_batch):
            agent = TelemetryAgent(
                gateway_url="http://127.0.0.1:1",
                service="retry-test",
                memory_interval=60,
                flush_interval=0.05,
                heartbeat_interval=60,
                batch_size=1,
            )
            agent.record_request(
                "/users/123",
                12,
                200,
                42,
                observed_at="2025-01-02T03:04:05.000Z",
            )
            try:
                self.assertTrue(delivered.wait(3))
            finally:
                agent.close()

        self.assertGreaterEqual(len(attempts), 3)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(attempts[1], attempts[2])
        self.assertGreaterEqual(attempt_times[1] - attempt_times[0], 0.2)
        self.assertGreaterEqual(attempt_times[2] - attempt_times[1], 0.4)
        self.assertEqual(attempts[0][0], "retry-test")
        self.assertEqual(attempts[0][1][0]["endpoint"], "/users/:id")
        self.assertEqual(
            attempts[0][1][0]["timestamp"], "2025-01-02T03:04:05.000Z"
        )


if __name__ == "__main__":
    unittest.main()
