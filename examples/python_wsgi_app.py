"""A small order-management app instrumented with GhostTrace's Python agent."""

import gc
import json
import os
import time
import threading
from pathlib import Path
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

from ghosttrace_client import TelemetryAgent, instrument_wsgi


ROOT = Path(__file__).resolve().parent
APP_ID = "ghosttrace-python-wsgi-sample"
MAX_LAB_MEMORY_BYTES = 20 * 1024 * 1024
LAB_MEMORY_CHUNK_BYTES = 2 * 1024 * 1024
PRODUCTS = [
    {"id": "desk-lamp", "name": "Arc Desk Lamp", "category": "Workspace", "price": 48, "stock": 18, "color": "#e6b778"},
    {"id": "travel-mug", "name": "Field Travel Mug", "category": "Everyday", "price": 26, "stock": 42, "color": "#83c6b0"},
    {"id": "notebook", "name": "Studio Notebook Set", "category": "Stationery", "price": 18, "stock": 31, "color": "#a7a4e8"},
    {"id": "headphones", "name": "Cloudline Headphones", "category": "Electronics", "price": 129, "stock": 9, "color": "#86b6e4"},
]
ORDERS = []
ORDERS_LOCK = threading.Lock()
LAB_MEMORY = []
LAB_MEMORY_BYTES = 0
CPU_SINK = 0
AGENT = None


def _json_response(start_response, status, value):
    body = json.dumps(value).encode("utf-8")
    start_response(
        status,
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ],
    )
    return [body]


def _text_response(start_response, status, body):
    start_response(
        status,
        [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def _file_response(start_response, filename, content_type):
    body = (ROOT / filename).read_bytes()
    start_response(
        "200 OK",
        [("Content-Type", content_type), ("Content-Length", str(len(body)))],
    )
    return [body]


def application(environ, start_response):
    global LAB_MEMORY_BYTES, CPU_SINK
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET")

    if path == "/__ghosttrace/lab/identity" and method == "GET":
        return _json_response(
            start_response,
            "200 OK",
            {
                "app_id": APP_ID,
                "service": os.environ.get("GHOSTTRACE_SERVICE", "python-wsgi-app"),
                "instrumented": AGENT is not None,
            },
        )
    if path == "/__ghosttrace/lab/clear-memory" and method == "GET":
        LAB_MEMORY.clear()
        LAB_MEMORY_BYTES = 0
        gc.collect()
        return _json_response(start_response, "200 OK", {"cleared": True})
    if path == "/__ghosttrace/lab/sample-memory" and method == "GET":
        if AGENT is not None:
            AGENT.record_memory()
        return _json_response(start_response, "200 OK", {"sampled": AGENT is not None})
    if path == "/__ghosttrace/lab/fault" and method == "GET":
        query = parse_qs(environ.get("QUERY_STRING", ""))
        scenario = query.get("scenario", ["warmup"])[0]
        if scenario not in ("warmup", "latency", "memory", "cpu", "errors"):
            return _json_response(start_response, "400 Bad Request", {"error": "invalid scenario"})
        try:
            delay_ms = min(max(int(query.get("delay_ms", ["700"])[0]), 0), 2000)
        except ValueError:
            return _json_response(start_response, "400 Bad Request", {"error": "invalid delay"})
        if scenario == "latency":
            time.sleep(delay_ms / 1000)
        elif scenario == "memory" and LAB_MEMORY_BYTES < MAX_LAB_MEMORY_BYTES:
            chunk_size = min(LAB_MEMORY_CHUNK_BYTES, MAX_LAB_MEMORY_BYTES - LAB_MEMORY_BYTES)
            LAB_MEMORY.append(bytearray(chunk_size))
            LAB_MEMORY_BYTES += chunk_size
        elif scenario == "cpu":
            deadline = time.perf_counter() + min(delay_ms, 250) / 1000
            while time.perf_counter() < deadline:
                CPU_SINK = (CPU_SINK * 33 + 17) % 1000003
        status = "500 Internal Server Error" if scenario == "errors" else "200 OK"
        return _json_response(
            start_response,
            status,
            {
                "scenario": scenario,
                "simulated_memory_mb": round(LAB_MEMORY_BYTES / (1024 * 1024), 1),
                "cpu_work_value": CPU_SINK if scenario == "cpu" else None,
            },
        )

    static_files = {
        "/": ("storefront.html", "text/html; charset=utf-8"),
        "/storefront.css": ("storefront.css", "text/css; charset=utf-8"),
        "/storefront.js": ("storefront.js", "text/javascript; charset=utf-8"),
    }
    if path in static_files and method == "GET":
        return _file_response(start_response, *static_files[path])
    if path == "/api/products" and method == "GET":
        return _json_response(start_response, "200 OK", {"products": PRODUCTS})
    if path == "/api/orders" and method == "GET":
        with ORDERS_LOCK:
            orders = list(reversed(ORDERS[-20:]))
        return _json_response(start_response, "200 OK", {"orders": orders})
    if path == "/api/orders" and method == "POST":
        try:
            length = int(environ.get("CONTENT_LENGTH") or "0")
            if length <= 0 or length > 16 * 1024:
                raise ValueError("order body must be between 1 and 16384 bytes")
            payload = json.loads(environ["wsgi.input"].read(length))
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or not items or len(items) > len(PRODUCTS):
                raise ValueError("choose at least one valid product")
            product_index = {product["id"]: product for product in PRODUCTS}
            order_items = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("invalid order item")
                product = product_index.get(item.get("product_id"))
                quantity = item.get("quantity")
                if (
                    product is None
                    or isinstance(quantity, bool)
                    or not isinstance(quantity, int)
                    or not 1 <= quantity <= 10
                    or quantity > product["stock"]
                ):
                    raise ValueError("invalid product, quantity, or available stock")
                order_items.append(
                    {
                        "product_id": product["id"],
                        "name": product["name"],
                        "quantity": quantity,
                        "unit_price": product["price"],
                    }
                )
            total = sum(item["quantity"] * item["unit_price"] for item in order_items)
            with ORDERS_LOCK:
                for item in order_items:
                    product_index[item["product_id"]]["stock"] -= item["quantity"]
                order = {
                    "id": "GT-%04d" % (len(ORDERS) + 1),
                    "items": order_items,
                    "total": total,
                    "status": "Processing",
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
                ORDERS.append(order)
            return _json_response(start_response, "201 Created", {"order": order})
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            return _json_response(start_response, "400 Bad Request", {"error": str(error)})

    if path == "/error":
        return _text_response(
            start_response, "500 Internal Server Error", b"sample error response"
        )
    if path == "/slow":
        query = parse_qs(environ.get("QUERY_STRING", ""))
        try:
            seconds = min(max(float(query.get("seconds", ["0.05"])[0]), 0), 2)
        except ValueError:
            seconds = 0.05
        time.sleep(seconds)
        return _text_response(start_response, "200 OK", b"slow route complete")
    return _text_response(start_response, "404 Not Found", b"not found")


def main():
    global AGENT
    port = int(os.environ.get("TARGET_PORT", "8101"))
    app = application
    if os.environ.get("GHOSTTRACE_ENABLED", "1") != "0":
        AGENT = TelemetryAgent()
        app = instrument_wsgi(application, AGENT)
    print("Python order app listening at http://127.0.0.1:%s" % port)
    try:
        with make_server("127.0.0.1", port, app) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if AGENT:
            AGENT.close()


if __name__ == "__main__":
    main()
