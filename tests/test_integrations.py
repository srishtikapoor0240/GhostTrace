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
        self.request(base_url + "/error")
        self.request(base_url + "/missing?token=not-recorded")

        deadline = time.monotonic() + 8
        records = []
        while time.monotonic() < deadline:
            records = self.store.list_metrics(500, service)
            memory = [row for row in records if row["metric"] == "memory_mb"]
            slow_requests = [
                row for row in records
                if row["metric"] == "latency_ms" and row["endpoint"] == "/slow"
            ]
            latency_records = [row for row in records if row["metric"] == "latency_ms"]
            error_recorded = any(
                row["endpoint"] == "/error" and row["status_code"] == 500
                for row in latency_records
            )
            missing_recorded = any(
                row["endpoint"] == "/missing" and row["status_code"] == 404
                for row in latency_records
            )
            if memory and len(slow_requests) >= 30 and error_recorded and missing_recorded:
                break
            time.sleep(0.05)

        latency_records = [row for row in records if row["metric"] == "latency_ms"]
        self.assertGreaterEqual(len(slow_requests), 30)
        self.assertTrue(all(row["status_code"] == 200 for row in slow_requests))
        self.assertTrue(all(row["response_bytes"] > 0 for row in slow_requests))
        self.assertTrue(all(row["value"] > 0 for row in slow_requests))
        self.assertTrue(any(row["endpoint"] == "/error" and row["status_code"] == 500 for row in latency_records))
        self.assertTrue(any(row["endpoint"] == "/missing" and row["status_code"] == 404 for row in latency_records))
        observed_memory_kinds = {row["memory_kind"] for row in memory}
        if memory_kind == "python":
            self.assertTrue(
                observed_memory_kinds
                & {"python_peak_rss", "python_tracemalloc_current"}
            )
        else:
            self.assertIn(memory_kind, observed_memory_kinds)
        self.assertTrue(all("token=" not in row["endpoint"] for row in latency_records))

        selected = self.store.dashboard(service, "/slow")
        self.assertEqual(selected["selected_service"], service)
        self.assertGreaterEqual(selected["summary"]["samples"], 30)
        dashboard_url = (
            "http://127.0.0.1:%s/api/dashboard?service=%s&endpoint=%%2Fslow"
            % (self.gateway_port, service)
        )
        with urllib.request.urlopen(dashboard_url, timeout=3) as response:
            dashboard = json.loads(response.read())
        self.assertEqual(dashboard["selected_service"], service)
        self.assertEqual(dashboard["selected_endpoint"], "/slow")

    def test_python_wsgi_app_sends_real_request_and_memory_metrics(self):
        self.exercise_app("python", "python-wsgi-integration", "python")

    def test_node_http_app_sends_real_request_and_heap_metrics(self):
        self.exercise_app("node", "node-http-integration", "node_heap_used")


if __name__ == "__main__":
    unittest.main()
