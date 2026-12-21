const $ = (selector) => document.querySelector(selector);
const labels = {
  memory_mb: ["Process memory increase", "MB"],
  memory_peak_mb: ["Peak memory increase", "MB"],
  latency_ms: ["API performance degradation", "ms"],
  error_rate_pct: ["HTTP error-rate increase", "%"],
};

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[char]);
}

function formatTime(value) {
  return new Date(value).toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function renderIncidents(incidents) {
  $("#incident-count").textContent = incidents.length;
  const container = $("#incident-list");
  if (!incidents.length) {
    container.innerHTML = '<div class="empty-state"><strong>No incidents found</strong>Alerts will be listed here once GhostTrace confirms sustained abnormal readings.</div>';
    return;
  }
  container.innerHTML = incidents.map((incident) => {
    const [label, unit] = labels[incident.metric] ?? ["Metric anomaly", ""];
    const endpoint = incident.endpoint === "application" ? "all routes" : incident.endpoint;
    const status = incident.status === "active" ? "Active" : "Resolved";
    const href = `/incident?id=${encodeURIComponent(incident.id)}`;
    return `<a class="incident-row" href="${href}"><span class="incident-severity ${escapeHtml(incident.severity)}">${escapeHtml(incident.severity)}</span><span class="incident-main"><strong>${escapeHtml(label)}</strong><small>${escapeHtml(incident.service)} · ${escapeHtml(endpoint)}</small></span><span class="incident-value"><strong>${Number(incident.observed).toFixed(1)} ${unit}</strong><small>normal ${Number(incident.baseline).toFixed(1)} ${unit}</small></span><span class="incident-date">${formatTime(incident.started_at)}</span><span class="incident-state ${incident.status}">${status}</span><span class="incident-chevron">→</span></a>`;
  }).join("");
}

async function loadIncidents() {
  const status = $("#status-filter").value;
  const service = $("#service-filter").value;
  const params = new URLSearchParams({ status, count: "500" });
  if (service) params.set("service", service);
  const response = await fetch(`/api/alerts?${params}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Incident request failed (${response.status})`);
  const data = await response.json();
  renderIncidents(data.alerts);
}

async function loadServices() {
  const response = await fetch("/api/dashboard", { cache: "no-store" });
  if (!response.ok) throw new Error(`Application list failed (${response.status})`);
  const data = await response.json();
  const select = $("#service-filter");
  const previous = select.value;
  for (const service of data.sources) {
    const option = document.createElement("option");
    option.value = service;
    option.textContent = service;
    select.append(option);
  }
  select.value = data.sources.includes(previous) ? previous : "";
}

$("#service-filter").addEventListener("change", () => void loadIncidents());
$("#status-filter").addEventListener("change", () => void loadIncidents());

Promise.all([loadServices(), loadIncidents()]).catch((error) => {
  $("#incident-list").innerHTML = `<div class="empty-state"><strong>Could not load incident history</strong>${escapeHtml(error.message)}</div>`;
});
