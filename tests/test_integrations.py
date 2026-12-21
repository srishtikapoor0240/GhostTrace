import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from ghosttrace import GhostTraceStore, make_handler


ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class ApplicationAgentIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.temporary_directory.name, "integration.db")
        self.store = GhostTraceStore(db_path, seed_demo=False)
        self.gateway = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.store)
        )
        self.gateway_port = self.gateway.server_address[1]
        self.gateway_thread = threading.Thread(
            target=self.gateway.serve_forever, daemon=True
        )
        self.gateway_thread.start()
        self.target = None

    def tearDown(self):
        if self.target is not None:
            self.target.terminate()
            try:
                self.target.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.target.kill()
                self.target.wait(timeout=5)
        self.gateway.shutdown()
        self.gateway.server_close()
        self.gateway_thread.join(timeout=3)
        self.store.close()
        self.temporary_directory.cleanup()

    def request(self, url):
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def post_json(self, url, payload):
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def wait_for_target(self, url):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.target.poll() is not None:
                self.fail("target application exited before becoming ready")
            try:
                return self.request(url)
            except (urllib.error.URLError, TimeoutError, OSError):
                time.sleep(0.05)
        self.fail("target application did not start")

    def exercise_app(self, runtime, service, memory_kind):
        port = free_port()
        environment = os.environ.copy()
        environment.update(
            {
                "TARGET_PORT": str(port),
                "GHOSTTRACE_URL": "http://127.0.0.1:%s" % self.gateway_port,
                "GHOSTTRACE_SERVICE": service,
                "GHOSTTRACE_MEMORY_INTERVAL": "0.1",
                "GHOSTTRACE_MEMORY_INTERVAL_MS": "100",
                "GHOSTTRACE_FLUSH_INTERVAL": "0.05",
                "GHOSTTRACE_FLUSH_INTERVAL_MS": "50",
            }
        )
        if runtime == "python":
            command = [sys.executable, "-m", "examples.python_wsgi_app"]
        else:
            command = ["node", str(ROOT / "examples" / "node_http_app.mjs")]
        self.target = subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        base_url = "http://127.0.0.1:%s" % port
        status, _ = self.wait_for_target(base_url + "/")
        self.assertEqual(status, 200)

        for _ in range(30):
            status, body = self.request(base_url + "/slow?seconds=0.005" if runtime == "python" else base_url + "/slow?ms=5")
            self.assertEqual(status, 200)
            self.assertIn(b"slow route", body)
        for _ in range(3):
            self.request(base_url + "/error")
        self.request(base_url + "/missing?token=not-recorded")
        self.request(base_url + "/users/123")
        self.request(base_url + "/users/456")

        deadline = time.monotonic() + 8
        records = []
        while time.monotonic() < deadline:
            records = self.store.list_metrics(500, service)
            memory = [row for row in records if row["metric"] == "memory_mb"]
            peak_memory = [
                row for row in records if row["metric"] == "memory_peak_mb"
            ]
            slow_requests = [
                row for row in records
                if row["metric"] == "latency_ms" and row["endpoint"] == "/slow"
            ]
            latency_records = [row for row in records if row["metric"] == "latency_ms"]
            error_rate_records = [
                row for row in records if row["metric"] == "error_rate_pct"
            ]
            error_recorded = any(
                row["endpoint"] == "/error" and row["status_code"] == 500
                for row in latency_records
            )
            missing_recorded = any(
                row["endpoint"] == "/missing" and row["status_code"] == 404
                for row in latency_records
            )
            normalized_routes = [
                row for row in latency_records if row["endpoint"] == "/users/:id"
            ]
            if (
                memory
                and peak_memory
                and error_rate_records
                and len(slow_requests) >= 30
                and error_recorded
                and missing_recorded
                and len(normalized_routes) == 2
            ):
                break
            time.sleep(0.05)

        latency_records = [row for row in records if row["metric"] == "latency_ms"]
        peak_memory = [row for row in records if row["metric"] == "memory_peak_mb"]
        error_rate_records = [
            row for row in records if row["metric"] == "error_rate_pct"
        ]
        self.assertGreaterEqual(len(slow_requests), 30)
        self.assertTrue(all(row["status_code"] == 200 for row in slow_requests))
        self.assertTrue(all(row["response_bytes"] > 0 for row in slow_requests))
        self.assertTrue(all(row["value"] > 0 for row in slow_requests))
        self.assertTrue(any(row["endpoint"] == "/error" and row["status_code"] == 500 for row in latency_records))
        self.assertTrue(any(row["endpoint"] == "/missing" and row["status_code"] == 404 for row in latency_records))
        self.assertEqual(
            len([row for row in latency_records if row["endpoint"] == "/users/:id"]),
            2,
        )
        self.assertTrue(all(row["endpoint"] == "application" for row in error_rate_records))
        self.assertTrue(all("timestamp" in row and "received_at" in row for row in records))
        observed_memory_kinds = {row["memory_kind"] for row in memory}
        if memory_kind == "python":
            self.assertIn("python_process_rss", observed_memory_kinds)
            self.assertIn("python_peak_rss", {row["memory_kind"] for row in peak_memory})
        else:
            self.assertIn("node_process_rss", observed_memory_kinds)
            self.assertIn(
                "node_observed_peak_rss",
                {row["memory_kind"] for row in peak_memory},
            )
        self.assertTrue(all("token=" not in row["endpoint"] for row in latency_records))

        selected = self.store.dashboard(service, "/slow")
        self.assertEqual(selected["selected_service"], service)
        self.assertGreaterEqual(selected["summary"]["samples"], 30)
        self.assertTrue(selected["service_status"][service]["reporting"])
        self.assertEqual(selected["baselines"]["error_rate_pct"]["state"], "ready")
        self.assertTrue(
            any(alert["metric"] == "error_rate_pct" for alert in selected["alerts"])
        )
        dashboard_url = (
            "http://127.0.0.1:%s/api/dashboard?service=%s&endpoint=%%2Fslow"
            % (self.gateway_port, service)
        )
        with urllib.request.urlopen(dashboard_url, timeout=3) as response:
            dashboard = json.loads(response.read())
        self.assertEqual(dashboard["selected_service"], service)
        self.assertEqual(dashboard["selected_endpoint"], "/slow")
        alerts_url = "http://127.0.0.1:%s/api/alerts?service=%s" % (
            self.gateway_port,
            service,
        )
        with urllib.request.urlopen(alerts_url, timeout=3) as response:
            alerts = json.loads(response.read())["alerts"]
        self.assertTrue(any(alert["metric"] == "error_rate_pct" for alert in alerts))

    def test_python_wsgi_app_sends_real_request_and_memory_metrics(self):
        self.exercise_app("python", "python-wsgi-integration", "python")

    def test_node_http_app_sends_real_request_and_rss_metrics(self):
        self.exercise_app("node", "node-http-integration", "node_process_rss")

    def test_demo_reset_requires_confirmation_and_preserves_real_metrics(self):
        self.store.add_metrics(
            [
                {
                    "service": "real-app",
                    "metric": "latency_ms",
                    "value": 20,
                    "endpoint": "/",
                }
            ]
        )
        url = "http://127.0.0.1:%s/api/demo/reset" % self.gateway_port
        status, _ = self.post_json(url, {})
        self.assertEqual(status, 400)

        status, _ = self.post_json(url, {"confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.store.list_metrics(service="real-app")), 1)
        self.assertGreater(len(self.store.list_metrics(service="GhostTrace Demo")), 0)

    def test_alert_api_lists_all_applications_and_filters_by_service(self):
        for service in ("app-one", "app-two"):
            metrics = [
                {
                    "service": service,
                    "metric": "latency_ms",
                    "value": 900,
                    "endpoint": "/route",
                }
                for _ in range(5)
            ]
            metrics.extend(
                {
                    "service": service,
                    "metric": "latency_ms",
                    "value": 100 + index % 3,
                    "endpoint": "/route",
                }
                for index in range(20)
            )
            metrics.extend(
                {
                    "service": service,
                    "metric": "latency_ms",
                    "value": 180 + index,
                    "endpoint": "/route",
                }
                for index in range(3)
            )
            self.store.add_metrics(metrics)

        base_url = "http://127.0.0.1:%s/api/alerts" % self.gateway_port
        with urllib.request.urlopen(base_url, timeout=3) as response:
            all_alerts = json.loads(response.read())["alerts"]
        with urllib.request.urlopen(base_url + "?service=app-one", timeout=3) as response:
            app_alerts = json.loads(response.read())["alerts"]
        self.assertEqual({alert["service"] for alert in all_alerts}, {"app-one", "app-two"})
        self.assertEqual({alert["service"] for alert in app_alerts}, {"app-one"})


if __name__ == "__main__":
    unittest.main()
