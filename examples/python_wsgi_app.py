"""A small WSGI application instrumented with GhostTrace's Python agent."""

import os
import time
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

from ghosttrace_client import TelemetryAgent, instrument_wsgi


def application(environ, start_response):
    path = environ.get("PATH_INFO", "/")
    if path == "/error":
        status, body = "500 Internal Server Error", b"sample error response"
    elif path == "/slow":
        query = parse_qs(environ.get("QUERY_STRING", ""))
        seconds = min(max(float(query.get("seconds", ["0.05"])[0]), 0), 2)
        time.sleep(seconds)
        status, body = "200 OK", b"slow route complete"
    elif path == "/":
        status, body = "200 OK", b"GhostTrace Python WSGI sample app"
    else:
        status, body = "404 Not Found", b"not found"
    start_response(
        status,
        [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


def main():
    port = int(os.environ.get("TARGET_PORT", "8101"))
    agent = None
    app = application
    if os.environ.get("GHOSTTRACE_ENABLED", "1") != "0":
        agent = TelemetryAgent()
        app = instrument_wsgi(application, agent)
    print("Python WSGI target listening at http://127.0.0.1:%s" % port)
    try:
        with make_server("127.0.0.1", port, app) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if agent:
            agent.close()


if __name__ == "__main__":
    main()
