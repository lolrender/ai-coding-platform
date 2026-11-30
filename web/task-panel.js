import { ApiError } from "./api.js";

const el = {
  list: document.querySelector("#task-list"),
  count: document.querySelector("#task-count"),
  hint: document.querySelector("#task-list-hint"),
  createForm: document.querySelector("#task-create-form"),
  createTitle: document.querySelector("#task-create-title"),
  createRequest: document.querySelector("#task-create-request"),
  createButton: document.querySelector("#task-create-button"),
  panel: document.querySelector("#task-panel"),
  panelTitle: document.querySelector("#task-panel-title"),
  request: document.querySelector("#task-panel-request"),
  activity: document.querySelector("#task-activity-list"),
  eventStatus: document.querySelector("#task-event-status"),
  context: document.querySelector("#task-context-list"),
  runs: document.querySelector("#task-run-list"),
  createRunButton: document.querySelector("#task-create-run-button"),
  startRuntimeButton: document.querySelector("#task-start-runtime-button"),
  stopRuntimeButton: document.querySelector("#task-stop-runtime-button"),
  runStatus: document.querySelector("#task-run-status"),
  latestRun: document.querySelector("#task-latest-run"),
  runTimeline: document.querySelector("#task-run-timeline"),
  approvals: document.querySelector("#task-approval-list"),
  workspaceSection: document.querySelector("#task-workspace-review"),
  workspaceSummary: document.querySelector("#task-workspace-summary"),
  workspaceChanges: document.querySelector("#task-workspace-changes"),
  workspaceReviewButton: document.querySelector("#task-workspace-review-button"),
  workspaceApplyButton: document.querySelector("#task-workspace-apply-button"),
  refreshButton: document.querySelector("#task-refresh-button"),
  noteForm: document.querySelector("#task-note-form"),
  noteInput: document.querySelector("#task-note-input"),
  noteButton: document.querySelector("#task-note-button"),
};

let options;
let project = null;
let tasks = [];
let selectedTaskId = null;
let listVersion = 0;
let detailVersion = 0;
let refreshTimer = null;
let eventStreamConnected = false;
let lastLiveEvent = null;
let workspaceReviewId = null;
let workspaceReviewPaths = [];

function renderEventStatus() {
  if (!selectedTaskId) {
    setText(el.eventStatus, "Waiting for a task");
  } else if (!eventStreamConnected) {
    setText(el.eventStatus, "Reconnecting to live updates");
  } else if (lastLiveEvent) {
    setText(el.eventStatus, "Live · " + lastLiveEvent.label + " · " + formatDate(lastLiveEvent.createdAt));
  } else {
    setText(el.eventStatus, "Live updates connected");
  }
}

function setText(node, value) {
  node.textContent = value === null || value === undefined ? "" : String(value);
}

function makeRecord(tag, className, value) {
  const item = document.createElement(tag);
  item.className = className;
  setText(item, value);
  return item;
}

function setBusy(button, busy) {
  button.disabled = busy;
  button.setAttribute("aria-busy", busy ? "true" : "false");
}

function setTaskHint(message, hidden) {
  setText(el.hint, message);
  el.hint.hidden = hidden;
}

function renderList() {
  el.list.replaceChildren();
  setText(el.count, String(tasks.length));
  el.createButton.disabled = !project;
  for (const task of tasks) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "task-list-button";
    if (task.id === selectedTaskId) {
      button.classList.add("active");
      button.setAttribute("aria-current", "true");
    }
    const title = makeRecord("span", "task-list-title", task.title);
    const status = makeRecord("span", "task-list-status", task.status.replaceAll("_", " "));
    button.append(title, status);
    button.addEventListener("click", () => {
      void openTask(task.id);
    });
    item.append(button);
    el.list.append(item);
  }
  if (!project) {
    setTaskHint("Select a project to manage its tasks.", false);
  } else if (!tasks.length) {
    setTaskHint("No tasks yet. Save a task plan below.", false);
  } else {
    setTaskHint("", true);
  }
}

function renderRecords(node, records, emptyMessage, build) {
  node.replaceChildren();
  if (!records.length) {
    node.append(makeRecord("li", "task-record-empty", emptyMessage));
    return;
  }
  for (const record of records) {
    node.append(build(record));
  }
}

function formatDate(value) {
  if (!value) return "Time not recorded";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

function contextSummary(item) {
  const content = item.content && typeof item.content === "object" ? item.content : {};
  if (typeof content.text === "string") return content.text;
  try {
    return JSON.stringify(content);
  } catch {
    return "Context entry";
  }
}

function renderActivity(events) {
  renderRecords(el.activity, events.slice(-15).reverse(), "No activity has been recorded yet.", (event) => {
    const item = document.createElement("li");
    item.className = "task-record-item";
    const title = makeRecord("strong", "task-record-heading", event.type.replaceAll(".", " "));
    const date = makeRecord("time", "task-record-meta", formatDate(event.created_at));
    item.append(title, date);
    return item;
  });
}

function renderContext(items) {
  renderRecords(el.context, items.slice(-15).reverse(), "No notes yet.", (entry) => {
    const item = document.createElement("li");
    item.className = "task-record-item";
    const title = makeRecord("strong", "task-record-heading", entry.kind.replaceAll("_", " "));
    const date = makeRecord("time", "task-record-meta", formatDate(entry.created_at));
    const content = makeRecord("p", "task-record-content", contextSummary(entry));
    item.append(title, date, content);
    return item;
  });
}

function renderLatestRun(run) {
  el.latestRun.replaceChildren();
  el.runTimeline.replaceChildren();
  if (!run) {
    setText(el.latestRun, "No run has been recorded yet.");
    return;
  }
  const status = makeRecord("strong", "task-latest-run-status", run.status.replaceAll("_", " "));
  const attempt = makeRecord("span", "task-record-meta", "Attempt " + run.attempt);
  el.latestRun.append(status, attempt);
  const milestones = [["Created", run.created_at], ["Started", run.started_at], ["Ended", run.ended_at]];
  for (const [label, timestamp] of milestones) {
    if (!timestamp) continue;
    const item = document.createElement("li");
    item.className = "task-run-milestone";
    item.append(makeRecord("strong", "task-record-heading", label), makeRecord("time", "task-record-meta", formatDate(timestamp)));
    el.runTimeline.append(item);
  }
  const details = [];
  if (run.provider_key) details.push("Provider: " + run.provider_key);
  if (run.model) details.push("Model: " + run.model);
  if (run.error_code) details.push("Error code: " + run.error_code);
  if (run.exit_code !== null && run.exit_code !== undefined) details.push("Exit code: " + run.exit_code);
  if (details.length) el.latestRun.append(makeRecord("p", "task-record-content", details.join(" · ")));
}

function renderRuns(runs) {
  renderRecords(el.runs, runs.slice(0, 15), "No run records. Saving a task does not start a run.", (run) => {
    const item = document.createElement("li");
    item.className = "task-record-item";
    const title = makeRecord("strong", "task-record-heading", "Attempt " + run.attempt + " · " + run.status.replaceAll("_", " "));
    const provider = run.provider_key ? "Provider: " + run.provider_key : "No provider attached";
    const date = makeRecord("time", "task-record-meta", provider + " · " + formatDate(run.created_at));
    item.append(title, date);
    return item;
  });
}

function renderWorkspaceChanges(changes, review = null) {
  el.workspaceChanges.replaceChildren(); workspaceReviewPaths = [];
  const groups = review && review.changes ? review.changes : changes;
  const labels = [["added","Added"],["modified","Modified"],["deleted","Deleted"],["conflicted","Conflicts"],["unsupported","Unsupported"]];
  let total = 0;
  for (const [key,label] of labels) {
    const entries = Array.isArray(groups && groups[key]) ? groups[key] : []; if (!entries.length) continue;
    el.workspaceChanges.append(makeRecord("h5","task-workspace-group-title",label+" ("+entries.length+")"));
    const list=document.createElement("ul"); list.className="task-workspace-change-list";
    for (const entry of entries) {
      total++; const item=document.createElement("li"); item.className="task-workspace-change";
      const classification=entry.classification||key;
      if (review && ["added","modified","deleted"].includes(classification)) {
        const checkbox=document.createElement("input"); checkbox.type="checkbox"; checkbox.value=entry.path;
        checkbox.setAttribute("aria-label","Select "+entry.path+" for apply");
        checkbox.addEventListener("change",()=>{workspaceReviewPaths=Array.from(el.workspaceChanges.querySelectorAll('input[type="checkbox"]:checked'),input=>input.value);el.workspaceApplyButton.disabled=workspaceReviewPaths.length===0;});
        item.append(checkbox);
      }
      item.append(makeRecord("code","task-workspace-path",entry.path));
      item.append(makeRecord("span","task-workspace-classification",classification.replaceAll("_"," ")));
      if(entry.reason)item.append(makeRecord("small","task-workspace-reason",entry.reason.replaceAll("_"," ")));
      list.append(item);
    }
    el.workspaceChanges.append(list);
  }
  if(!total)el.workspaceChanges.append(makeRecord("p","task-record-empty","No workspace changes to review."));
  const unsupported=changes&&Array.isArray(changes.unsupported_entries)?changes.unsupported_entries.length:0;
  setText(el.workspaceSummary,total+" change entries"+(unsupported?" · "+unsupported+" unsupported workspace entries":""));
  el.workspaceApplyButton.disabled=true;
}
function renderApprovals(approvals) {
  renderRecords(el.approvals, approvals, "No approval requests recorded.", (approval) => {
    const item = document.createElement("li");
    item.className = "task-record-item";
    const decision = approval.decision || "pending";
    const title = makeRecord("strong", "task-record-heading", approval.action_kind + " · " + decision);
    const date = makeRecord("time", "task-record-meta", formatDate(approval.requested_at));
    item.append(title, date);
    return item;
  });
}

async function loadDetail() {
  const taskId = selectedTaskId;
  const projectId = project && project.id;
  if (!taskId || !projectId) return;
  const version = ++detailVersion;
  const base = "/api/tasks/" + taskId;
  try {
    const results = await Promise.all([
      options.api("GET", base),
      options.api("GET", base + "/context?limit=100"),
      options.api("GET", base + "/events?limit=100"),
      options.api("GET", base + "/runs"),
    ]);
    if (version !== detailVersion || selectedTaskId !== taskId || !project || project.id !== projectId) return;
    const task = results[0].task;
    const context = results[1].items || [];
    const events = results[2].events || [];
    const runs = results[3].runs || [];
    const latestRun = runs[0] || null;
    const runtimePage = latestRun
      ? await options.api("GET", "/api/runs/" + latestRun.id + "/runtime")
      : { runtime: { registered: false, running: false } };
    if (version !== detailVersion || selectedTaskId !== taskId || !project || project.id !== projectId) return;
    let workspaceChanges = null;
    if (latestRun && latestRun.status !== "created") {
      try { workspaceChanges = await options.api("GET", "/api/projects/" + projectId + "/workspaces/" + latestRun.id + "/changes"); }
      catch (error) { if (!(error instanceof ApiError) || error.status !== 404) throw error; }
    }
    if (version !== detailVersion || selectedTaskId !== taskId || !project || project.id !== projectId) return;
    const approvalPages = await Promise.all(runs.slice(0, 15).map((run) =>
      options.api("GET", "/api/runs/" + run.id + "/approvals")
    ));
    if (version !== detailVersion || selectedTaskId !== taskId || !project || project.id !== projectId) return;
    const approvals = approvalPages.flatMap((page) => page.approvals || []);
    setText(el.panelTitle, task.title);
    setText(el.request, task.original_request);
    options.setViewerHeader(task.title, task.status.replaceAll("_", " "));
    renderActivity(events);
    renderContext(context);
    renderRuns(runs);
    renderLatestRun(latestRun);
    const activeRunStates = new Set([
      "created", "starting", "planning", "awaiting_approval", "running",
      "paused", "cancelling", "recovery_required",
    ]);
    const runIsActive = Boolean(latestRun && activeRunStates.has(latestRun.status));
    el.createRunButton.disabled = runIsActive || task.status === "completed";
    el.createRunButton.textContent = runIsActive ? "Run already active" : "Create run record";
    const runtimeRunning = runtimePage.runtime && runtimePage.runtime.running === true;
    el.startRuntimeButton.disabled = !latestRun || latestRun.status !== "created" || runtimeRunning;
    el.stopRuntimeButton.disabled = !runtimeRunning;
    setText(
      el.runStatus,
      task.status === "completed"
        ? "This task is complete and cannot be run again."
        : runtimeRunning
          ? "OpenCode is running in the isolated workspace. Provider prompts and external provider access are disabled."
          : latestRun && latestRun.status === "created"
            ? "Start the local OpenCode runtime in an isolated workspace. This does not submit a prompt or contact a provider."
            : runIsActive
              ? "An active or uncertain run exists. Resolve it before creating another."
              : "Creating a run record does not start OpenCode. Start is available for a new run.",
    );
    renderApprovals(approvals);
    workspaceReviewId = null;
    renderWorkspaceChanges(workspaceChanges || {added:[],modified:[],deleted:[],unsupported_entries:[]});
    el.workspaceSection.hidden = !workspaceChanges;
    el.workspaceReviewButton.disabled = !workspaceChanges || runtimeRunning;
    el.workspaceApplyButton.disabled = true;
  } catch (error) {
    if (version === detailVersion) options.showError(error);
  }
}

export async function refresh() {
  if (!project) {
    tasks = [];
    renderList();
    return;
  }
  const version = ++listVersion;
  const projectId = project.id;
  try {
    const data = await options.api("GET", "/api/projects/" + projectId + "/tasks?limit=50");
    if (version !== listVersion || !project || project.id !== projectId) return;
    tasks = data.tasks || [];
    renderList();
    if (selectedTaskId && tasks.some((task) => task.id === selectedTaskId)) {
      await loadDetail();
    } else if (selectedTaskId) {
      selectedTaskId = null;
      lastLiveEvent = null;
      renderEventStatus();
      detailVersion += 1;
      el.panel.hidden = true;
      renderList();
    }
  } catch (error) {
    options.showError(error);
  }
}

async function openTask(taskId) {
  if (!project) return;
  if (selectedTaskId !== taskId || el.panel.hidden) {
    if (!options.onActivate()) return;
  }
  selectedTaskId = taskId;
  lastLiveEvent = null;
  renderEventStatus();
  renderList();
  el.panel.hidden = false;
  await loadDetail();
}

function createIdempotencyKey() {
  if (!globalThis.crypto || typeof globalThis.crypto.randomUUID !== "function") {
    throw new ApiError(0, "secure_random_unavailable", "This browser cannot generate a secure task request key.");
  }
  return globalThis.crypto.randomUUID();
}

async function createTask(event) {
  event.preventDefault();
  if (!project) return;
  const projectId = project.id;
  const title = el.createTitle.value.trim();
  const requestText = el.createRequest.value.trim();
  if (!title || !requestText) return;
  setBusy(el.createButton, true);
  try {
    const response = await options.api(
      "POST",
      "/api/projects/" + projectId + "/tasks",
      { title, request: requestText },
      { "Idempotency-Key": createIdempotencyKey() },
    );
    if (!project || project.id !== projectId) return;
    el.createForm.reset();
    await refresh();
    if (project && project.id === projectId) await openTask(response.task.id);
  } catch (error) {
    options.showError(error);
  } finally {
    setBusy(el.createButton, false);
    el.createButton.disabled = !project;
  }
}

async function createRun() {
  const taskId = selectedTaskId;
  if (!taskId || el.createRunButton.disabled) return;
  setBusy(el.createRunButton, true);
  let created = false;
  try {
    await options.api("POST", "/api/tasks/" + taskId + "/runs", {});
    created = true;
  } catch (error) {
    options.showError(error);
  } finally {
    setBusy(el.createRunButton, false);
  }
  if (created && selectedTaskId === taskId) await refresh();
}

async function startRuntime() {
  const taskId = selectedTaskId;
  if (!taskId || el.startRuntimeButton.disabled) return;
  setBusy(el.startRuntimeButton, true);
  try {
    const runsResponse = await options.api("GET", "/api/tasks/" + taskId + "/runs");
    const run = (runsResponse.runs || [])[0];
    if (!run || run.status !== "created") return;
    await options.api("POST", "/api/runs/" + run.id + "/runtime", {});
  } catch (error) {
    options.showError(error);
  } finally {
    setBusy(el.startRuntimeButton, false);
    if (selectedTaskId === taskId) await loadDetail();
  }
}

async function stopRuntime() {
  const taskId = selectedTaskId;
  if (!taskId || el.stopRuntimeButton.disabled) return;
  setBusy(el.stopRuntimeButton, true);
  try {
    const runsResponse = await options.api("GET", "/api/tasks/" + taskId + "/runs");
    const run = (runsResponse.runs || [])[0];
    if (!run) return;
    await options.api("DELETE", "/api/runs/" + run.id + "/runtime");
  } catch (error) {
    options.showError(error);
  } finally {
    setBusy(el.stopRuntimeButton, false);
    if (selectedTaskId === taskId) await loadDetail();
  }
}

async function reviewWorkspace() {
  const taskId=selectedTaskId; if(!taskId||!project||el.workspaceReviewButton.disabled)return;
  setBusy(el.workspaceReviewButton,true);
  try {
    const response=await options.api("GET","/api/tasks/"+taskId+"/runs"); const run=(response.runs||[])[0]; if(!run)return;
    const review=await options.api("POST","/api/projects/"+project.id+"/workspaces/"+run.id+"/review",{});
    workspaceReviewId=review.review_id; renderWorkspaceChanges({unsupported_entries:[]},review);
    setText(el.workspaceSummary,"Review created · select clean changes to copy into the project.");
  } catch(error){options.showError(error);} finally{setBusy(el.workspaceReviewButton,false);}
}

async function applyWorkspaceChanges() {
  const taskId=selectedTaskId, projectId=project&&project.id, paths=[...workspaceReviewPaths];
  if(!taskId||!projectId||!workspaceReviewId||!paths.length||el.workspaceApplyButton.disabled)return;
  if(!window.confirm("Apply "+paths.length+" selected workspace change(s) to the registered project?"))return;
  setBusy(el.workspaceApplyButton,true);
  try {
    const response=await options.api("GET","/api/tasks/"+taskId+"/runs"); const run=(response.runs||[])[0]; if(!run)return;
    const result=await options.api("POST","/api/projects/"+projectId+"/workspaces/"+run.id+"/apply",{review_id:workspaceReviewId,selected_paths:paths});
    workspaceReviewId=null; workspaceReviewPaths=[];
    setText(el.workspaceSummary,(result.paths_applied||[]).length+" selected path(s) applied.");
  } catch(error){options.showError(error);} finally{setBusy(el.workspaceApplyButton,false);if(selectedTaskId===taskId)await loadDetail();}
}
async function addNote(event) {
  event.preventDefault();
  const taskId = selectedTaskId;
  if (!taskId) return;
  const note = el.noteInput.value.trim();
  if (!note) return;
  setBusy(el.noteButton, true);
  try {
    await options.api(
      "POST",
      "/api/tasks/" + taskId + "/context",
      { kind: "progress", content: { text: note } },
    );
    if (selectedTaskId === taskId) {
      el.noteForm.reset();
      await loadDetail();
    }
  } catch (error) {
    options.showError(error);
  } finally {
    setBusy(el.noteButton, false);
  }
}

export function initTaskPanel(config) {
  options = config;
  renderEventStatus();
  el.createForm.addEventListener("submit", createTask);
  el.noteForm.addEventListener("submit", addNote);
  el.createRunButton.addEventListener("click", () => {
    void createRun();
  });
  el.startRuntimeButton.addEventListener("click", () => {
    void startRuntime();
  });
  el.stopRuntimeButton.addEventListener("click", () => {
    void stopRuntime();
  });
  el.workspaceReviewButton.addEventListener("click", () => { void reviewWorkspace(); });
  el.workspaceApplyButton.addEventListener("click", () => { void applyWorkspaceChanges(); });
  el.refreshButton.addEventListener("click", () => {
    void refresh();
  });
  renderList();
  return {
    async setProject(nextProject) {
      if (refreshTimer !== null) {
        window.clearTimeout(refreshTimer);
        refreshTimer = null;
      }
      project = nextProject;
      tasks = [];
      selectedTaskId = null;
      lastLiveEvent = null;
      renderEventStatus();
      listVersion += 1;
      detailVersion += 1;
      el.panel.hidden = true;
      el.createForm.reset();
      el.noteForm.reset();
      renderList();
      if (project) await refresh();
    },
    closeView() {
      const wasViewing = Boolean(selectedTaskId && !el.panel.hidden);
      selectedTaskId = null;
      detailVersion += 1;
      el.panel.hidden = true;
      renderList();
      if (wasViewing) options.onClose();
    },
    isViewing() {
      return Boolean(selectedTaskId && !el.panel.hidden);
    },
    reset() {
      if (refreshTimer !== null) {
        window.clearTimeout(refreshTimer);
        refreshTimer = null;
      }
      project = null;
      tasks = [];
      selectedTaskId = null;
      listVersion += 1;
      detailVersion += 1;
      el.panel.hidden = true;
      el.createForm.reset();
      el.noteForm.reset();
      renderList();
    },
    refresh,
    setEventConnection(connected) {
      eventStreamConnected = connected === true;
      renderEventStatus();
    },
    handleEvent(eventName, eventData) {
      if (!project || !selectedTaskId) return;
      const payload = eventData && eventData.payload && typeof eventData.payload === "object"
        ? eventData.payload
        : {};
      if (payload.task_id !== selectedTaskId) return;
      lastLiveEvent = {
        label: String(eventName || eventData.type || "task update").replaceAll(".", " "),
        createdAt: eventData.created_at || null,
      };
      renderEventStatus();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
      refreshTimer = window.setTimeout(() => {
        refreshTimer = null;
        void refresh();
      }, 180);
    },
  };
}
