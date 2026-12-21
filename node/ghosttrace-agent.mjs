import { performance } from "node:perf_hooks";

const normalizeEndpoint = (pathname) =>
  pathname.split("/").map((segment) => {
    const isIdentifier =
      /^\d+$/.test(segment) ||
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(segment) ||
      (segment.length >= 16 && /^[0-9a-f]+$/i.test(segment)) ||
      (segment.length >= 8 && /\d/.test(segment) && /^[a-z0-9_-]+$/i.test(segment));
    return isIdentifier ? ":id" : segment;
  }).join("/");

export class GhostTraceAgent {
  constructor({
    gatewayUrl = process.env.GHOSTTRACE_URL ?? "http://127.0.0.1:8000",
    service = process.env.GHOSTTRACE_SERVICE ?? "node-http-app",
    memoryIntervalMs = Number(process.env.GHOSTTRACE_MEMORY_INTERVAL_MS ?? 10000),
    flushIntervalMs = Number(process.env.GHOSTTRACE_FLUSH_INTERVAL_MS ?? 2000),
    heartbeatIntervalMs = Number(process.env.GHOSTTRACE_HEARTBEAT_INTERVAL_MS ?? 10000),
    batchSize = Number(process.env.GHOSTTRACE_BATCH_SIZE ?? 25),
    timeoutMs = 1000,
  } = {}) {
    this.metricsUrl = `${gatewayUrl.replace(/\/$/, "")}/api/metrics`;
    this.service = service;
    this.memoryIntervalMs = Math.max(memoryIntervalMs, 100);
    this.flushIntervalMs = Math.max(flushIntervalMs, 50);
    this.heartbeatIntervalMs = Math.max(heartbeatIntervalMs, 1000);
    this.batchSize = Math.max(batchSize, 1);
    this.timeoutMs = Math.max(timeoutMs, 100);
    this.pending = [];
    this.dropped = 0;
    this.sending = false;
    this.retryDelayMs = 250;
    this.nextAttemptAt = 0;
    this.errorWindow = [];
    this.peakRssBytes = 0;
    this.memoryTimer = setInterval(() => this.recordMemory(), this.memoryIntervalMs);
    this.flushTimer = setInterval(() => void this.flush(), this.flushIntervalMs);
    this.heartbeatTimer = setInterval(() => void this.sendHeartbeat(), this.heartbeatIntervalMs);
    this.memoryTimer.unref();
    this.flushTimer.unref();
    this.heartbeatTimer.unref();
    this.recordMemory();
    void this.sendHeartbeat();
  }

  recordRequest(endpoint, durationMs, statusCode, responseBytes) {
    endpoint = normalizeEndpoint(endpoint);
    const timestamp = new Date().toISOString();
    this.enqueue({
      metric: "latency_ms",
      value: Math.max(durationMs, 0),
      endpoint,
      status_code: statusCode,
      response_bytes: responseBytes,
      timestamp,
    });
    this.errorWindow.push(statusCode >= 400);
    if (this.errorWindow.length > 50) this.errorWindow.shift();
    this.enqueue({
      metric: "error_rate_pct",
      value: (this.errorWindow.filter(Boolean).length * 100) / this.errorWindow.length,
      endpoint: "application",
      status_code: statusCode,
      timestamp,
    });
  }

  recordMemory() {
    const rssBytes = process.memoryUsage().rss;
    this.peakRssBytes = Math.max(this.peakRssBytes, rssBytes);
    this.enqueue({
      metric: "memory_mb",
      value: rssBytes / (1024 * 1024),
      endpoint: "process",
      memory_kind: "node_process_rss",
    });
    this.enqueue({
      metric: "memory_peak_mb",
      value: this.peakRssBytes / (1024 * 1024),
      endpoint: "process",
      memory_kind: "node_observed_peak_rss",
    });
  }

  enqueue(metric) {
    if (this.pending.length >= 5000) {
      this.dropped += 1;
      if (this.dropped === 1 || this.dropped % 100 === 0) {
        console.warn(`GhostTrace telemetry queue full; ${this.dropped} readings dropped`);
      }
      return;
    }
    this.pending.push({
      ...metric,
      service: this.service,
      timestamp: metric.timestamp ?? new Date().toISOString(),
    });
    if (this.pending.length >= this.batchSize) void this.flush();
  }

  async flush(force = false) {
    if (
      this.sending ||
      this.pending.length === 0 ||
      (!force && Date.now() < this.nextAttemptAt)
    ) return;
    this.sending = true;
    const batch = this.pending.splice(0, this.batchSize);
    try {
      const response = await fetch(this.metricsUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ metrics: batch }),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
      if (!response.ok) {
        console.warn(`GhostTrace rejected telemetry batch: HTTP ${response.status}`);
        this.restoreBatch(batch);
      } else {
        this.retryDelayMs = 250;
        this.nextAttemptAt = 0;
      }
    } catch (error) {
      console.warn(`Could not send telemetry batch to GhostTrace: ${error.message}`);
      this.restoreBatch(batch);
    } finally {
      this.sending = false;
    }
  }

  restoreBatch(batch) {
    const available = Math.max(0, 5000 - this.pending.length);
    const retained = batch.slice(0, available);
    this.pending.unshift(...retained);
    this.dropped += batch.length - retained.length;
    if (batch.length > retained.length) {
      console.warn(`GhostTrace retry buffer full; ${this.dropped} readings dropped`);
    }
    this.nextAttemptAt = Date.now() + this.retryDelayMs;
    this.retryDelayMs = Math.min(this.retryDelayMs * 2, 30000);
  }

  async sendHeartbeat() {
    try {
      const response = await fetch(
        `${this.metricsUrl.replace("/api/metrics", "/api/heartbeat")}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ service: this.service }),
          signal: AbortSignal.timeout(this.timeoutMs),
        },
      );
      if (!response.ok) {
        console.warn(`GhostTrace rejected heartbeat: HTTP ${response.status}`);
      }
    } catch (error) {
      console.warn(`Could not send GhostTrace heartbeat: ${error.message}`);
    }
  }

  instrument(handler) {
    return (request, response) => {
      const started = performance.now();
      const endpoint = normalizeEndpoint(new URL(request.url, "http://localhost").pathname);
      let responseBytes = 0;
      const write = response.write.bind(response);
      const end = response.end.bind(response);
      response.write = (chunk, encoding, callback) => {
        if (chunk != null) responseBytes += Buffer.isBuffer(chunk) ? chunk.length : Buffer.byteLength(chunk, typeof encoding === "string" ? encoding : undefined);
        return write(chunk, encoding, callback);
      };
      response.end = (chunk, encoding, callback) => {
        if (chunk != null) responseBytes += Buffer.isBuffer(chunk) ? chunk.length : Buffer.byteLength(chunk, typeof encoding === "string" ? encoding : undefined);
        return end(chunk, encoding, callback);
      };
      response.once("finish", () => {
        this.recordRequest(
          endpoint,
          performance.now() - started,
          response.statusCode,
          responseBytes,
        );
      });
      return handler(request, response);
    };
  }

  async close() {
    clearInterval(this.memoryTimer);
    clearInterval(this.flushTimer);
    clearInterval(this.heartbeatTimer);
    await this.flush(true);
  }
}
