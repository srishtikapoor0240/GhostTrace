# GhostTrace

**A starter application for spotting gradual performance regressions**

GhostTrace is an educational monitoring prototype. A small agent inside a target app measures request latency, route, HTTP status, response size, and a process memory metric. It batches telemetry to the local GhostTrace collector, stores it in SQLite, and shows baselines and sustained anomalies on a dashboard.

The current version is integration-tested with two different target runtimes:

- Python WSGI (`examples/python_wsgi_app.py`)
- Node.js built-in HTTP (`examples/node_http_app.mjs`)

> **Prototype notice:** These examples are test applications, not production services. The agents collect real measurements from the example apps when run, but memory readings are platform/runtime-specific: Python uses OS peak RSS where available (or traced Python allocations as a fallback), and Node.js reports the JavaScript heap—not full process RSS. GhostTrace identifies unusual performance patterns; it does not prove a bug's root cause.

## Requirements

- Python 3.9 or newer
- Node.js 18 or newer for the Node.js example (uses built-in `fetch`)
- macOS, Linux, or Windows
- No third-party packages

## Start the collector and dashboard

In Terminal 1, start GhostTrace from the project directory:

```bash
cd "$HOME/Documents/GhostTrace"
python3 ghosttrace.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The collector creates a demo source on first run. The dashboard refreshes every five seconds. Use **Reset demo** to clear all collected sources and restore the demo data. Stop the collector with **Control-C**.

By default, telemetry is stored in `ghosttrace.db` beside the application and survives restarts. Database and WAL files are ignored by Git. The default retention period is 30 days.

## Run the Python WSGI target

In Terminal 2, start the included Python app and its middleware:

```bash
cd "$HOME/Documents/GhostTrace"
GHOSTTRACE_SERVICE=python-wsgi-demo \
GHOSTTRACE_URL=http://127.0.0.1:8000 \
python3 -m examples.python_wsgi_app
```

In Terminal 3, send requests to the target:

```bash
curl http://127.0.0.1:8101/
curl "http://127.0.0.1:8101/slow?seconds=0.25"
curl http://127.0.0.1:8101/error
```

Choose `python-wsgi-demo` in the dashboard's **Application** selector and choose an endpoint. The middleware observes the response status and byte count and measures the time until the WSGI response finishes. Query strings, request bodies, and headers are not sent to GhostTrace.

On macOS/Linux, the Python agent periodically samples the process high-water (peak) RSS from the OS without continuously tracing Python allocations. Peak RSS only rises when the process reaches a new high-water mark, so it is useful for detecting growth but is not current RSS. If the Python `resource` module is unavailable, the agent falls back to `tracemalloc` current allocations; that fallback has additional overhead and excludes native allocations.

## Run the Node.js target

In another Terminal, run the Node.js example:

```bash
cd "$HOME/Documents/GhostTrace"
GHOSTTRACE_SERVICE=node-http-demo \
GHOSTTRACE_URL=http://127.0.0.1:8000 \
node examples/node_http_app.mjs
```

Exercise it with:

```bash
curl http://127.0.0.1:8102/
curl "http://127.0.0.1:8102/slow?ms=250"
curl http://127.0.0.1:8102/error
```

Select `node-http-demo` in the dashboard. The Node agent samples `process.memoryUsage().heapUsed` and records response timing, route, status, and response bytes. It does not collect request payloads, headers, or query strings.

## Baseline and alert behavior

For each application, metric, and endpoint, GhostTrace:

1. Ignores the first **5 warm-up readings**.
2. Requires **20 more readings** before establishing a baseline.
3. Checks baseline stability by comparing the medians of the first and second halves of a candidate window. If they differ by more than 20%, it keeps checking instead of learning that drifting window as normal.
4. Uses the median and median absolute deviation (MAD). The upper bound is the median plus the greater of `3 × MAD` or `30%` of the median.
5. Creates an alert when **3 consecutive readings** exceed the upper bound. Three consecutive readings back below the bound resolve the active alert.

Once ready, a baseline stays fixed; it will not silently adapt a later degradation into normal behaviour. The stability guard catches some gradual drift during training, but it cannot recognize a flat, already-degraded service as abnormal without a trusted healthy reference. Start learning when the app is known to be healthy and review the baseline state before relying on alerts.

## Agent configuration

| Environment variable | Python default | Node.js default | Purpose |
| --- | --- | --- | --- |
| `GHOSTTRACE_URL` | `http://127.0.0.1:8000` | same | Collector base URL |
| `GHOSTTRACE_SERVICE` | `python-wsgi-app` | `node-http-app` | Name shown in the dashboard |
| `GHOSTTRACE_MEMORY_INTERVAL` | `10` seconds | — | Python memory sampling interval |
| `GHOSTTRACE_MEMORY_INTERVAL_MS` | — | `10000` ms | Node.js memory sampling interval |
| `GHOSTTRACE_FLUSH_INTERVAL` | `2` seconds | — | Python batch flush interval |
| `GHOSTTRACE_FLUSH_INTERVAL_MS` | — | `2000` ms | Node.js batch flush interval |
| `GHOSTTRACE_BATCH_SIZE` | `25` | `25` | Maximum readings sent in one batch |

The agents queue request measurements and send batches from a background worker so a collector network delay does not block the target's request handler. The queues are bounded; if full, the agent logs that telemetry was dropped.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Dashboard |
| `GET` | `/api/dashboard?service=...&endpoint=...` | Source-specific charts, baseline states, and alerts |
| `GET` | `/api/metrics?service=...` | Recent metric readings |
| `GET` | `/api/alerts` | Active alerts and evidence |
| `POST` | `/api/metrics` | Record one reading or a batch |
| `POST` | `/api/demo/reset` | Clear stored telemetry and restore demo data |

Example batch:

```bash
curl -X POST http://127.0.0.1:8000/api/metrics \
  -H "Content-Type: application/json" \
  -d '{"metrics":[
    {"service":"manual-test","metric":"latency_ms","value":148.2,"endpoint":"/api/orders","status_code":200,"response_bytes":842},
    {"service":"manual-test","metric":"memory_mb","value":72.4,"endpoint":"process","memory_kind":"test"}
  ]}'
```

The collector validates each record and accepts at most 100 records per batch and 64 KiB per HTTP request. A batch is stored atomically: if one reading is invalid, none of its readings are written.

## Storage and local safety

- SQLite uses parameterized SQL, a series index, and write-ahead logging for a local single-machine prototype.
- `GHOSTTRACE_DB_PATH` changes the database file location.
- `GHOSTTRACE_RETENTION_DAYS` sets retention (default `30`, minimum `1`); old metrics and alerts are pruned on startup and during ingestion.
- The collector binds to `127.0.0.1` and has no authentication or TLS. Keep it local; **do not expose this development server to the internet or an untrusted network**.
- For remote use, put an authenticated HTTPS gateway in front of a hardened deployment. Never send secrets, request bodies, or personal data as telemetry.

## Tests and overhead measurement

Run all unit and integration tests:

```bash
python3 -m unittest discover -s tests -v
```

The integration tests launch both included target apps, make HTTP requests, and verify that GhostTrace receives route, duration, status, response-size, and memory readings.

With the collector running, compare the sample apps with instrumentation disabled and enabled:

```bash
python3 examples/benchmark_overhead.py --runtime both --requests 200
```

The benchmark reports observed p50/p95 request latency and median delta for the local examples. Results depend on the machine and workload; they are not a production overhead guarantee. Repeat with representative traffic and measure CPU and memory on the actual service before rollout.

## Current support and global expansion

**Implemented and tested here:** Python WSGI middleware and Node.js core HTTP instrumentation, a local SQLite collector, basic baseline stability checks, batched telemetry, input/size limits, and a dashboard that can switch between reporting applications.

**Not production-ready:** The sample apps are not application-specific business services. There is no authentication, TLS, distributed deployment, reliable offline spool, role-based access, or full-process RSS measurement. Framework-specific behavior outside the two tested adapters still needs validation.

To make GhostTrace support many kinds of applications and deploy globally:

1. Adopt **OpenTelemetry** metric conventions and accept OTLP/HTTP, so language SDKs and existing collectors can export to a common ingestion interface.
2. Add and test adapters incrementally for frameworks such as Express, Flask/FastAPI, Django, Spring, and Go `net/http`; keep the transport and metric schema consistent.
3. Deploy collectors close to services (for example, per host/region), buffer safely during network interruptions, and forward to a central service.
4. Add authenticated agents, TLS/mTLS, authorization, secret-safe configuration, audit logs, and tenant isolation before accepting remote telemetry.
5. Move from local SQLite to managed PostgreSQL/TimescaleDB or a dedicated time-series store; define retention, downsampling, backups, and per-tenant limits.
6. Calibrate baselines per service and traffic cycle, support explicit healthy training windows, and validate alert precision/recall with staged load tests before enabling notifications.

Cross-machine/global operation requires infrastructure, security, and operational work; installing this local prototype alone will not automatically monitor arbitrary applications.

## Project layout

```text
GhostTrace/
├── ghosttrace.py                    # Collector API, SQLite store, baselines, alerts
├── ghosttrace_client.py             # Python telemetry agent and WSGI middleware
├── node/ghosttrace-agent.mjs        # Node.js telemetry agent and HTTP wrapper
├── examples/
│   ├── python_wsgi_app.py           # Instrumented Python target
│   ├── node_http_app.mjs            # Instrumented Node.js target
│   └── benchmark_overhead.py        # Local instrumented/uninstrumented comparison
├── static/                          # Browser dashboard
└── tests/                           # Storage, baseline, and cross-app tests
```

**Version 0.2.0** — SQLite persistence, source selection, Python and Node.js example agents, stable-window baseline training, batched ingestion, retention, and cross-runtime integration tests.
