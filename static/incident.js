const $ = (selector) => document.querySelector(selector);
const labels = {
  memory_mb: ["Process memory increase", "MB"],
  memory_peak_mb: ["Peak memory increase", "MB"],
  latency_ms: ["API performance degradation", "ms"],
  error_rate_pct: ["HTTP error-rate increase", "%"],
};
const suggestions = {
  memory_mb: "The process RSS rose above its learned range. Check recent allocation or cache changes, object retention, and whether memory returns to its normal range after load subsides. This signal alone does not identify a leak.",
  memory_peak_mb: "The sampled high-water mark increased. Compare it with current RSS and the request window; the peak metric does not show whether memory is still retained.",
  latency_ms: "Request duration exceeded the endpoint's learned range. Compare the affected route with dependencies, database timings, queue depth, and recent application changes. Further tracing is needed to identify a cause.",
  error_rate_pct: "A larger share of recent application requests returned HTTP 4xx or 5xx responses. Review status codes, affected routes, and application logs around the evidence timestamps.",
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
  if (!value) return "Not yet resolved";
  return new Date(value).toLocaleString([], {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function incidentMarkup(incident) {
  const [label, unit] = labels[incident.metric] ?? ["Metric anomaly", ""];
  const endpoint = incident.endpoint === "application" ? "All application routes" : incident.endpoint;
  const detectedAt = incident.evidence.at(-1)?.timestamp ?? incident.started_at;
  const resolutionText = incident.resolved_at
    ? formatTime(incident.resolved_at)
    : "Still active";
  const change = incident.deviation_pct == null
    ? "Baseline was 0"
    : `${incident.deviation_pct >= 0 ? "+" : ""}${Number(incident.deviation_pct).toFixed(1)}%`;
  const evidenceRows = incident.evidence.map((item, index) => {
    const status = item.status_code == null ? "—" : `HTTP ${item.status_code}`;
    const bytes = item.response_bytes == null ? "—" : `${item.response_bytes} bytes`;
    return `<tr><td>${index + 1}</td><td>${formatTime(item.timestamp)}</td><td>${Number(item.value).toFixed(2)} ${unit}</td><td>${status}</td><td>${bytes}</td></tr>`;
  }).join("");
  return `
    <div class="page-heading incident-heading"><div><div class="eyebrow">INCIDENT REPORT <span class="heading-dot"></span> ${escapeHtml(incident.id.slice(0, 8).toUpperCase())}</div><h1>${escapeHtml(label)}</h1><p class="subtitle">${escapeHtml(incident.service)} · ${escapeHtml(endpoint)}</p></div><div class="incident-heading-status"><span class="incident-severity ${escapeHtml(incident.severity)}">${escapeHtml(incident.severity)} severity</span><span class="incident-state ${incident.status}">${incident.status === "active" ? "Active" : "Resolved"}</span></div></div>
    <div class="incident-detail-grid">
      <div class="incident-main-column">
        <section class="panel incident-metrics-panel"><div class="section-kicker">OBSERVED AGAINST LEARNED BASELINE</div><h2>Performance evidence</h2><div class="incident-metric-grid"><div><small>Normal baseline</small><strong>${Number(incident.baseline).toFixed(2)} <i>${unit}</i></strong><span>learned median</span></div><div><small>Alert threshold</small><strong>${Number(incident.threshold).toFixed(2)} <i>${unit}</i></strong><span>upper expected range</span></div><div class="observed-value"><small>Observed value</small><strong>${Number(incident.observed).toFixed(2)} <i>${unit}</i></strong><span>${escapeHtml(change)}</span></div></div><div class="incident-endpoint"><span>AFFECTED SIGNAL</span><strong>${escapeHtml(incident.metric)} · ${escapeHtml(endpoint)}</strong></div></section>
        <section class="panel incident-evidence-panel"><div class="panel-heading compact-heading"><div><div class="section-kicker">SUPPORTING EVIDENCE</div><h2>Confirming readings <span class="heading-count">${incident.evidence.length}</span></h2></div></div><div class="evidence-table-wrap"><table><thead><tr><th>#</th><th>OBSERVED AT</th><th>VALUE</th><th>STATUS</th><th>RESPONSE</th></tr></thead><tbody>${evidenceRows}</tbody></table></div></section>
      </div>
      <aside class="incident-side-column">
        <section class="panel incident-timeline-panel"><div class="section-kicker">INCIDENT TIMELINE</div><h2>What happened</h2><ol class="incident-timeline"><li><i></i><div><strong>Abnormal readings began</strong><small>${formatTime(incident.started_at)}</small></div></li><li><i></i><div><strong>Alert confirmed</strong><small>${formatTime(detectedAt)} · 3 consecutive readings</small></div></li><li class="${incident.resolved_at ? "resolved" : "current"}"><i></i><div><strong>${incident.resolved_at ? "Recovery confirmed" : "Alert remains active"}</strong><small>${resolutionText}</small></div></li></ol></section>
        <section class="panel suspected-panel"><div class="section-kicker">SUGGESTED INVESTIGATION</div><h2>Where to look next</h2><p>${suggestions[incident.metric] ?? "Compare the affected signal with recent application changes and telemetry around the incident."}</p><div class="caution-note">This is a metric anomaly, not a confirmed root cause. GhostTrace does not currently trace code paths or dependencies.</div></section>
        <section class="panel history-panel"><div class="section-kicker">HISTORY</div><h2>Other incidents</h2><div id="related-incidents" class="related-incidents">Loading recent incidents…</div><a class="incident-link" href="/incidents">View complete history <span>→</span></a></section>
      </aside>
    </div>`;
}

async function loadIncident() {
  const id = new URLSearchParams(location.search).get("id");
  if (!id) throw new Error("No incident ID was provided.");
  const response = await fetch("/api/alerts?status=all&count=500", { cache: "no-store" });
  if (!response.ok) throw new Error(`Incident request failed (${response.status})`);
  const data = await response.json();
  const incident = data.alerts.find((alert) => alert.id === id);
  if (!incident) throw new Error("This incident was not found. It may have expired from local retention.");
  $("#incident-content").innerHTML = incidentMarkup(incident);
  const related = data.alerts.filter((alert) => alert.id !== id).slice(0, 5);
  const relatedContainer = $("#related-incidents");
  if (!related.length) {
    relatedContainer.innerHTML = '<div class="empty-state">No other incidents recorded.</div>';
  } else {
    relatedContainer.innerHTML = related.map((alert) => {
      const [label] = labels[alert.metric] ?? ["Metric anomaly"];
      return `<a class="related-incident" href="/incident?id=${encodeURIComponent(alert.id)}"><span class="incident-severity ${escapeHtml(alert.severity)}">${escapeHtml(alert.severity)}</span><span><strong>${escapeHtml(label)}</strong><small>${escapeHtml(alert.service)} · ${formatTime(alert.started_at)}</small></span><i>→</i></a>`;
    }).join("");
  }
}

loadIncident().catch((error) => {
  $("#incident-content").innerHTML = `<div class="incident-error"><strong>Incident report unavailable</strong><p>${escapeHtml(error.message)}</p><a class="button button-muted" href="/incidents">Return to incident history</a></div>`;
});
