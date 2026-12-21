const $ = (selector) => document.querySelector(selector);
const colors = {
  memory: "#70d6a5",
  peakMemory: "#58a985",
  latency: "#82b8ed",
  errors: "#ee8585",
};
let toastTimer;
let selectedService = null;
let selectedEndpoint = null;

function showToast(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 2600);
}

function formatTime(timestamp) {
  return new Date(timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function renderSparkline(element, values, color) {
  if (!values.length) {
    element.innerHTML = "";
    return;
  }
  const width = 180, height = 50, min = Math.min(...values), max = Math.max(...values);
  const range = max - min || 1;
  const points = values.map((value, index) => {
    const x = (index / Math.max(values.length - 1, 1)) * width;
    const y = height - 4 - ((value - min) / range) * (height - 12);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  element.innerHTML = `<svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none"><defs><linearGradient id="spark-fill-${element.id}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".24"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs><polygon points="0,${height} ${points} ${width},${height}" fill="url(#spark-fill-${element.id})"/><polyline points="${points}" fill="none" stroke="${color}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}

function renderChart(target, records, baseline, color, unit) {
  const width = 560, height = 151, left = 38, right = 10, top = 9, bottom = 25;
  if (!records.length) {
    target.innerHTML = '<div class="empty-state">Waiting for telemetry samples</div>';
    return;
  }
  const values = records.map((item) => item.value);
  const min = Math.min(...values, baseline?.median ?? Infinity) * 0.92;
  const max = Math.max(...values, baseline?.upper ?? -Infinity) * 1.08;
  const range = max - min || 1;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const x = (index) => left + (index / Math.max(records.length - 1, 1)) * plotWidth;
  const y = (value) => top + (1 - (value - min) / range) * plotHeight;
  const points = values.map((value, index) => `${x(index).toFixed(1)},${y(value).toFixed(1)}`).join(" ");
  const area = `${left},${height - bottom} ${points} ${x(values.length - 1).toFixed(1)},${height - bottom}`;
  const grid = [0, 1, 2].map((step) => {
    const position = top + (plotHeight / 2) * step;
    const label = (max - ((max - min) / 2) * step).toFixed(0);
    return `<line x1="${left}" y1="${position}" x2="${width - right}" y2="${position}" class="chart-gridline"/><text x="${left - 7}" y="${position + 3}" text-anchor="end" class="chart-axis-label">${label}</text>`;
  }).join("");
  const indexes = [...new Set([0, Math.floor((records.length - 1) / 2), records.length - 1])];
  const timeLabels = indexes.map((index) => `<text x="${x(index)}" y="${height - 6}" text-anchor="${index === 0 ? "start" : index === records.length - 1 ? "end" : "middle"}" class="chart-axis-label">${formatTime(records[index].timestamp)}</text>`).join("");
  const baselineLine = baseline ? `<line x1="${left}" y1="${y(baseline.median)}" x2="${width - right}" y2="${y(baseline.median)}" class="chart-baseline"/>` : "";
  target.innerHTML = `<svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none">${grid}${baselineLine}<polygon points="${area}" fill="${color}" class="chart-area"/><polyline points="${points}" stroke="${color}" class="chart-line"/>${timeLabels}<text x="3" y="12" class="chart-axis-label">${unit}</text></svg>`;
}

function renderAlerts(alerts) {
  const list = $("#alerts-list");
  if (!alerts.length) {
    list.innerHTML = '<div class="empty-state"><strong>No active alerts</strong>Confirmed degradation will appear here with supporting evidence.</div>';
    return;
  }
  list.innerHTML = alerts.slice(0, 4).map((alert) => {
    const labels = {
      memory_mb: ["Memory growth", "MB"],
      memory_peak_mb: ["Peak memory growth", "MB"],
      latency_ms: ["API latency increase", "ms"],
      error_rate_pct: ["HTTP error rate increase", "%"],
    };
    const [label, unit] = labels[alert.metric] ?? ["Metric anomaly", ""];
    const endpoint = alert.endpoint === "application" ? "all routes" : alert.endpoint;
    const change = alert.deviation_pct == null ? "New" : `+${alert.deviation_pct}%`;
    return `<a class="alert-row alert-row-link" href="/incident?id=${encodeURIComponent(alert.id)}"><span class="incident-severity ${escapeHtml(alert.severity)}">${escapeHtml(alert.severity)}</span><div class="alert-description"><strong>${label} detected · ${escapeHtml(endpoint)}</strong><small>${formatTime(alert.started_at)} · ${alert.evidence.length} consecutive readings</small></div><div class="alert-deviation">${change}<small>${alert.observed} ${unit} observed</small></div></a>`;
  }).join("");
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
}

function updateMetric(valueSelector, changeSelector, chartSelector, value, baseline, unit) {
  $(valueSelector).textContent = value == null ? "—" : Number(value).toFixed(1);
  $(chartSelector).textContent = value == null ? "—" : `${Number(value).toFixed(1)} ${unit}`;
  if (!baseline || baseline.state !== "ready" || value == null || !baseline.median) {
    const status = baseline?.state === "checking_stability" ? "checking stability" : "learning baseline";
    $(changeSelector).textContent = `${status} (${baseline?.sample_count ?? 0}/${baseline?.required_samples ?? 25})`;
    return;
  }
  const change = ((value - baseline.median) / baseline.median) * 100;
  $(changeSelector).textContent = `${change >= 0 ? "+" : ""}${change.toFixed(1)}%`;
}

function updateSelect(select, entries, value, emptyMessage) {
  select.replaceChildren();
  const options = entries.length ? entries : [""];
  for (const entry of options) {
    const option = document.createElement("option");
    option.value = entry;
    option.textContent = entry || emptyMessage;
    select.append(option);
  }
  select.value = value || "";
  select.disabled = entries.length === 0;
}

async function loadDashboard() {
  try {
    const query = new URLSearchParams();
    if (selectedService) query.set("service", selectedService);
    if (selectedEndpoint) query.set("endpoint", selectedEndpoint);
    const response = await fetch(`/api/dashboard?${query}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`Dashboard request failed (${response.status})`);
    const data = await response.json();
    selectedService = data.selected_service;
    selectedEndpoint = data.selected_endpoint;
    updateSelect($("#service-select"), data.sources, selectedService, "No applications reporting");
    updateSelect($("#endpoint-select"), data.endpoints, selectedEndpoint, "No endpoints yet");
    const reportingCount = data.sources.filter(
      (service) => data.service_status[service]?.reporting,
    ).length;
    const offlineCount = data.sources.filter((service) => {
      const status = data.service_status[service];
      return status && !status.reporting && !status.demo;
    }).length;
    $("#source-count").textContent = `${reportingCount} reporting · ${data.sources.length} total`;
    $("#source-name").textContent = selectedService || "No application selected";
    $("#source-summary").textContent = selectedEndpoint
      ? `process memory · ${selectedEndpoint}`
      : "Waiting for telemetry";
    const sourceStatus = data.service_status[selectedService] ?? {};
    const health = $("#source-health");
    health.classList.toggle("offline", !sourceStatus.reporting && !sourceStatus.demo);
    health.classList.toggle("demo", Boolean(sourceStatus.demo));
    $("#source-health-label").textContent = sourceStatus.demo
      ? "Demo data"
      : sourceStatus.reporting
        ? "Reporting"
        : "Offline";
    $("#last-seen").textContent = sourceStatus.last_seen
      ? new Date(sourceStatus.last_seen).toLocaleString()
      : sourceStatus.demo
        ? "Synthetic sample"
        : "No heartbeat received";
    const memory = data.metrics.memory_mb;
    const peakMemory = data.metrics.memory_peak_mb;
    const latency = data.metrics.latency_ms;
    const errorRate = data.metrics.error_rate_pct;
    const latestMemory = memory.at(-1)?.value ?? null;
    const latestLatency = latency.at(-1)?.value ?? null;
    updateMetric("#memory-value", "#memory-change", "#memory-chart-current", latestMemory, data.baselines.memory_mb, "MB");
    updateMetric("#latency-value", "#latency-change", "#latency-chart-current", latestLatency, data.baselines.latency_ms, "ms");
    renderSparkline($("#memory-sparkline"), memory.map((item) => item.value), colors.memory);
    renderSparkline($("#latency-sparkline"), latency.map((item) => item.value), colors.latency);
    renderChart($("#memory-chart"), memory, data.baselines.memory_mb, colors.memory, "MB");
    renderChart($("#memory-peak-chart"), peakMemory, data.baselines.memory_peak_mb, colors.peakMemory, "MB");
    renderChart($("#latency-chart"), latency, data.baselines.latency_ms, colors.latency, "ms");
    renderChart($("#error-rate-chart"), errorRate, data.baselines.error_rate_pct, colors.errors, "%");
    renderAlerts(data.alerts);
    $("#alert-count").textContent = data.summary.alert_count;
    $("#nav-alert-count").textContent = data.summary.alert_count;
    $("#alerts-heading-count").textContent = data.summary.alert_count;
    $("#alert-caption").textContent = data.summary.alert_count
      ? "Sustained deviations need review"
      : offlineCount
        ? `${offlineCount} application${offlineCount === 1 ? "" : "s"} offline`
        : "All monitored signals look good";
    $("#footer-status").textContent = data.summary.alert_count
      ? `${data.summary.alert_count} active alert${data.summary.alert_count === 1 ? "" : "s"} need review`
      : offlineCount
        ? `${offlineCount} application${offlineCount === 1 ? "" : "s"} offline`
        : "All systems operational";
    $("#sample-count").textContent = `${data.summary.samples} readings`;
    const memoryState = data.baselines.memory_mb;
    const peakMemoryState = data.baselines.memory_peak_mb;
    const latencyState = data.baselines.latency_ms;
    const errorState = data.baselines.error_rate_pct;
    $("#baseline-status").textContent = `RSS ${memoryState.state.replaceAll("_", " ")} · peak ${peakMemoryState.state.replaceAll("_", " ")} · API ${latencyState.state.replaceAll("_", " ")} · errors ${errorState.state.replaceAll("_", " ")}`;
    document.querySelectorAll(".endpoint-chart-label").forEach((label) => {
      label.textContent = selectedEndpoint || "no endpoint";
    });
    $("#updated-at").textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  } catch (error) {
    showToast(error.message);
  }
}

$("#reset-button").addEventListener("click", async () => {
  if (!window.confirm("Reset only GhostTrace's synthetic demo data? Real application readings and alerts will be kept.")) {
    return;
  }
  try {
    const response = await fetch("/api/demo/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: true }),
    });
    if (!response.ok) throw new Error(`Reset failed (${response.status})`);
    await loadDashboard();
    showToast("Demo data restored.");
  } catch (error) {
    showToast(error.message);
  }
});

$("#refresh-button").addEventListener("click", loadDashboard);
$("#service-select").addEventListener("change", (event) => {
  selectedService = event.target.value || null;
  selectedEndpoint = null;
  loadDashboard();
});
$("#endpoint-select").addEventListener("change", (event) => {
  selectedEndpoint = event.target.value || null;
  loadDashboard();
});

loadDashboard();
setInterval(loadDashboard, 5000);
