"""Compare sample-app request latency with the GhostTrace adapter off and on."""

import argparse
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_for_server(process, url):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("sample app exited before becoming ready")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                response.read()
                return
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.05)
    raise TimeoutError("sample app did not start")


def request_time(url):
    started = time.perf_counter()
    with urllib.request.urlopen(url, timeout=5) as response:
        response.read()
        if response.status != 200:
            raise RuntimeError("sample app returned HTTP %s" % response.status)
    return (time.perf_counter() - started) * 1000


def run_sample(runtime, instrumented, request_count, gateway_url):
    port = free_port()
    service = "benchmark-%s-%s" % (
        runtime,
        "instrumented" if instrumented else "plain",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "TARGET_PORT": str(port),
            "GHOSTTRACE_URL": gateway_url,
            "GHOSTTRACE_SERVICE": service,
            "GHOSTTRACE_ENABLED": "1" if instrumented else "0",
        }
    )
    if runtime == "python":
        command = [sys.executable, "-m", "examples.python_wsgi_app"]
    else:
        command = ["node", str(ROOT / "examples" / "node_http_app.mjs")]
    process = subprocess.Popen(
        command,
        cwd=ROOT,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = "http://127.0.0.1:%s/" % port
    try:
        wait_for_server(process, url)
        for _ in range(20):
            request_time(url)
        samples = [request_time(url) for _ in range(request_count)]
        return samples
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def percentile(samples, fraction):
    ordered = sorted(samples)
    index = min(int((len(ordered) - 1) * fraction), len(ordered) - 1)
    return ordered[index]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--runtime", choices=("python", "node", "both"), default="both")
    parser.add_argument(
        "--gateway",
        default=os.environ.get("GHOSTTRACE_URL", "http://127.0.0.1:8000"),
    )
    args = parser.parse_args()
    if args.requests < 20:
        parser.error("--requests must be at least 20")
    gateway = args.gateway.rstrip("/")
    try:
        with urllib.request.urlopen(gateway + "/api/dashboard", timeout=2) as response:
            if response.status != 200:
                raise RuntimeError("GhostTrace gateway returned HTTP %s" % response.status)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        parser.error("start GhostTrace first; gateway is unavailable: %s" % error)

    runtimes = ("python", "node") if args.runtime == "both" else (args.runtime,)
    for runtime in runtimes:
        plain = run_sample(runtime, False, args.requests, gateway)
        instrumented = run_sample(runtime, True, args.requests, gateway)
        plain_p50, plain_p95 = percentile(plain, 0.50), percentile(plain, 0.95)
        measured_p50, measured_p95 = percentile(instrumented, 0.50), percentile(instrumented, 0.95)
        overhead = ((measured_p50 - plain_p50) / plain_p50 * 100) if plain_p50 else 0
        print(
            "%s: plain p50 %.2f ms / p95 %.2f ms; instrumented p50 %.2f ms / "
            "p95 %.2f ms; median delta %+.1f%%"
            % (runtime, plain_p50, plain_p95, measured_p50, measured_p95, overhead)
        )
    print("Measurements are local sample-app results, not a production overhead guarantee.")


if __name__ == "__main__":
    main()
