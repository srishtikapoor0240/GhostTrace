# GhostTrace

**Current version: 0.1.0 — MVP starter**

A small, dependency-free prototype for the GhostTrace requirements. It demonstrates memory and API-latency collection, a robust median/MAD baseline, sustained-deviation alerts, supporting evidence, and a browser dashboard.

## Run locally

Requires Python 3.9 or newer; no packages need to be installed.

```bash
python3 ghosttrace.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The dashboard loads representative demo telemetry and flags sustained memory and latency increases. Use **Reset demo** to restore the initial sample data. Readings are held in memory and disappear when the server stops.

## API

`POST /api/metrics` records one reading:

```json
{
  "metric": "latency_ms",
  "value": 148.2,
  "endpoint": "/api/orders",
  "status_code": 200,
  "response_bytes": 842
}
```

`metric` must be `memory_mb` or `latency_ms`; `value` must be finite and non-negative. `endpoint` is optional (defaults to `process` for memory and `/unknown` for latency). Status and response-size fields are optional.

- `GET /api/dashboard` returns chart series, current baselines, summary values, and alerts.
- `GET /api/metrics` returns recent metric readings.
- `GET /api/alerts` returns alert records and their supporting readings.
- `POST /api/demo/reset` restores the demo dataset.

The starter learns a median/MAD profile from up to 20 preceding samples. It raises one alert when three consecutive readings exceed the learned baseline by at least 30% (or three median absolute deviations, whichever is larger). These are initial demonstration defaults, not production-calibrated thresholds.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Scope and next steps

This is a Sprint 1–4 foundation, not a production monitoring agent. The API can accept readings, but it does not yet instrument a target application, persist history, authenticate users, or provide production-grade alert lifecycle management. The next increment should add framework middleware for a chosen target app, durable storage, configuration, and endpoint-level investigation views. It does not claim to identify a defect's exact root cause.

## Versions

- **0.1.0** — Initial runnable MVP: demo telemetry, API ingestion, baseline calculation, sustained anomaly alerts, dashboard, and tests.

Future releases should update this section and the version when a meaningful feature is completed, run the tests, then commit and push the change. GitHub does not automatically receive local changes; each update needs an explicit push.
