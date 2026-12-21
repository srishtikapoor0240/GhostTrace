# GhostTrace

**A starter application for spotting gradual performance regressions**

GhostTrace is a small, dependency-free prototype inspired by the GhostTrace Software Engineering Lab project. It demonstrates how memory and API-latency telemetry could be compared with a learned baseline to highlight sustained performance changes.

> **Prototype notice:** The current version uses generated demo readings. It does not monitor your Mac or instrument a real application automatically. It is an educational baseline, not a production APM or security product.

## What it demonstrates

- A local web dashboard with memory and API-latency charts.
- An HTTP API that accepts memory and latency readings.
- A median/MAD baseline calculated from recent historical samples.
- Alerts for sustained readings above the baseline, with the readings attached as evidence.
- Input validation and tests for baseline and alert behaviour.

The demo data intentionally includes sustained memory growth and latency spikes so the dashboard has examples to display immediately.

## Requirements

- Python 3.9 or newer
- macOS, Linux, or Windows
- No third-party Python packages

## Run locally

From Terminal, change to the project directory and start the server:

```bash
cd /path/to/GhostTrace
python3 ghosttrace.py
```

For example, if the project is in your Documents folder:

```bash
cd "$HOME/Documents/GhostTrace"
python3 ghosttrace.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in a browser. The page refreshes its dashboard data every five seconds. The server prints a request log for each browser request; a `200` response means the request succeeded. Stop the server with **Control-C** in Terminal.

If port `8000` is already in use, stop the other process using it before starting GhostTrace.

## How the prototype works

1. **Demo telemetry is created at startup.** The server creates sample readings for process memory (`memory_mb`) and the example endpoint `/api/orders` (`latency_ms`). These are synthetic data, not measurements from a target app.
2. **Readings are stored in memory.** Data is lost when the server stops. The dashboard requests a summary from `/api/dashboard`.
3. **A baseline is calculated.** For a metric/endpoint series, GhostTrace uses up to 20 preceding readings. It calculates the median and median absolute deviation (MAD). The upper bound is the median plus the greater of `3 × MAD` or `30%` of the median.
4. **Sustained deviations create alerts.** The latest three readings must all be above that upper bound. An alert includes the metric, endpoint, time window, baseline, deviation, and the three supporting readings. A single isolated spike does not create an alert.

These detection settings are fixed demonstration defaults. They have not been calibrated against real application traffic and do not establish the root cause of a performance issue.

## Send a reading

With the server running, use another Terminal window:

```bash
curl -X POST http://127.0.0.1:8000/api/metrics \
  -H "Content-Type: application/json" \
  -d '{
    "metric": "latency_ms",
    "value": 148.2,
    "endpoint": "/api/orders",
    "status_code": 200,
    "response_bytes": 842
  }'
```

For a memory sample, use `"metric": "memory_mb"` and an endpoint such as `"process"`. Accepted metrics are `memory_mb` and `latency_ms`; `value` must be a finite, non-negative number. The optional endpoint defaults to `process` for memory and `/unknown` for latency. Optional `status_code` and `response_bytes` values are validated.

This request manually submits a sample; it does not connect or instrument a real application.

## HTTP API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Dashboard |
| `GET` | `/api/dashboard` | Chart series, baselines, alerts, and summary |
| `GET` | `/api/metrics` | Recent metric readings |
| `GET` | `/api/alerts` | Alerts and supporting evidence |
| `POST` | `/api/metrics` | Validate and record one metric reading |
| `POST` | `/api/demo/reset` | Restore the generated demo data |

Invalid metric requests return HTTP `400` with an error message. The server binds to `127.0.0.1` by default, so it is intended for local development.

## Run tests

```bash
python3 -m unittest discover -s tests -v
```

## Project layout

```text
GhostTrace/
├── ghosttrace.py          # HTTP server, in-memory store, baseline, and alert logic
├── static/
│   ├── index.html         # Dashboard markup
│   ├── app.js             # Dashboard rendering and API polling
│   └── styles.css         # Dashboard styling
└── tests/
    └── test_ghosttrace.py # Baseline, anomaly, and input validation tests
```

## Current scope and next increments

Implemented in this starter:

- Generated demo memory and API-latency readings.
- Manual metric ingestion API.
- Baseline calculation and sustained-deviation alerts.
- Dashboard visualizations and alert evidence.

Not implemented yet:

- Automatic instrumentation of a Node.js, Python, Java, or other target application.
- Durable storage, user authentication/authorization, configurable thresholds, or alert resolution.
- Production-grade telemetry delivery, retention, privacy controls, or overhead measurement.

Reasonable next increments are to add middleware for one selected framework, persist telemetry (for example, in SQLite for a local prototype), make monitoring and alert settings configurable, and test the detector against representative workloads. Avoid sending credentials, request bodies, or other sensitive values as telemetry.

## Version

**0.1.0 — Baseline MVP.** Demonstrates synthetic telemetry, manual ingestion, baseline calculation, sustained anomaly alerts, dashboard views, and focused tests.

Update the version and this README when behavior or setup changes. Run the tests before committing a change. Publishing updates to GitHub requires an explicit `git push`.
