# GhostTrace

**A starter application for spotting gradual performance regressions**

GhostTrace is an educational monitoring prototype. A small agent inside a target app measures request latency, route, HTTP status, response size, and a process memory metric. It batches telemetry to the local GhostTrace collector, stores it in SQLite, and shows baselines and sustained anomalies on a dashboard. The included sample apps also provide a small order-management storefront, a bounded fault lab, and incident investigation pages.

The current version is integration-tested with two different target runtimes:

- Python WSGI (`examples/python_wsgi_app.py`)
- Node.js built-in HTTP (`examples/node_http_app.mjs`)

> **Prototype notice:** These examples are test applications, not production services. GhostTrace identifies unusual performance patterns; it does not inspect source code or prove an issue's root cause. Python reports current process RSS and its OS high-water mark separately where supported. Node.js reports current RSS and the highest RSS observed by its periodic sampler.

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

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The collector creates a synthetic demo source on first run. The dashboard refreshes every five seconds. **Reset demo** asks for confirmation and only replaces synthetic demo data; readings from connected applications are preserved. Stop the collector with **Control-C**.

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

On macOS, the Python agent periodically reads current process RSS from `ps` and reports the OS high-water RSS as a separate `memory_peak_mb` metric. Linux uses `/proc/self/statm` for current RSS. If the `resource` module is unavailable, the peak falls back to traced Python allocations; that fallback is not full process memory and has additional overhead.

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

Select `node-http-demo` in the dashboard. The Node agent samples current process RSS and the maximum RSS observed by its sampler, along with response timing, route, status, and response bytes. Its peak is sampled, not the operating system's exact lifetime high-water mark. It does not collect request payloads, headers, or query strings.

Open the sample apps to explore the order-management storefront:

- Python: [http://127.0.0.1:8101](http://127.0.0.1:8101)
- Node.js: [http://127.0.0.1:8102](http://127.0.0.1:8102)

Each storefront has a small product catalog, a local cart, sample order placement, and an in-memory recent-orders list. Checkout does **not** collect payment details or contact an external service. Orders are only stored in that sample-app process and disappear when it restarts.

## Fault Simulation Lab and incident reports

With the collector and at least one instrumented sample app running, open [http://127.0.0.1:8000/lab](http://127.0.0.1:8000/lab):

1. Select the running Python or Node.js sample. The collector checks a fixed localhost port and verifies that the response identifies the expected instrumented GhostTrace sample app.
2. Select **Prepare baseline**. GhostTrace sends 30 harmless warm-up requests, plus 30 separate memory samples. It waits for stable latency, current-memory, peak-memory, and error-rate baselines. Existing learned baselines stay fixed and cannot be overwritten by a later degraded period.
3. Choose latency, memory growth, CPU work, or HTTP errors. Run at most 10 requests. Artificial latency is capped at 2,000 ms per request, CPU work at 250 ms per request, and simulated memory at 20 MB. A single lab action runs at a time.
4. Visit the dashboard to see the readings and open an alert, or use **Incidents** to inspect active and resolved history, severity, detection/resolution times, baseline/threshold/observed values, confirming readings, and cautious investigation suggestions.

These are real requests to the bundled local demo apps, not a visual preview. The collector does not accept a user-supplied URL and disables environment proxies and redirects for lab target requests. The memory test releases its retained allocations before each memory run; RSS can remain elevated until the sample process releases memory or restarts. The lab is a local demonstration feature, not a production load-testing tool.

## Baseline and alert behavior

For each application, metric, and endpoint, GhostTrace:

1. Ignores the first **5 warm-up readings**.
2. Requires **20 more readings** before establishing a baseline.
3. Checks baseline stability by comparing the medians of the first and second halves of a candidate window. If they differ by more than 20%, it keeps checking instead of learning that drifting window as normal.
4. Uses the median and median absolute deviation (MAD). The upper bound is the median plus the greater of `3 × MAD` or `30%` of the median.
5. Creates an alert when **3 consecutive readings** exceed the upper bound. Three consecutive readings back below the bound resolve the active alert.

The agents also calculate an HTTP error rate over the most recent **50 requests across the application** (responses with status 400 or higher count as errors). GhostTrace learns a separate baseline for this rate and can alert on sustained increases even when response latency itself is normal. App-wide error rates are shown separately from the selected route's latency.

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
| `GHOSTTRACE_HEARTBEAT_INTERVAL` | `10` seconds | — | Python app liveness interval |
| `GHOSTTRACE_HEARTBEAT_INTERVAL_MS` | — | `10000` ms | Node.js app liveness interval |

The agents capture observation timestamps before sending telemetry, normalize common numeric/UUID route IDs (for example, `/users/123` and `/users/456` become `/users/:id`), and send batches from a background worker so collector delays do not block the target's request handler. Failed metric batches are retried with exponential backoff in a bounded in-memory queue; if it fills, the agent logs dropped readings. Buffered readings do not survive an application process restart.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Dashboard |
| `GET` | `/api/dashboard?service=...&endpoint=...` | Source-specific charts, baseline states, and alerts |
| `GET` | `/api/metrics?service=...` | Recent metric readings |
| `GET` | `/api/alerts?service=...&status=active` | Active alerts across all apps by default; filter by app, endpoint, or `status=resolved/all` |
| `GET` | `/api/lab/targets` | Check the two fixed localhost sample-app targets and their baseline state |
| `POST` | `/api/lab/prepare` | Collect healthy baseline readings for a verified bundled sample target |
| `POST` | `/api/lab/run` | Run one bounded scenario (`latency`, `memory`, `cpu`, or `errors`) on a verified sample target |
| `POST` | `/api/heartbeat` | Update an application's liveness/last-seen time |
| `POST` | `/api/metrics` | Record one reading or a batch |
| `POST` | `/api/demo/reset` | Replace demo data only; requires `{"confirm":true}` |
| `GET` | `/incidents` | Browse active and resolved incident history |
| `GET` | `/incident?id=...` | View the selected incident's evidence and timeline |

Example batch:

```bash
curl -X POST http://127.0.0.1:8000/api/metrics \
  -H "Content-Type: application/json" \
  -d '{"metrics":[
    {"service":"manual-test","metric":"latency_ms","value":148.2,"endpoint":"/api/orders","status_code":200,"response_bytes":842},
    {"service":"manual-test","metric":"memory_mb","value":72.4,"endpoint":"process","memory_kind":"test"}
  ]}'
```

Supported metrics are `memory_mb`, `memory_peak_mb`, `latency_ms`, and `error_rate_pct`. A record may include an ISO-8601 `timestamp`; if omitted, the collector uses receive time. Stored readings also have a separate `received_at` field. The collector accepts at most 100 records per batch and 64 KiB per HTTP request. A batch is stored atomically: if one reading is invalid, none of its readings are written.

## Storage and local safety

- SQLite uses parameterized SQL, a series index, and write-ahead logging for a local single-machine prototype.
- Connected apps send a heartbeat (default every 10 seconds). The dashboard marks an app offline if no heartbeat or telemetry has arrived for 30 seconds and displays its last-seen time.
- Resetting demo data never deletes connected-app metrics, baselines, or alerts; the browser asks for confirmation and the API also requires an explicit confirmation field.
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

**Implemented and tested here:** Python WSGI middleware and Node.js core HTTP instrumentation; matching order-management sample storefronts; current and peak memory metrics; latency and rolling error-rate alerts; route normalization; agent heartbeats and offline status; observation timestamps; in-memory retry with exponential backoff; app-filterable alert retrieval; isolated/confirmed demo reset; local SQLite storage; a bounded, local-only fault simulation lab; incident severity, evidence, status and timeline views; and cross-runtime integration tests.

**Not production-ready:** The sample stores and orders are in-memory demo data, not a durable business service. There is no authentication, TLS, distributed deployment, disk-backed retry spool, role-based access, or full-process RSS on every platform. Framework-specific behavior outside the two tested adapters still needs validation.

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
│   ├── storefront.html/.css/.js      # Shared sample order-management UI
│   └── benchmark_overhead.py        # Local instrumented/uninstrumented comparison
├── static/                          # Dashboard, fault lab, and incident pages
└── tests/                           # Storage, baseline, and cross-app tests
```

**Version 0.4.0** — Adds a local order-management storefront, bounded fault simulation lab, incident history/details, severity, and incident timeline/evidence.
