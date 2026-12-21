import { readFile } from "node:fs/promises";
import { performance } from "node:perf_hooks";
import { createServer } from "node:http";
import { GhostTraceAgent } from "../node/ghosttrace-agent.mjs";

const port = Number(process.env.TARGET_PORT ?? 8102);
const appId = "ghosttrace-node-http-sample";
const maxLabMemoryBytes = 20 * 1024 * 1024;
const labMemoryChunkBytes = 2 * 1024 * 1024;
const products = [
  { id: "desk-lamp", name: "Arc Desk Lamp", category: "Workspace", price: 48, stock: 18, color: "#e6b778" },
  { id: "travel-mug", name: "Field Travel Mug", category: "Everyday", price: 26, stock: 42, color: "#83c6b0" },
  { id: "notebook", name: "Studio Notebook Set", category: "Stationery", price: 18, stock: 31, color: "#a7a4e8" },
  { id: "headphones", name: "Cloudline Headphones", category: "Electronics", price: 129, stock: 9, color: "#86b6e4" },
];
const orders = [];
const labMemory = [];
let labMemoryBytes = 0;
let cpuSink = 0;
const agent = process.env.GHOSTTRACE_ENABLED === "0" ? null : new GhostTraceAgent();

const sendJson = (response, status, value) => {
  const body = JSON.stringify(value);
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
    "Cache-Control": "no-store",
  });
  response.end(body);
};

const sendText = (response, status, body) => {
  response.writeHead(status, {
    "Content-Type": "text/plain; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
  });
  response.end(body);
};

const app = async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  if (url.pathname === "/__ghosttrace/lab/identity" && request.method === "GET") {
    return sendJson(response, 200, {
      app_id: appId,
      service: process.env.GHOSTTRACE_SERVICE ?? "node-http-app",
      instrumented: agent !== null,
    });
  }
  if (url.pathname === "/__ghosttrace/lab/clear-memory" && request.method === "GET") {
    labMemory.length = 0;
    labMemoryBytes = 0;
    return sendJson(response, 200, { cleared: true });
  }
  if (url.pathname === "/__ghosttrace/lab/sample-memory" && request.method === "GET") {
    agent?.recordMemory();
    return sendJson(response, 200, { sampled: agent !== null });
  }
  if (url.pathname === "/__ghosttrace/lab/fault" && request.method === "GET") {
    const scenario = url.searchParams.get("scenario") ?? "warmup";
    if (!["warmup", "latency", "memory", "cpu", "errors"].includes(scenario)) {
      return sendJson(response, 400, { error: "invalid scenario" });
    }
    const requestedDelay = Number(url.searchParams.get("delay_ms") ?? 700);
    if (!Number.isFinite(requestedDelay)) {
      return sendJson(response, 400, { error: "invalid delay" });
    }
    const delayMs = Math.min(Math.max(Math.trunc(requestedDelay), 0), 2000);
    if (scenario === "latency") {
      await new Promise((resolve) => setTimeout(resolve, delayMs));
    } else if (scenario === "memory" && labMemoryBytes < maxLabMemoryBytes) {
      const chunkSize = Math.min(labMemoryChunkBytes, maxLabMemoryBytes - labMemoryBytes);
      labMemory.push(Buffer.alloc(chunkSize, 1));
      labMemoryBytes += chunkSize;
    } else if (scenario === "cpu") {
      const deadline = performance.now() + Math.min(delayMs, 250);
      while (performance.now() < deadline) cpuSink = (cpuSink * 33 + 17) % 1000003;
    }
    return sendJson(response, scenario === "errors" ? 500 : 200, {
      scenario,
      simulated_memory_mb: Math.round((labMemoryBytes / (1024 * 1024)) * 10) / 10,
      cpu_work_value: scenario === "cpu" ? cpuSink : null,
    });
  }

  if (url.pathname === "/" && request.method === "GET") {
    const body = await readFile(new URL("storefront.html", import.meta.url));
    response.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Content-Length": body.length });
    return response.end(body);
  }
  if (url.pathname === "/storefront.css" && request.method === "GET") {
    const body = await readFile(new URL("storefront.css", import.meta.url));
    response.writeHead(200, { "Content-Type": "text/css; charset=utf-8", "Content-Length": body.length });
    return response.end(body);
  }
  if (url.pathname === "/storefront.js" && request.method === "GET") {
    const body = await readFile(new URL("storefront.js", import.meta.url));
    response.writeHead(200, { "Content-Type": "text/javascript; charset=utf-8", "Content-Length": body.length });
    return response.end(body);
  }
  if (url.pathname === "/api/products" && request.method === "GET") {
    return sendJson(response, 200, { products });
  }
  if (url.pathname === "/api/orders" && request.method === "GET") {
    return sendJson(response, 200, { orders: [...orders].reverse().slice(0, 20) });
  }
  if (url.pathname === "/api/orders" && request.method === "POST") {
    try {
      let rawBody = "";
      for await (const chunk of request) {
        rawBody += chunk;
        if (Buffer.byteLength(rawBody) > 16 * 1024) throw new Error("order body is too large");
      }
      const payload = JSON.parse(rawBody);
      const items = payload?.items;
      if (!Array.isArray(items) || items.length === 0 || items.length > products.length) {
        throw new Error("choose at least one valid product");
      }
      const orderItems = items.map((item) => {
        const product = products.find((candidate) => candidate.id === item?.product_id);
        const quantity = item?.quantity;
        if (
          !product ||
          !Number.isInteger(quantity) ||
          quantity < 1 ||
          quantity > 10 ||
          quantity > product.stock
        ) {
          throw new Error("invalid product, quantity, or available stock");
        }
        return {
          product_id: product.id,
          name: product.name,
          quantity,
          unit_price: product.price,
        };
      });
      const order = {
        id: `GT-${String(orders.length + 1).padStart(4, "0")}`,
        items: orderItems,
        total: orderItems.reduce((sum, item) => sum + item.quantity * item.unit_price, 0),
        status: "Processing",
        created_at: new Date().toISOString(),
      };
      for (const item of orderItems) {
        products.find((product) => product.id === item.product_id).stock -= item.quantity;
      }
      orders.push(order);
      return sendJson(response, 201, { order });
    } catch (error) {
      return sendJson(response, 400, { error: error.message || "invalid order" });
    }
  }
  if (url.pathname === "/error") {
    return sendText(response, 500, "sample error response");
  }
  if (url.pathname === "/slow") {
    const requested = Number(url.searchParams.get("ms") ?? 50);
    const delay = Number.isFinite(requested) ? Math.min(Math.max(requested, 0), 2000) : 50;
    await new Promise((resolve) => setTimeout(resolve, delay));
    return sendText(response, 200, "slow route complete");
  }
  return sendText(response, 404, "not found");
};

const server = createServer(agent ? agent.instrument(app) : app);
server.listen(port, "127.0.0.1", () => {
  console.log(`Node.js order app listening at http://127.0.0.1:${port}`);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, async () => {
    server.close();
    if (agent) await agent.close();
    process.exit(0);
  });
}
