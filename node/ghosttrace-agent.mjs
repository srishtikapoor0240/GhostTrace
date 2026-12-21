import { performance } from "node:perf_hooks";

export class GhostTraceAgent {
  constructor({
    gatewayUrl = process.env.GHOSTTRACE_URL ?? "http://127.0.0.1:8000",
    service = process.env.GHOSTTRACE_SERVICE ?? "node-http-app",
    memoryIntervalMs = Number(process.env.GHOSTTRACE_MEMORY_INTERVAL_MS ?? 10000),
    flushIntervalMs = Number(process.env.GHOSTTRACE_FLUSH_INTERVAL_MS ?? 2000),
    batchSize = Number(process.env.GHOSTTRACE_BATCH_SIZE ?? 25),
    timeoutMs = 1000,
  } = {}) {
    this.metricsUrl = `${gatewayUrl.replace(/\/$/, "")}/api/metrics`;
    this.service = service;
    this.memoryIntervalMs = Math.max(memoryIntervalMs, 100);
    this.flushIntervalMs = Math.max(flushIntervalMs, 50);
    this.batchSize = Math.max(batchSize, 1);
    this.timeoutMs = Math.max(timeoutMs, 100);
    this.pending = [];
    this.dropped = 0;
    this.sending = false;
    this.memoryTimer = setInterval(() => this.recordMemory(), this.memoryIntervalMs);
    this.flushTimer = setInterval(() => void this.flush(), this.flushIntervalMs);
    this.memoryTimer.unref();
    this.flushTimer.unref();
  }

  recordRequest(endpoint, durationMs, statusCode, responseBytes) {
    this.enqueue({
      metric: "latency_ms",
      value: Math.max(durationMs, 0),
      endpoint,
      status_code: statusCode,
      response_bytes: responseBytes,
    });
  }

  recordMemory() {
    this.enqueue({
      metric: "memory_mb",
      value: process.memoryUsage().heapUsed / (1024 * 1024),
      endpoint: "process",
      memory_kind: "node_heap_used",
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
    this.pending.push({ ...metric, service: this.service });
    if (this.pending.length >= this.batchSize) void this.flush();
  }

  async flush() {
    if (this.sending || this.pending.length === 0) return;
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
        this.pending.unshift(...batch);
        console.warn(`GhostTrace rejected telemetry batch: HTTP ${response.status}`);
      }
    } catch (error) {
      this.pending.unshift(...batch);
      console.warn(`Could not send telemetry batch to GhostTrace: ${error.message}`);
    } finally {
      this.sending = false;
    }
  }

  instrument(handler) {
    return (request, response) => {
      const started = performance.now();
      const endpoint = new URL(request.url, "http://localhost").pathname;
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
    await this.flush();
  }
}
