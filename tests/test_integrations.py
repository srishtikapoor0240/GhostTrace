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
from unittest.mock import patch

import ghosttrace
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

    def post_json(self, url, payload, timeout=3):
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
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
        status, storefront = self.wait_for_target(base_url + "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Fieldwork", storefront)
        status, products_body = self.request(base_url + "/api/products")
        self.assertEqual(status, 200)
        products = json.loads(products_body)["products"]
        self.assertEqual(len(products), 4)
        status, order_body = self.post_json(
            base_url + "/api/orders",
            {"items": [{"product_id": "travel-mug", "quantity": 2}]},
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(order_body)["order"]["total"], 52)
        status, orders_body = self.request(base_url + "/api/orders")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(orders_body)["orders"]), 1)
        status, stock_body = self.request(base_url + "/api/products")
        self.assertEqual(status, 200)
        travel_mug = next(
            product
            for product in json.loads(stock_body)["products"]
            if product["id"] == "travel-mug"
        )
        self.assertEqual(travel_mug["stock"], 40)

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

    def exercise_fault_lab(self, runtime, target_id, service):
        port = free_port()
        target_config = {
            **ghosttrace.LAB_TARGETS[target_id],
            "port": port,
        }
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
        command = (
            [sys.executable, "-m", "examples.python_wsgi_app"]
            if runtime == "python"
            else ["node", str(ROOT / "examples" / "node_http_app.mjs")]
        )
        with patch.dict(ghosttrace.LAB_TARGETS, {target_id: target_config}):
            self.target = subprocess.Popen(
                command,
                cwd=ROOT,
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            target_url = "http://127.0.0.1:%s" % port
            status, _ = self.wait_for_target(target_url + "/")
            self.assertEqual(status, 200)

            status, body = self.request(
                "http://127.0.0.1:%s/api/lab/targets" % self.gateway_port
            )
            self.assertEqual(status, 200)
            targets = json.loads(body)["targets"]
            matching_target = next(item for item in targets if item["id"] == target_id)
            self.assertTrue(matching_target["available"])
            self.assertTrue(matching_target["instrumented"])

            lab_url = "http://127.0.0.1:%s/api/lab" % self.gateway_port
            status, _ = self.post_json(
                lab_url + "/run",
                {"target": target_id, "scenario": "latency", "requests": 11},
            )
            self.assertEqual(status, 400)
            status, _ = self.post_json(lab_url + "/run", {"target": "other-app"})
            self.assertEqual(status, 400)
            status, _ = self.post_json(lab_url + "/run", {"target": []})
            self.assertEqual(status, 400)
            status, _ = self.post_json(
                lab_url + "/run",
                {"target": target_id, "scenario": "latency", "requests": 1},
            )
            self.assertEqual(status, 409)

            status, body = self.post_json(
                lab_url + "/prepare", {"target": target_id}, timeout=15
            )
            if status != 200:
                details = [
                    row["value"]
                    for row in self.store.list_metrics(500, service)
                    if row["metric"] == "latency_ms"
                    and row["endpoint"] == ghosttrace.LAB_FAULT_ENDPOINT
                ]
                self.fail("%s; observed lab latency samples: %r" % (body.decode(), details))
            prepared = json.loads(body)
            self.assertEqual(prepared["requests"], 30)
            self.assertEqual(prepared["memory_samples"], 30)
            self.assertTrue(all(prepared["baselines"].values()))
            status, _ = self.post_json(
                lab_url + "/prepare", {"target": target_id}, timeout=3
            )
            self.assertEqual(status, 409)

            for scenario, count, delay, expected_status in (
                ("latency", 3, 50, 200),
                ("memory", 10, 50, 200),
                ("cpu", 2, 50, 200),
                ("errors", 4, 50, 500),
            ):
                status, body = self.post_json(
                    lab_url + "/run",
                    {
                        "target": target_id,
                        "scenario": scenario,
                        "requests": count,
                        "delay_ms": delay,
                    },
                    timeout=15,
                )
                self.assertEqual(status, 200, body.decode())
                run = json.loads(body)
                self.assertEqual(len(run["results"]), count)
                self.assertTrue(
                    all(item["status_code"] == expected_status for item in run["results"])
                )

            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                alerts = self.store.list_alerts(service=service, status="all")
                if any(alert["metric"] == "error_rate_pct" for alert in alerts):
                    break
                time.sleep(0.05)
            self.assertTrue(any(alert["metric"] == "error_rate_pct" for alert in alerts))
            self.assertTrue(
                all(alert["evidence"] and alert["severity"] for alert in alerts)
            )
            self.assertTrue(
                all(
                    (alert["status"] == "resolved") == bool(alert["resolved_at"])
                    for alert in alerts
                )
            )
            self.assertTrue(any(alert["status"] == "active" for alert in alerts))
            latency_baseline = self.store._get_baseline(
                service, "latency_ms", ghosttrace.LAB_FAULT_ENDPOINT
            )
            lab_latencies = [
                row["value"]
                for row in self.store.list_metrics(500, service)
                if row["metric"] == "latency_ms"
                and row["endpoint"] == ghosttrace.LAB_FAULT_ENDPOINT
            ]
            self.assertTrue(any(value > latency_baseline["upper_bound"] for value in lab_latencies))
            memory_baseline = self.store._get_baseline(service, "memory_mb", "process")
            memory_samples = [
                row["value"]
                for row in self.store.list_metrics(500, service)
                if row["metric"] == "memory_mb" and row["endpoint"] == "process"
            ]
            self.assertTrue(any(value > memory_baseline["upper_bound"] for value in memory_samples))

            for path in ("/lab", "/incidents", "/incident"):
                page_status, page_body = self.request(
                    "http://127.0.0.1:%s%s" % (self.gateway_port, path)
                )
                self.assertEqual(page_status, 200)
                self.assertIn(b"<!doctype html>", page_body.lower())
            app_status, app_body = self.request(target_url + "/")
            self.assertEqual(app_status, 200)
            self.assertIn(b"Fieldwork", app_body)

            self.target.terminate()
            self.target.wait(timeout=5)
            self.target = None

    def test_fault_lab_is_bounded_and_runs_against_both_sample_apps(self):
        self.exercise_fault_lab("python", "python-wsgi", "python-lab-integration")
        self.exercise_fault_lab("node", "node-http", "node-lab-integration")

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
