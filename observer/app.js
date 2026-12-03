"use strict";

const runList = document.querySelector("#runList");
const runCount = document.querySelector("#runCount");
const refreshButton = document.querySelector("#refreshRuns");
const emptyState = document.querySelector("#emptyState");
const runDetail = document.querySelector("#runDetail");
const runIdLabel = document.querySelector("#runId");
const runHeading = document.querySelector("#runHeading");
const runFacts = document.querySelector("#runFacts");
const runError = document.querySelector("#runError");
const runtimeStatus = document.querySelector("#runtimeStatus");
const runtimeSummary = document.querySelector("#runtimeSummary");
const runtimePromotion = document.querySelector("#runtimePromotion");
const runtimeCommand = document.querySelector("#runtimeCommand");
const taskPlan = document.querySelector("#taskPlan");
const taskPlanContent = document.querySelector("#taskPlanContent");
const patchDownload = document.querySelector("#patchDownload");
const timeline = document.querySelector("#timeline");
const fileList = document.querySelector("#fileList");
const fileCount = document.querySelector("#fileCount");
const fileTitle = document.querySelector("#fileTitle");
const fileStatus = document.querySelector("#fileStatus");
const fileTabs = document.querySelector("#fileTabs");
const fileContent = document.querySelector("#fileContent");
const statusMessage = document.querySelector("#statusMessage");

let activeRunId = null;
let activeFilePath = null;
let activeFile = null;
let activeView = "diff";
let runSelectionVersion = 0;
let fileSelectionVersion = 0;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function timestamp(value) {
  if (!value) return "Not recorded";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function humanLabel(value) {
  return String(value || "").replaceAll("_", " ");
}

async function requestJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" } });
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error("The observer returned an unreadable response.");
  }
  if (!response.ok) throw new Error(data.error || "The observer request failed.");
  return data;
}

function showStatus(message, isError = false) {
  statusMessage.textContent = message;
  statusMessage.classList.toggle("is-error", isError);
}

function renderRuns(runs) {
  runList.replaceChildren();
  runCount.textContent = String(runs.length);
  if (!runs.length) {
    runList.append(node("li", "list-message", "No finished worker runs were found."));
    return;
  }
  for (const run of runs) {
    const item = node("li", "run-list-item");
    const button = node("button", "run-choice");
    button.type = "button";
    button.setAttribute("aria-current", run.run_id === activeRunId ? "true" : "false");
    const top = node("span", "run-choice-top");
    top.append(node("span", "run-choice-id", run.run_id));
    top.append(node("span", `status-label status-${run.status}`, humanLabel(run.status)));
    if (run.worker_runtime?.candidate_status === "pending_review") {
      top.append(node("span", "runtime-label", "Runtime review"));
    }
    button.append(top);
    button.append(node("span", "run-choice-time", timestamp(run.finished_at)));
    button.addEventListener("click", () => selectRun(run.run_id));
    item.append(button);
    runList.append(item);
  }
}

function renderFacts(run) {
  runFacts.replaceChildren();
  const facts = [
    ["Started", timestamp(run.started_at)],
    ["Finished", timestamp(run.finished_at)],
    ["Exit code", run.exit_code === null ? "Not recorded" : String(run.exit_code)],
  ];
  if (run.validation) facts.push(["Master checks", humanLabel(run.validation.status)]);
  if (run.workspace_sync) {
    const workspaceStatus = humanLabel(run.workspace_sync.status);
    const changedPaths = run.workspace_sync.paths.length;
    facts.push([
      "Workspace output",
      changedPaths ? `${workspaceStatus} (${changedPaths} paths)` : workspaceStatus,
    ]);
  }
  if (run.retry?.attempted) {
    facts.push(["Last-known-good retry", humanLabel(run.retry.outcome || "attempted")]);
  }
  for (const [label, value] of facts) {
    const fact = node("div", "run-fact");
    fact.append(node("span", "fact-label", label));
    fact.append(node("span", "fact-value", value));
    runFacts.append(fact);
  }
}

function renderTaskPlan(events, validation) {
  const event = events.find((item) => item.type === "task_plan" && item.plan);
  taskPlan.hidden = !event;
  taskPlanContent.replaceChildren();
  if (!event) return;

  const plan = event.plan;
  taskPlanContent.append(node("p", "plan-goal", plan.goal));
  const steps = node("ol", "plan-steps");
  for (const step of plan.steps) {
    steps.append(node("li", "plan-step", `${step.id}: ${step.description}`));
  }
  taskPlanContent.append(steps);

  const results = new Map(
    (validation?.checks || []).map((check) => [check.id, check]),
  );
  const checks = node("ul", "plan-checks");
  for (const check of plan.acceptance_checks) {
    const item = node("li", "plan-check");
    const result = results.get(check.id);
    item.append(node("span", "plan-check-description", check.description));
    item.append(
      node(
        "span",
        `plan-check-status check-${result?.status || "pending"}`,
        humanLabel(result?.status || "pending"),
      ),
    );
    if (result?.detail) item.append(node("p", "plan-check-detail", result.detail));
    checks.append(item);
  }
  taskPlanContent.append(checks);
}

function renderWorkerRuntime(run) {
  const runtime = run.worker_runtime;
  runtimeStatus.hidden = !runtime;
  runtimePromotion.hidden = !runtime || runtime.candidate_status !== "pending_review";
  runtimeSummary.textContent = "";
  runtimeCommand.textContent = "";
  if (!runtime) return;

  const active = runtime.active_sha256
    ? `Active SHA-256: ${runtime.active_sha256}. `
    : "Active runtime hash unavailable. ";
  if (runtime.candidate_status === "pending_review") {
    runtimeSummary.textContent = `${active}A changed, syntactically valid runtime candidate passed the worker test tool and is waiting for manual review.`;
    runtimeCommand.textContent = `python main.py promote_worker_runtime ${run.run_id}`;
  } else if (runtime.candidate_status === "promoted") {
    runtimeSummary.textContent = `${active}The candidate from this run was manually approved.`;
  } else if (runtime.candidate_status === "not_promotable") {
    runtimeSummary.textContent = `${active}Runtime change was not eligible: ${runtime.reason || "task or test requirements were not met."}`;
  } else {
    runtimeSummary.textContent = `${active}No runtime changes were proposed in this run.`;
  }
}

function renderTimeline(events) {
  timeline.replaceChildren();
  if (!events.length) {
    timeline.append(node("li", "list-message", "No saved events are available for this run."));
    return;
  }
  for (const event of events) {
    const item = node("li", "timeline-event");
    const meta = node("div", "event-meta");
    meta.append(node("span", "event-type", humanLabel(event.type)));
    meta.append(node("time", "event-time", timestamp(event.timestamp)));
    item.append(meta);
    item.append(node("p", "event-summary", event.summary));
    if (event.tool) item.append(node("span", "event-tool", `Tool: ${event.tool}`));
    if (event.status) item.append(node("span", "event-status", humanLabel(event.status)));
    timeline.append(item);
  }
}

function renderFiles(files) {
  fileList.replaceChildren();
  fileCount.textContent = String(files.length);
  if (!files.length) {
    fileList.append(node("p", "list-message", "No files changed in this run."));
    return;
  }
  for (const file of files) {
    const button = node("button", "file-choice");
    button.type = "button";
    button.setAttribute("aria-current", file.path === activeFilePath ? "true" : "false");
    button.append(node("span", "file-path", file.path));
    button.append(node("span", `file-change change-${file.status}`, humanLabel(file.status)));
    button.addEventListener("click", () => selectFile(file.path));
    fileList.append(button);
  }
}

function renderFileView() {
  if (!activeFile) return;
  for (const button of fileTabs.querySelectorAll("[data-view]")) {
    button.setAttribute("aria-pressed", button.dataset.view === activeView ? "true" : "false");
  }
  fileContent.replaceChildren();
  const text = activeFile[activeView];
  if (activeFile.binary) {
    fileContent.append(node("p", "binary-note", "Binary content is not rendered as text. The diff reports the changed file."));
  } else if (text === null) {
    fileContent.append(node("p", "binary-note", `No ${activeView} file exists for this change.`));
  } else {
    const pre = node("pre", "source-view");
    pre.tabIndex = 0;
    pre.textContent = text || "";
    fileContent.append(pre);
  }
}

async function selectFile(path) {
  if (!activeRunId) return;
  const selectionVersion = ++fileSelectionVersion;
  const selectedRunId = activeRunId;
  activeFilePath = path;
  activeFile = null;
  activeView = "diff";
  renderFiles(window.currentFiles || []);
  fileTitle.textContent = path;
  fileStatus.textContent = "Loading";
  fileTabs.hidden = true;
  fileContent.replaceChildren(node("p", "list-message", "Loading file contents…"));
  try {
    const query = new URLSearchParams({ path });
    const file = await requestJson(`/api/runs/${encodeURIComponent(selectedRunId)}/file?${query}`);
    if (selectionVersion !== fileSelectionVersion || selectedRunId !== activeRunId) return;
    activeFile = file;
    fileTitle.textContent = activeFile.path;
    fileStatus.textContent = humanLabel(activeFile.status);
    fileTabs.hidden = false;
    renderFileView();
  } catch (error) {
    if (selectionVersion !== fileSelectionVersion || selectedRunId !== activeRunId) return;
    fileStatus.textContent = "Unavailable";
    fileContent.replaceChildren(node("p", "error-message", error.message));
  }
}

async function selectRun(runId) {
  const selectionVersion = ++runSelectionVersion;
  fileSelectionVersion += 1;
  activeRunId = runId;
  activeFilePath = null;
  activeFile = null;
  window.currentFiles = [];
  emptyState.hidden = true;
  runDetail.hidden = false;
  renderRuns(window.availableRuns || []);
  runIdLabel.textContent = runId;
  runHeading.textContent = "Loading run";
  runFacts.replaceChildren();
  timeline.replaceChildren(node("li", "list-message", "Loading saved events…"));
  fileList.replaceChildren(node("p", "list-message", "Loading changed files…"));
  fileCount.textContent = "0";
  fileTitle.textContent = "Select a changed file";
  fileStatus.textContent = "";
  fileTabs.hidden = true;
  fileContent.replaceChildren(node("p", "list-message", "Choose a changed file to compare its saved contents."));
  runError.hidden = true;
  patchDownload.hidden = true;
  showStatus("");
  try {
    const encodedId = encodeURIComponent(runId);
    const [detail, fileData] = await Promise.all([
      requestJson(`/api/runs/${encodedId}`),
      requestJson(`/api/runs/${encodedId}/files`),
    ]);
    if (selectionVersion !== runSelectionVersion || runId !== activeRunId) return;
    runHeading.textContent = humanLabel(detail.run.status);
    renderFacts(detail.run);
    renderWorkerRuntime(detail.run);
    renderTimeline(detail.events);
    renderTaskPlan(detail.events, detail.run.validation);
    window.currentFiles = fileData.files;
    renderFiles(fileData.files);
    patchDownload.href = `/api/runs/${encodedId}/patch`;
    patchDownload.hidden = false;
    if (detail.run.error) {
      runError.textContent = `Run error: ${detail.run.error}`;
      runError.hidden = false;
    }
    renderRuns(window.availableRuns || []);
  } catch (error) {
    if (selectionVersion !== runSelectionVersion || runId !== activeRunId) return;
    showStatus(error.message, true);
  }
}

async function loadRuns() {
  refreshButton.disabled = true;
  showStatus("Loading saved runs…");
  try {
    const data = await requestJson("/api/runs");
    window.availableRuns = data.runs;
    renderRuns(data.runs);
    if (activeRunId && data.runs.some((run) => run.run_id === activeRunId)) {
      await selectRun(activeRunId);
    } else if (activeRunId) {
      activeRunId = null;
      runDetail.hidden = true;
      emptyState.hidden = false;
    }
    showStatus(data.runs.length ? `${data.runs.length} finished runs loaded.` : "No finished runs yet.");
  } catch (error) {
    renderRuns([]);
    showStatus(error.message, true);
  } finally {
    refreshButton.disabled = false;
  }
}

refreshButton.addEventListener("click", loadRuns);
fileTabs.addEventListener("click", (event) => {
  const button = event.target.closest("[data-view]");
  if (!button || !activeFile) return;
  activeView = button.dataset.view;
  renderFileView();
});

loadRuns();