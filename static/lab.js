const $ = (selector) => document.querySelector(selector);
const expected = {
  latency: "Request latency should exceed the learned baseline and create an alert after sustained abnormal readings.",
  memory: "Process memory should rise as the sample app retains small bounded allocations. Peak and current RSS are reported separately.",
  cpu: "The app performs a short, capped CPU workload. Request latency may rise while that single-threaded work is running.",
  errors: "The app returns controlled HTTP 500 responses. Its rolling application error rate should rise above the healthy baseline.",
};
let targets = [];
let selectedScenario = "latency";
let busy = false;
let toastTimer;

function showToast(message) {
  const toast = $("#lab-toast");
  toast.textContent = message;
  toast.classList.add("visible");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("visible"), 3000);
}

function selectedTarget() {
  return targets.find((target) => target.id === $("#lab-target").value);
}

function targetHasBaseline(target) {
  return Boolean(target?.available && target.baseline_ready);
}

function updateControls() {
  const target = selectedTarget();
  const available = Boolean(target?.available);
  const ready = targetHasBaseline(target);
  $("#prepare-button").disabled = busy || !available || ready;
  $("#run-button").disabled = busy || !targetHasBaseline(target);
  const delayEnabled = selectedScenario === "latency" || selectedScenario === "cpu";
  $("#delay-input").disabled = !delayEnabled || busy;
  $("#delay-field").classList.toggle("disabled", !delayEnabled);
  $("#request-input").disabled = busy;
  $("#target-status").classList.toggle("unavailable", !available);
  $("#target-status").textContent = available
    ? `Verified and reporting · ${target.service} · localhost:${target.port}`
    : target?.reason
      ? `Unavailable · ${target.reason}`
      : "This bundled sample app is not running.";
  $("#prepare-button").querySelector("span").textContent = ready
    ? "Baseline learned — fixed"
    : "Prepare baseline";
  $("#baseline-status").textContent = ready
    ? "Healthy latency, process memory, peak memory, and error-rate baselines are ready. The learned baseline stays fixed."
    : "No complete baseline prepared for this target.";
  $("#baseline-status").classList.toggle("ready", targetHasBaseline(target));
  $("#expected-copy").textContent = expected[selectedScenario];
}

async function loadTargets() {
  $("#refresh-targets").disabled = true;
  try {
    const response = await fetch("/api/lab/targets", { cache: "no-store" });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error ?? `Target check failed (${response.status})`);
    const previousId = $("#lab-target").value;
    targets = data.targets;
    const select = $("#lab-target");
    select.replaceChildren();
    for (const target of targets) {
      const option = document.createElement("option");
      option.value = target.id;
      option.textContent = `${target.label} — ${target.available ? target.service : "offline"}`;
      select.append(option);
    }
    if (targets.some((target) => target.id === previousId)) select.value = previousId;
    updateControls();
  } catch (error) {
    $("#target-status").textContent = error.message;
    $("#target-status").classList.add("unavailable");
  } finally {
    $("#refresh-targets").disabled = busy;
  }
}

async function postJson(path, payload) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal: AbortSignal.timeout(35000),
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error ?? `Request failed (${response.status})`);
    error.data = data;
    throw error;
  }
  return data;
}

function setBusy(value) {
  busy = value;
  $("#refresh-targets").disabled = value;
  updateControls();
}

function renderRunResult(result) {
  $("#run-title").textContent = `${result.scenario[0].toUpperCase()}${result.scenario.slice(1)} simulation complete`;
  $("#run-description").textContent = `${result.requests} bounded requests sent to ${result.target.service}. Average response time: ${result.summary.average_duration_ms} ms.`;
  const container = $("#run-results");
  container.replaceChildren();
  const summary = document.createElement("div");
  summary.className = "run-summary";
  for (const [label, value] of [
    ["Requests", result.requests],
    ["HTTP status", result.summary.status_codes.join(", ")],
    ["Duration", `${result.summary.average_duration_ms} ms avg`],
  ]) {
    const item = document.createElement("div");
    const key = document.createElement("small");
    key.textContent = label;
    const content = document.createElement("strong");
    content.textContent = value;
    item.append(key, content);
    summary.append(item);
  }
  const resultRows = document.createElement("div");
  resultRows.className = "run-result-list";
  for (const [index, item] of result.results.entries()) {
    const row = document.createElement("div");
    row.className = "run-result-row";
    const number = document.createElement("span");
    number.textContent = `#${index + 1}`;
    const status = document.createElement("span");
    status.textContent = `HTTP ${item.status_code}`;
    status.classList.toggle("error", item.status_code >= 400);
    const duration = document.createElement("span");
    duration.textContent = `${item.duration_ms} ms`;
    row.append(number, status, duration);
    resultRows.append(row);
  }
  container.append(summary, resultRows);
}

document.querySelectorAll(".scenario-card").forEach((button) => {
  button.addEventListener("click", () => {
    selectedScenario = button.dataset.scenario;
    document.querySelectorAll(".scenario-card").forEach((item) => {
      item.classList.toggle("selected", item === button);
    });
    updateControls();
  });
});

$("#lab-target").addEventListener("change", updateControls);
$("#refresh-targets").addEventListener("click", loadTargets);

$("#prepare-button").addEventListener("click", async () => {
  const target = selectedTarget();
  if (!target?.available || busy) return;
  setBusy(true);
  $("#prepare-button").innerHTML = "<span>Preparing healthy baseline…</span><span>↻</span>";
  try {
    const result = await postJson("/api/lab/prepare", { target: target.id });
    showToast(`Healthy baseline ready for ${result.target.service}.`);
    await loadTargets();
  } catch (error) {
    $("#baseline-status").textContent = error.message;
    $("#baseline-status").classList.remove("ready");
    showToast(error.message);
    await loadTargets();
  } finally {
    $("#prepare-button").innerHTML = "<span>Prepare baseline</span><span>→</span>";
    setBusy(false);
  }
});

$("#run-button").addEventListener("click", async () => {
  const target = selectedTarget();
  const requests = Number($("#request-input").value);
  const delayMs = Number($("#delay-input").value);
  if (!targetHasBaseline(target) || busy) return;
  if (!Number.isInteger(requests) || requests < 1 || requests > 10) {
    showToast("Choose between 1 and 10 requests.");
    return;
  }
  if (!Number.isInteger(delayMs) || delayMs < 50 || delayMs > 2000) {
    showToast("Choose a delay between 50 and 2000 ms.");
    return;
  }
  setBusy(true);
  $("#run-button").innerHTML = "<span>Sending bounded test requests…</span><span>↻</span>";
  $("#run-title").textContent = "Simulation running";
  $("#run-description").textContent = "The collector is sending requests to the verified local sample app.";
  try {
    const result = await postJson("/api/lab/run", {
      target: target.id,
      scenario: selectedScenario,
      requests,
      delay_ms: delayMs,
    });
    renderRunResult(result);
    showToast("Simulation complete. Review new readings on the dashboard.");
  } catch (error) {
    $("#run-title").textContent = "Simulation could not complete";
    $("#run-description").textContent = error.message;
    if (error.data?.completed != null) {
      $("#run-description").textContent += ` Completed ${error.data.completed} requests before the error.`;
    }
    showToast(error.message);
  } finally {
    $("#run-button").innerHTML = "<span>Run simulation</span><span>→</span>";
    setBusy(false);
    await loadTargets();
  }
});

document.querySelectorAll(".lab-inputs input").forEach((input) => {
  input.addEventListener("input", updateControls);
});

loadTargets();
