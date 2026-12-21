import { createServer } from "node:http";
import { GhostTraceAgent } from "../node/ghosttrace-agent.mjs";

const port = Number(process.env.TARGET_PORT ?? 8102);
const agent = process.env.GHOSTTRACE_ENABLED === "0" ? null : new GhostTraceAgent();

const app = async (request, response) => {
  const url = new URL(request.url, "http://localhost");
  if (url.pathname === "/error") {
    response.writeHead(500, { "Content-Type": "text/plain" });
    response.end("sample error response");
    return;
  }
  if (url.pathname === "/slow") {
    const delay = Math.min(Math.max(Number(url.searchParams.get("ms") ?? 50), 0), 2000);
    await new Promise((resolve) => setTimeout(resolve, delay));
    response.writeHead(200, { "Content-Type": "text/plain" });
    response.end("slow route complete");
    return;
  }
  if (url.pathname === "/") {
    response.writeHead(200, { "Content-Type": "text/plain" });
    response.end("GhostTrace Node.js HTTP sample app");
    return;
  }
  response.writeHead(404, { "Content-Type": "text/plain" });
  response.end("not found");
};

const server = createServer(agent ? agent.instrument(app) : app);

server.listen(port, "127.0.0.1", () => {
  console.log(`Node.js target listening at http://127.0.0.1:${port}`);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, async () => {
    server.close();
    if (agent) await agent.close();
    process.exit(0);
  });
}
