import { ApiError, request } from "./api.js";
import { initTaskPanel } from "./task-panel.js";

const el = {
  loginView: document.querySelector("#login-view"),
  appView: document.querySelector("#app-view"),
  loginForm: document.querySelector("#login-form"),
  loginButton: document.querySelector("#login-button"),
  tokenInput: document.querySelector("#token-input"),
  connectionStatus: document.querySelector("#connection-status"),
  projectList: document.querySelector("#project-list"),
  projectEmpty: document.querySelector("#project-empty"),
  projectForm: document.querySelector("#project-form"),
  projectPath: document.querySelector("#project-path"),
  previewButton: document.querySelector("#preview-button"),
  previewPanel: document.querySelector("#preview-panel"),
  previewPath: document.querySelector("#preview-path"),
  previewWarning: document.querySelector("#preview-warning"),
  registerButton: document.querySelector("#register-button"),
  cancelPreview: document.querySelector("#cancel-preview"),
  fileCount: document.querySelector("#file-count"),
  breadcrumbs: document.querySelector("#breadcrumbs"),
  fileList: document.querySelector("#file-list"),
  fileEmpty: document.querySelector("#file-empty"),
  removeProject: document.querySelector("#remove-project"),
  checkpointCount: document.querySelector("#checkpoint-count"),
  checkpointList: document.querySelector("#checkpoint-list"),
  checkpointEmpty: document.querySelector("#checkpoint-empty"),
  restoreRecoverySection: document.querySelector("#restore-recovery-section"),
  restoreRecoveryList: document.querySelector("#restore-recovery-list"),
  createCheckpoint: document.querySelector("#create-checkpoint-button"),
  restorePanel: document.querySelector("#restore-panel"),
  restoreTitle: document.querySelector("#restore-title"),
  restoreWarning: document.querySelector("#restore-warning"),
  restoreStatus: document.querySelector("#restore-status"),
  restorePathList: document.querySelector("#restore-path-list"),
  restoreReviewButton: document.querySelector("#restore-review-button"),
  restoreFinalPanel: document.querySelector("#restore-final-panel"),
  restoreFinalWarning: document.querySelector("#restore-final-warning"),
  restoreDiffList: document.querySelector("#restore-diff-list"),
  restoreConfirmButton: document.querySelector("#restore-confirm-button"),
  restoreBackButton: document.querySelector("#restore-back-button"),
  restoreCancelButton: document.querySelector("#restore-cancel-button"),
  restoreResultPanel: document.querySelector("#restore-result-panel"),
  restoreResultTitle: document.querySelector("#restore-result-title"),
  restoreResultNote: document.querySelector("#restore-result-note"),
  restoreResultList: document.querySelector("#restore-result-list"),
  viewerProject: document.querySelector("#viewer-project"),
  viewerTitle: document.querySelector("#viewer-title"),
  viewerMeta: document.querySelector("#viewer-meta"),
  currentDocumentTab: document.querySelector("#current-document-tab"),
  documentLanguage: document.querySelector("#document-language"),
  welcomePanel: document.querySelector("#welcome-panel"),
  fileContent: document.querySelector("#file-content"),
  viewerNote: document.querySelector("#viewer-note"),
  errorBanner: document.querySelector("#error-banner"),
  editorHost: document.querySelector("#editor-host"),
  saveButton: document.querySelector("#save-button"),
  dirtyIndicator: document.querySelector("#dirty-indicator"),
  conflictDialog: document.querySelector("#conflict-dialog"),
  conflictTitle: document.querySelector("#conflict-title"),
  conflictMessage: document.querySelector("#conflict-message"),
  conflictReload: document.querySelector("#conflict-reload"),
  conflictOverwrite: document.querySelector("#conflict-overwrite"),
  conflictCancel: document.querySelector("#conflict-cancel"),
  welcomePanel: document.querySelector("#welcome-panel"),
};

const state = {
  csrf: null,
  projects: [],
  selectedProject: null,
  currentDir: "",
  currentFile: null,
  openFiles: [],
  activeDocument: null,
  entries: [],
  truncated: false,
  preview: null,
  events: null,
  refreshTimer: null,
  editor: null,
  editorAvailable: false,
  editorMode: null,
  dirty: false,
  saving: false,
  fileInfo: null,
  statPollTimer: null,
  lastStat: null,
  conflictType: null,
  pollInFlight: false,
  pollToken: 0,
  lastNotifiedStatSha: null,
  checkpoints: [],
  restoreOperations: [],
  selectedCheckpoint: null,
  restoreDiscovery: null,
  restoreFinal: null,
};

const taskPanel = initTaskPanel({
  api,
  showError,
  onActivate: () => {
    if (state.dirty && !window.confirm("You have unsaved changes. Discard them and open this task?")) {
      return false;
    }
    resetViewer();
    el.welcomePanel.hidden = true;
    el.viewerProject.textContent = state.selectedProject ? state.selectedProject.name : "No project selected";
    return true;
  },
  setViewerHeader: (title, meta) => {
    el.viewerTitle.textContent = title;
    el.viewerMeta.textContent = meta;
  },
  onClose: () => {
    el.welcomePanel.hidden = false;
    el.viewerTitle.textContent = "Choose a file";
    el.viewerMeta.textContent = "";
  },
});

function setStatus(text, kind) {
  el.connectionStatus.textContent = text;
  el.connectionStatus.className = `status status-${kind}`;
}

function showError(error) {
  const code = error instanceof ApiError && error.code ? ` (${error.code})` : "";
  const details = error instanceof ApiError && error.details ? error.details : {};
  const affected = [
    ...(Array.isArray(details.uncovered_paths) ? details.uncovered_paths : []),
    ...(Array.isArray(details.mismatched_paths) ? details.mismatched_paths : []),
    ...(Array.isArray(details.paths) ? details.paths : []),
  ];
  const pathNote = affected.length
    ? ` Affected paths: ${affected.slice(0, 8).join(", ")}${affected.length > 8 ? ", …" : ""}.`
    : "";
  el.errorBanner.textContent = `${error.message}${code}${pathNote}`;
  el.errorBanner.hidden = false;
}

function hideError() {
  el.errorBanner.hidden = true;
  el.errorBanner.textContent = "";
}

function detectMode(name) {
  if (typeof name !== "string") return null;
  const lower = name.toLowerCase();
  if (lower.endsWith(".js") || lower.endsWith(".mjs")) return "javascript";
  if (lower.endsWith(".py")) return "python";
  return "text";
}

function initEditor() {
  if (state.editor || typeof CodeMirror === "undefined") {
    if (typeof CodeMirror === "undefined") {
      state.editorAvailable = false;
    }
    return;
  }
  try {
    state.editor = CodeMirror(el.editorHost, {
      value: "",
      lineNumbers: true,
      indentUnit: 4,
      tabSize: 4,
    });
    state.editorAvailable = true;
    state.editor.on("change", () => {
      if (state.saving || !state.activeDocument) return;
      const content = state.editor.getValue();
      state.activeDocument.content = content;
      state.activeDocument.dirty = content !== state.activeDocument.fileInfo.loadedContent;
      state.dirty = state.activeDocument.dirty;
      updateDirtyState();
      renderDocumentTabs();
    });
  } catch {
    state.editorAvailable = false;
    state.editor = null;
  }
}

function updateDirtyState() {
  if (!el.saveButton || !el.dirtyIndicator) return;
  if (state.dirty && state.fileInfo && state.fileInfo.editable && state.editorAvailable) {
    el.saveButton.disabled = false;
    el.dirtyIndicator.hidden = false;
  } else if (state.dirty && state.fileInfo && state.fileInfo.editable && !state.editorAvailable) {
    el.saveButton.disabled = true;
    el.dirtyIndicator.hidden = false;
  } else {
    el.saveButton.disabled = true;
    el.dirtyIndicator.hidden = true;
  }
}

function setEditorMode(name) {
  if (!state.editor || !state.editorAvailable) return;
  const mode = detectMode(name);
  state.editorMode = mode;
  try {
    if (mode === "javascript") {
      state.editor.setOption("mode", "javascript");
    } else if (mode === "python") {
      state.editor.setOption("mode", "python");
    } else {
      state.editor.setOption("mode", null);
    }
  } catch {
    // keep default
  }
}

function showConflict(type, message) {
  state.conflictType = type;
  if (el.conflictTitle) el.conflictTitle.textContent = type === "identity" ? "File identity changed" : "File changed";
  if (el.conflictMessage) el.conflictMessage.textContent = message || "";
  if (el.conflictOverwrite) {
    if (type === "identity") {
      el.conflictOverwrite.hidden = true;
    } else {
      el.conflictOverwrite.hidden = false;
    }
  }
  if (el.conflictDialog) el.conflictDialog.hidden = false;
}

function hideConflict() {
  if (el.conflictDialog) el.conflictDialog.hidden = true;
  state.conflictType = null;
}

function setBusy(button, busy) {
  button.disabled = busy;
  button.setAttribute("aria-busy", String(busy));
}

function formatSize(bytes) {
  if (typeof bytes !== "number") {
    return "";
  }
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KiB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

async function api(method, path, body, extraHeaders = {}) {
  const headers = { ...extraHeaders };
  if (state.csrf) {
    headers["X-CSRF-Token"] = state.csrf;
  }
  try {
    return await request(method, path, { body, headers });
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      handleSessionExpired();
    }
    throw error;
  }
}

function handleSessionExpired() {
  showLogin("Session expired. Restart the server to issue a new startup token.");
}

function showLogin(message) {
  closeEvents();
  if (typeof stopPolling === "function") stopPolling();
  state.csrf = null;
  state.projects = [];
  state.selectedProject = null;
  state.currentDir = "";
  state.currentFile = null;
  state.entries = [];
  state.truncated = false;
  state.preview = null;
  state.dirty = false;
  state.fileInfo = null;
  state.lastStat = null;
  state.lastNotifiedStatSha = null;
  state.checkpoints = [];
  state.selectedCheckpoint = null;
  state.restoreDiscovery = null;
  state.restoreFinal = null;
  if (el.checkpointList) el.checkpointList.replaceChildren();
  if (el.checkpointCount) el.checkpointCount.textContent = "0";
  if (el.checkpointEmpty) el.checkpointEmpty.hidden = false;
  if (el.createCheckpoint) el.createCheckpoint.disabled = true;
  if (el.restorePanel) el.restorePanel.hidden = true;
  state.pollToken += 1;
  taskPanel.reset();
  hideConflict();
  if (typeof updateDirtyState === "function") updateDirtyState();
  el.appView.hidden = true;
  el.loginView.hidden = false;
  el.previewPanel.hidden = true;
  el.projectPath.value = "";
  el.tokenInput.value = "";
  setStatus(message || "Signed out", "idle");
  window.setTimeout(() => el.tokenInput.focus(), 0);
}

function showWorkspace() {
  el.loginView.hidden = true;
  el.appView.hidden = false;
  setStatus("Connected", "ok");
  initEditor();
  if (typeof startPolling === "function") startPolling();
}

async function loadBootstrap() {
  const data = await request("GET", "/api/bootstrap");
  state.csrf = data.csrf_token;
  state.projects = data.projects;
  showWorkspace();
  renderProjects();
  if (state.projects.length > 0) {
    await selectProject(state.projects[0], true);
  } else {
    clearSelection();
  }
  if (el.appView.hidden) {
    return;
  }
  connectEvents();
  setStatus("Live", "ok");
}

async function login(event) {
  event.preventDefault();
  hideError();
  const token = el.tokenInput.value.trim();
  if (!token) {
    showError(new Error("Enter the startup token from the terminal."));
    el.tokenInput.focus();
    return;
  }
  setBusy(el.loginButton, true);
  try {
    await request("POST", "/api/auth/check", { body: { token } });
    await loadBootstrap();
    el.tokenInput.value = "";
  } catch (error) {
    showError(error);
    el.tokenInput.select();
  } finally {
    setBusy(el.loginButton, false);
  }
}

function renderProjects() {
  el.projectList.replaceChildren();
  for (const project of state.projects) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "project-button";
    if (state.selectedProject && state.selectedProject.id === project.id) {
      button.classList.add("active");
      button.setAttribute("aria-current", "true");
    }
    button.title = project.path;

    const name = document.createElement("span");
    name.className = "project-name";
    name.textContent = project.name;

    const path = document.createElement("span");
    path.className = "project-path";
    path.textContent = project.path;

    button.append(name, path);
    button.addEventListener("click", () => {
      void selectProject(project, true);
    });
    item.append(button);
    el.projectList.append(item);
  }
  el.projectEmpty.hidden = state.projects.length > 0;
}

async function loadProjects() {
  const data = await api("GET", "/api/projects");
  state.projects = data.projects;
  if (state.selectedProject) {
    const current = state.projects.find((project) => project.id === state.selectedProject.id);
    if (current) {
      state.selectedProject = current;
    } else {
      clearSelection();
    }
  }
  renderProjects();
}

async function selectProject(project, markOpened) {
  hideError();
  taskPanel.closeView();
  if (!clearOpenDocuments()) return;
  state.selectedProject = project;
  state.currentDir = "";
  state.currentFile = null;
  state.entries = [];
  state.truncated = false;
  renderProjects();
  renderBreadcrumbs();
  renderFiles();
  resetViewer();
  el.viewerProject.textContent = project.name;
  el.removeProject.hidden = false;
  if (markOpened) {
    try {
      const data = await api("POST", `/api/projects/${project.id}/open`);
      state.selectedProject = data.project;
      renderProjects();
    } catch (error) {
      showError(error);
    }
  }
  if (el.createCheckpoint) el.createCheckpoint.disabled = false;
  await loadDirectory("");
  await taskPanel.setProject(state.selectedProject);
  await loadCheckpoints();
}

async function loadDirectory(path) {
  taskPanel.closeView();
  if (!state.selectedProject) {
    return;
  }
  hideError();
  try {
    const project = state.selectedProject;
    const data = await api(
      "GET",
      `/api/projects/${project.id}/files?path=${encodeURIComponent(path)}`,
    );
    state.currentDir = data.path;
    state.currentFile = null;
    state.entries = data.entries;
    state.truncated = data.truncated;
    renderBreadcrumbs();
    renderFiles();
    resetViewer();
    el.viewerProject.textContent = project.name;
    el.viewerTitle.textContent = "Choose a file";
    el.viewerMeta.textContent = data.truncated
      ? `Showing first ${data.entries.length} entries`
      : `${data.entries.length} entries`;
    el.fileCount.textContent = data.truncated ? `${data.entries.length}+` : String(data.entries.length);
    el.fileEmpty.hidden = data.entries.length > 0;
    if (data.entries.length === 0) {
      el.fileEmpty.textContent = "This directory is empty.";
    }
    el.removeProject.hidden = false;
  } catch (error) {
    showError(error);
  }
}

function renderBreadcrumbs() {
  el.breadcrumbs.replaceChildren();
  if (!state.selectedProject) {
    return;
  }
  const segments = state.currentDir ? state.currentDir.split("/") : [];
  const root = document.createElement("button");
  root.type = "button";
  root.className = "crumb";
  root.textContent = state.selectedProject.name;
  root.addEventListener("click", () => {
    void loadDirectory("");
  });
  el.breadcrumbs.append(root);

  let cumulative = "";
  for (const segment of segments) {
    cumulative = cumulative ? `${cumulative}/${segment}` : segment;
    const separator = document.createElement("span");
    separator.className = "crumb-separator";
    separator.textContent = "/";
    separator.setAttribute("aria-hidden", "true");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "crumb";
    button.textContent = segment;
    const target = cumulative;
    button.addEventListener("click", () => {
      void loadDirectory(target);
    });
    el.breadcrumbs.append(separator, button);
  }
}

function renderFiles() {
  el.fileList.replaceChildren();
  if (!state.selectedProject) {
    el.fileEmpty.hidden = false;
    el.fileEmpty.textContent = "Select a project to browse its files.";
    el.fileCount.textContent = "";
    return;
  }
  for (const entry of state.entries) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "file-button";
    if (state.currentFile === entry.path) {
      button.classList.add("active");
      button.setAttribute("aria-current", "true");
    }

    const badge = document.createElement("span");
    badge.className = entry.type === "directory" ? "file-badge directory" : "file-badge";
    badge.textContent = entry.type === "directory" ? "DIR" : "FILE";

    const name = document.createElement("span");
    name.className = "file-name";
    name.textContent = entry.name;

    const size = document.createElement("span");
    size.className = "file-size";
    size.textContent = entry.type === "directory" ? "" : formatSize(entry.size);

    button.append(badge, name, size);
    if (entry.type === "directory") {
      button.title = `Open ${entry.name}`;
      button.addEventListener("click", () => {
        void loadDirectory(entry.path);
      });
    } else {
      button.title = `Read ${entry.name}`;
      button.addEventListener("click", () => {
        void openFile(entry.path);
      });
    }
    item.append(button);
    el.fileList.append(item);
  }
  el.fileEmpty.hidden = state.entries.length > 0;
  if (state.entries.length === 0) {
    el.fileEmpty.textContent = "This directory is empty.";
  }
}

function captureActiveDocument() {
  if (!state.activeDocument) return;
  if (state.editor && state.editorAvailable && state.fileInfo && state.fileInfo.editable) {
    state.activeDocument.content = state.editor.getValue();
    state.activeDocument.dirty = state.activeDocument.content !== state.activeDocument.fileInfo.loadedContent;
  }
  state.activeDocument.fileInfo = state.fileInfo;
  state.activeDocument.lastStat = state.lastStat;
  state.activeDocument.lastNotifiedStatSha = state.lastNotifiedStatSha;
}

function renderDocumentTabs() {
  const list = document.querySelector("#editor-tab-list");
  if (!list) return;
  list.replaceChildren();
  for (const doc of state.openFiles) {
    const tab = document.createElement("div");
    tab.className = "editor-tab";
    tab.setAttribute("role", "presentation");
    tab.classList.toggle("active", doc === state.activeDocument);
    if (doc === state.activeDocument) tab.setAttribute("aria-current", "page");
    const activate = document.createElement("button");
    activate.type = "button";
    activate.className = "editor-tab-activate";
    activate.title = doc.path;
    activate.setAttribute("role", "tab");
    activate.setAttribute("aria-selected", doc === state.activeDocument ? "true" : "false");
    activate.tabIndex = doc === state.activeDocument ? 0 : -1;
    activate.addEventListener("click", () => activateDocument(doc));
    activate.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      const tabs = Array.from(list.querySelectorAll(".editor-tab-activate"));
      const current = tabs.indexOf(activate);
      const nextIndex = event.key === "Home" ? 0
        : event.key === "End" ? tabs.length - 1
        : (current + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
      tabs[nextIndex]?.focus();
      tabs[nextIndex]?.click();
    });
    const dot = document.createElement("span");
    dot.className = "editor-tab-dot";
    dot.setAttribute("aria-hidden", "true");
    const name = document.createElement("span");
    name.className = "editor-tab-name";
    name.textContent = doc.path.split("/").pop() || doc.path;
    const language = document.createElement("span");
    language.className = "editor-tab-language";
    const extension = doc.path.includes(".") ? doc.path.split(".").pop().toUpperCase() : "TEXT";
    language.textContent = extension.slice(0, 8);
    const dirty = document.createElement("span");
    dirty.className = "editor-tab-dirty";
    dirty.textContent = doc.dirty ? "●" : "";
    dirty.setAttribute("aria-label", doc.dirty ? "Unsaved changes" : "Saved");
    activate.append(dot, name, language, dirty);
    const close = document.createElement("button");
    close.type = "button";
    close.className = "editor-tab-close";
    close.textContent = "×";
    close.setAttribute("aria-label", "Close " + doc.path);
    close.title = "Close tab";
    close.addEventListener("click", () => closeDocument(doc));
    tab.append(activate, close);
    list.append(tab);
  }
  if (state.openFiles.length === 0) {
    const empty = document.createElement("span");
    empty.className = "editor-tabs-empty";
    empty.textContent = "No files open";
    list.append(empty);
  }
}

function clearOpenDocuments(confirmDiscard = true) {
  if (confirmDiscard && state.openFiles.some((doc) => doc.dirty) &&
      !window.confirm("This project has open files with unsaved changes. Discard those edits and switch projects?")) {
    return false;
  }
  state.openFiles = [];
  state.activeDocument = null;
  renderDocumentTabs();
  return true;
}

function activateDocument(doc) {
  if (state.saving || !doc || !state.openFiles.includes(doc)) return;
  captureActiveDocument();
  taskPanel.closeView();
  state.activeDocument = doc;
  state.currentFile = doc.path;
  state.fileInfo = doc.fileInfo;
  state.dirty = !!doc.dirty;
  state.lastStat = doc.lastStat || null;
  state.lastNotifiedStatSha = doc.lastNotifiedStatSha || null;
  hideConflict();
  renderFiles();
  el.viewerProject.textContent = state.selectedProject ? state.selectedProject.name : "No project selected";
  el.viewerTitle.textContent = doc.path;
  el.viewerMeta.textContent = formatSize(doc.fileInfo.size);
  el.welcomePanel.hidden = true;
  if (state.editorAvailable && state.editor && doc.fileInfo.editable) {
    el.editorHost.hidden = false;
    el.fileContent.hidden = true;
    setEditorMode(doc.path);
    state.saving = true;
    state.editor.setValue(doc.content || "");
    state.saving = false;
  } else {
    el.editorHost.hidden = true;
    el.fileContent.hidden = false;
    el.fileContent.textContent = doc.content || "";
  }
  el.viewerNote.hidden = !!doc.content;
  if (!doc.content) {
    el.viewerNote.textContent = state.editorAvailable ? "This file is empty." : "CodeMirror unavailable. Showing read-only content.";
    el.viewerNote.hidden = false;
  } else if (!state.editorAvailable) {
    el.viewerNote.textContent = "CodeMirror unavailable. Showing read-only content.";
    el.viewerNote.hidden = false;
  }
  renderDocumentTabs();
  updateDirtyState();
  startPolling();
}

function closeDocument(doc) {
  if (state.saving || !doc || !state.openFiles.includes(doc)) return;
  if (doc === state.activeDocument) captureActiveDocument();
  if (doc.dirty && !window.confirm("This file has unsaved changes. Close it and discard those edits?")) return;
  const index = state.openFiles.indexOf(doc);
  state.openFiles.splice(index, 1);
  if (doc === state.activeDocument) {
    state.activeDocument = null;
    state.fileInfo = null;
    state.currentFile = null;
    const next = state.openFiles[Math.min(index, state.openFiles.length - 1)];
    if (next) {
      activateDocument(next);
    } else {
      state.dirty = false;
      state.lastStat = null;
      state.lastNotifiedStatSha = null;
      stopPolling();
      if (state.editor) {
        state.saving = true;
        state.editor.setValue("");
        state.saving = false;
      }
      el.editorHost.hidden = true;
      el.fileContent.hidden = true;
      el.welcomePanel.hidden = false;
      el.viewerTitle.textContent = "Choose a file";
      el.viewerMeta.textContent = "";
      updateDirtyState();
    }
  }
  renderDocumentTabs();
}

async function openFile(path) {
  hideError();
  if (!state.selectedProject) return;
  const existing = state.openFiles.find((doc) => doc.projectId === state.selectedProject.id && doc.path === path);
  if (existing) {
    activateDocument(existing);
    return;
  }
  try {
    taskPanel.closeView();
    state.pollToken += 1;
    const token = state.pollToken;
    const project = state.selectedProject;
    initEditor();
    let stat = null;
    try {
      stat = await api("GET", `/api/projects/${project.id}/file/stat?path=${encodeURIComponent(path)}`);
    } catch {}
    const data = await api("GET", `/api/projects/${project.id}/file?path=${encodeURIComponent(path)}`);
    if (token !== state.pollToken || !state.selectedProject || state.selectedProject.id !== project.id) return;
    const fileInfo = {
      path: data.path,
      content: data.content,
      loadedContent: data.content,
      sha256: stat && stat.sha256 ? stat.sha256 : null,
      editable: stat ? !!stat.editable : true,
      size: data.size,
    };
    const doc = {
      projectId: project.id,
      path: data.path,
      content: data.content || "",
      dirty: false,
      fileInfo,
      lastStat: stat,
      lastNotifiedStatSha: stat && stat.sha256 ? stat.sha256 : null,
    };
    state.openFiles.push(doc);
    activateDocument(doc);
  } catch (error) {
    showError(error);
  }
}

window.addEventListener("beforeunload", (e) => {
  if (state.dirty) {
    e.preventDefault();
    e.returnValue = "";
  }
});

function resetViewer() {
  if (el.restorePanel) el.restorePanel.hidden = true;
  if (el.restoreFinalPanel) el.restoreFinalPanel.hidden = true;
  if (el.restoreResultPanel) el.restoreResultPanel.hidden = true;
  state.selectedCheckpoint = null;
  state.restoreDiscovery = null;
  state.restoreFinal = null;
  captureActiveDocument();
  state.activeDocument = null;
  el.fileContent.hidden = true;
  el.fileContent.textContent = "";
  if (el.editorHost) el.editorHost.hidden = true;
  if (state.editor) {
    state.saving = true;
    try { state.editor.setValue(""); } catch {}
    state.saving = false;
  }
  el.viewerNote.hidden = true;
  el.welcomePanel.hidden = false;
  state.currentFile = null;
  renderDocumentTabs();
  state.dirty = false;
  state.fileInfo = null;
  state.lastStat = null;
  state.lastNotifiedStatSha = null;
  state.pollToken += 1;
  if (typeof stopPolling === "function") stopPolling();
  hideConflict();
  updateDirtyState();
}

function clearSelection() {
  taskPanel.reset();
  clearOpenDocuments(false);
  state.selectedProject = null;
  state.currentDir = "";
  state.currentFile = null;
  state.entries = [];
  state.truncated = false;
  renderProjects();
  renderBreadcrumbs();
  renderFiles();
  state.pollToken += 1;
  if (typeof stopPolling === "function") stopPolling();
  resetViewer();
  el.viewerProject.textContent = "No project selected";
  el.viewerTitle.textContent = "Choose a file";
  el.viewerMeta.textContent = "";
  el.removeProject.hidden = true;
  el.fileCount.textContent = "";
  if (el.createCheckpoint) el.createCheckpoint.disabled = true;
  state.checkpoints = [];
  if (el.checkpointList) el.checkpointList.replaceChildren();
  if (el.checkpointCount) el.checkpointCount.textContent = "0";
  if (el.checkpointEmpty) el.checkpointEmpty.hidden = false;
}

async function previewProject(event) {
  event.preventDefault();
  hideError();
  const path = el.projectPath.value.trim();
  if (!path) {
    el.projectPath.focus();
    return;
  }
  setBusy(el.previewButton, true);
  try {
    const data = await api("POST", "/api/projects/preview", { path });
    state.preview = { ...data, raw_path: path };
    el.previewPath.textContent = data.canonical_path;
    if (data.duplicate) {
      el.previewWarning.textContent = "This directory is already registered.";
      el.registerButton.disabled = true;
    } else {
      el.previewWarning.textContent = "Confirm that this exact canonical directory is the one you intend to register.";
      el.registerButton.disabled = false;
    }
    el.previewPanel.hidden = false;
    el.registerButton.focus();
  } catch (error) {
    showError(error);
  } finally {
    setBusy(el.previewButton, false);
  }
}

async function registerProject() {
  if (!state.preview || state.preview.duplicate) {
    return;
  }
  hideError();
  setBusy(el.registerButton, true);
  try {
    const data = await api("POST", "/api/projects", {
      path: state.preview.raw_path,
      confirmed_path: state.preview.canonical_path,
      confirm: true,
    });
    state.preview = null;
    el.previewPanel.hidden = true;
    el.previewPath.textContent = "";
    el.previewWarning.textContent = "";
    el.projectPath.value = "";
    await loadProjects();
    const project = data.project;
    if (project) {
      await selectProject(project, false);
    }
  } catch (error) {
    showError(error);
  } finally {
    setBusy(el.registerButton, false);
  }
}

function cancelPreview() {
  state.preview = null;
  el.previewPanel.hidden = true;
  el.previewPath.textContent = "";
  el.previewWarning.textContent = "";
  el.registerButton.disabled = false;
  el.projectPath.focus();
}

async function removeSelectedProject() {
  const project = state.selectedProject;
  if (!project) {
    return;
  }
  const confirmed = window.confirm(
    `Remove "${project.name}" from the list? Files on disk will not be changed.`,
  );
  if (!confirmed) {
    return;
  }
  hideError();
  setBusy(el.removeProject, true);
  try {
    await api("DELETE", `/api/projects/${project.id}`);
    clearSelection();
    await loadProjects();
  } catch (error) {
    showError(error);
  } finally {
    setBusy(el.removeProject, false);
  }
}

function connectEvents() {
  if (state.events) {
    return;
  }
  const source = new EventSource("/api/events");
  state.events = source;
  source.onopen = () => {
    if (state.events === source) {
      setStatus("Live", "ok");
      taskPanel.setEventConnection(true);
    }
  };
  source.onerror = () => {
    if (state.events === source) {
      setStatus("Reconnecting", "warn");
      taskPanel.setEventConnection(false);
    }
  };
  source.addEventListener("project.added", scheduleProjectRefresh);
  source.addEventListener("project.opened", scheduleProjectRefresh);
  source.addEventListener("project.removed", (event) => {
    const data = parseEventData(event);
    if (data && state.selectedProject && data.payload && data.payload.id === state.selectedProject.id) {
      clearSelection();
    }
    scheduleProjectRefresh();
  });
  for (const eventName of [
    "task.created", "task.status_changed", "task.context_added",
    "run.created", "run.status_changed", "run.recovery_required",
    "approval.requested", "approval.decided",
    "agent.plan", "agent.text", "agent.status", "agent.tool_activity",
    "agent.completed", "agent.error", "agent.session_lost",
  ]) {
    source.addEventListener(eventName, (event) => {
      taskPanel.handleEvent(eventName, parseEventData(event));
    });
  }
  source.addEventListener("events.gap", () => {
    void refreshAll();
  });
  source.addEventListener("auth.expired", () => {
    showLogin("Session expired. Restart the server to issue a new startup token.");
  });
}

function closeEvents() {
  if (state.events) {
    state.events.close();
    state.events = null;
    taskPanel.setEventConnection(false);
  }
}

function parseEventData(event) {
  try {
    return JSON.parse(event.data);
  } catch {
    return null;
  }
}

function scheduleProjectRefresh() {
  if (state.refreshTimer) {
    window.clearTimeout(state.refreshTimer);
  }
  state.refreshTimer = window.setTimeout(() => {
    state.refreshTimer = null;
    void loadProjects().catch(showError);
  }, 100);
}

async function refreshAll() {
  try {
    await loadProjects();
    if (state.selectedProject) {
      const taskViewOpen = taskPanel.isViewing();
      const file = state.currentFile;
      if (!taskViewOpen) {
        await loadDirectory(state.currentDir);
        if (file) {
          await openFile(file);
        }
      }
      await taskPanel.refresh();
    }
  } catch (error) {
    showError(error);
  }
}

async function loadCheckpoints() {
  const project = state.selectedProject;
  if (!project) return;
  try {
    const data = await api("GET", `/api/projects/${project.id}/checkpoints`);
    if (!state.selectedProject || state.selectedProject.id !== project.id) return;
    state.checkpoints = data.checkpoints || [];
    renderCheckpoints();
    await loadRestoreOperations(project.id);
  } catch (error) {
    showError(error);
  }
}

async function loadRestoreOperations(projectId) {
  try {
    const data = await api("GET", `/api/projects/${projectId}/restore-operations`);
    if (!state.selectedProject || state.selectedProject.id !== projectId) return;
    state.restoreOperations = data.operations || [];
    renderRestoreOperations();
  } catch (error) {
    showError(error);
  }
}

function renderRestoreOperations() {
  if (!el.restoreRecoverySection || !el.restoreRecoveryList) return;
  el.restoreRecoveryList.replaceChildren();
  const rows = state.restoreOperations || [];
  el.restoreRecoverySection.hidden = rows.length === 0;
  for (const operation of rows) {
    const result = operation.result || {};
    const item = document.createElement("li");
    const detail = document.createElement("p");
    detail.className = "checkpoint-meta";
    const stateLabel = result.status === "interrupted"
      ? "Interrupted restore"
      : result.status === "executing"
        ? "Restore in progress"
        : "Restore needs attention";
    detail.textContent = `${stateLabel} · ${result.phase || operation.state}`;
    item.append(detail);
    for (const pathResult of (result.paths || []).slice(-8)) {
      const pathNote = document.createElement("p");
      pathNote.className = "restore-path-meta";
      pathNote.textContent = `${pathResult.path || "Repository"} · ${pathResult.status}${pathResult.reason ? ` · ${Array.isArray(pathResult.reason) ? pathResult.reason.join(", ") : pathResult.reason}` : ""}`;
      item.append(pathNote);
    }
    if (result.next_path) {
      const uncertain = document.createElement("p");
      uncertain.className = "restore-path-meta";
      uncertain.textContent = `The operation may have stopped while changing: ${result.next_path}`;
      item.append(uncertain);
    }
    const recoveryId = result.pre_restore_checkpoint_id;
    if (recoveryId && operation.recovery_checkpoint_available) {
      const checkpoint = state.checkpoints.find(row => row.id === recoveryId);
      const note = document.createElement("p");
      note.className = "restore-path-meta";
      note.textContent = `Pre-restore checkpoint: ${recoveryId}`;
      item.append(note);
      if (checkpoint) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "checkpoint-button";
        button.textContent = "Review recovery checkpoint";
        button.addEventListener("click", () => void openCheckpointRestore(checkpoint));
        item.append(button);
      }
    } else {
      const note = document.createElement("p");
      note.className = "restore-path-meta";
      note.textContent = recoveryId
        ? `Recovery checkpoint ${recoveryId} is not complete or could not be verified. Do not assume the affected files are recoverable.`
        : "No complete pre-restore checkpoint was recorded. Inspect the project files before continuing.";
      item.append(note);
    }
    el.restoreRecoveryList.append(item);
  }
}

function renderCheckpoints() {
  if (!el.checkpointList) return;
  el.checkpointList.replaceChildren();
  const rows = state.checkpoints || [];
  if (el.checkpointCount) el.checkpointCount.textContent = String(rows.length);
  if (el.checkpointEmpty) {
    el.checkpointEmpty.hidden = rows.length > 0;
    el.checkpointEmpty.textContent = state.selectedProject
      ? "No checkpoints yet."
      : "Select a project to view its checkpoints.";
  }
  for (const checkpoint of rows) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "checkpoint-button";
    const name = document.createElement("span");
    name.className = "checkpoint-name";
    name.textContent = checkpoint.status === "complete" ? "Complete checkpoint" : "Incomplete checkpoint";
    const meta = document.createElement("span");
    meta.className = "checkpoint-meta";
    const date = checkpoint.created_at || "Unknown date";
    meta.textContent = `${date} · ${checkpoint.file_count} files · ${formatSize(checkpoint.byte_count || 0)}`;
    button.append(name, meta);
    button.disabled = false;
    button.title = checkpoint.status === "complete"
      ? "Preview a guarded restore"
      : "Inspect why this checkpoint is incomplete";
    button.addEventListener("click", () => void openCheckpointRestore(checkpoint));
    item.append(button);
    el.checkpointList.append(item);
  }
}

async function createCheckpoint() {
  const project = state.selectedProject;
  if (!project || !el.createCheckpoint) return;
  hideError();
  setBusy(el.createCheckpoint, true);
  try {
    const created = await api("POST", `/api/projects/${project.id}/checkpoints`, {});
    await loadCheckpoints();
    if (created.status === "incomplete") {
      showError(new ApiError(409, "checkpoint_incomplete", "Checkpoint created, but unsupported paths were skipped. It is inspection-only."));
    }
  } catch (error) {
    showError(error);
  } finally {
    setBusy(el.createCheckpoint, false);
  }
}

function restoreEndpoint(checkpointId, suffix) {
  return `/api/projects/${state.selectedProject.id}/checkpoints/${checkpointId}${suffix ? `/${suffix}` : ""}`;
}

async function openCheckpointRestore(checkpoint) {
  if (!state.selectedProject) return;
  if (state.dirty && !window.confirm("Opening checkpoint recovery will discard the current unsaved editor buffer. Continue?")) {
    return;
  }
  hideError();
  taskPanel.closeView();
  resetViewer();
  state.selectedCheckpoint = checkpoint;
  el.welcomePanel.hidden = true;
  el.restorePanel.hidden = false;
  el.viewerTitle.textContent = "Checkpoint recovery";
  el.viewerMeta.textContent = checkpoint.created_at || "";
  el.restoreTitle.textContent = "Review checkpoint changes";
  el.restoreWarning.textContent = "This is a read-only discovery preview. No project files will change until you explicitly confirm the final restore.";
  el.restoreStatus.textContent = "Building restore preview…";
  el.restorePathList.hidden = false;
  el.restoreReviewButton.parentElement.hidden = false;
  el.restorePathList.replaceChildren();
  el.restoreFinalPanel.hidden = true;
  el.restoreResultPanel.hidden = true;
  el.restoreReviewButton.disabled = true;
  try {
    const detail = await api("GET", restoreEndpoint(checkpoint.id, ""));
    if (!detail.restore_allowed) {
      el.restoreStatus.textContent = "This checkpoint is incomplete and cannot be restored.";
      const unsupported = detail.manifest && detail.manifest.unsupported_paths
        ? detail.manifest.unsupported_paths
        : [];
      for (const row of unsupported) {
        const li = document.createElement("li");
        li.className = "restore-path-row";
        li.textContent = `${row.path} · ${row.reason}`;
        el.restorePathList.append(li);
      }
      return;
    }
    const preview = await api("POST", restoreEndpoint(checkpoint.id, "restore-preview"), {
      selected_paths: [],
      overwrite_conflicts: [],
    });
    if (!state.selectedCheckpoint || state.selectedCheckpoint.id !== checkpoint.id) return;
    state.restoreDiscovery = preview;
    renderRestoreSelection(preview);
  } catch (error) {
    el.restoreStatus.textContent = "";
    showError(error);
  }
}

function renderRestoreSelection(preview) {
  el.restorePathList.hidden = false;
  el.restoreReviewButton.parentElement.hidden = false;
  el.restorePathList.replaceChildren();
  el.restoreFinalPanel.hidden = true;
  el.restoreResultPanel.hidden = true;
  for (const row of preview.paths || []) {
    const item = document.createElement("li");
    item.className = "restore-path-row";
    const selectLabel = document.createElement("label");
    selectLabel.className = "restore-choice";
    const select = document.createElement("input");
    select.type = "checkbox";
    select.checked = row.status !== "not_restorable";
    select.disabled = row.status === "not_restorable";
    select.dataset.restoreSelect = "true";
    select.value = row.path;
    const title = document.createElement("span");
    title.textContent = `${row.path} · ${row.action} · ${row.status}`;
    selectLabel.append(select, title);
    item.append(selectLabel);

    if (row.index_effect) {
      const indexNote = document.createElement("p");
      indexNote.className = "restore-path-meta";
      indexNote.textContent = `Git index consequence: ${row.index_effect}`;
      item.append(indexNote);
    }

    if (row.conflict) {
      const approveLabel = document.createElement("label");
      approveLabel.className = "restore-choice";
      const approve = document.createElement("input");
      approve.type = "checkbox";
      approve.checked = false;
      approve.disabled = row.status === "not_restorable";
      approve.dataset.restoreApprove = "true";
      approve.value = row.path;
      const approveText = document.createElement("span");
      approveText.textContent = `Explicitly allow overwriting this conflict (${(row.conflict_reasons || []).join(", ")})`;
      approveLabel.append(approve, approveText);
      item.append(approveLabel);
      select.addEventListener("change", () => {
        approve.disabled = !select.checked || row.status === "not_restorable";
        if (!select.checked) approve.checked = false;
      });
    }
    if (row.reason) {
      const reason = document.createElement("p");
      reason.className = "restore-path-meta";
      reason.textContent = `Not restorable: ${row.reason}`;
      item.append(reason);
    }
    if (row.diff) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "Show proposed diff";
      const diff = document.createElement("pre");
      diff.textContent = row.diff;
      details.append(summary, diff);
      item.append(details);
    } else if (row.binary) {
      const note = document.createElement("p");
      note.className = "restore-path-meta";
      note.textContent = "Binary change: exact text diff is unavailable. Explicit per-path approval is required.";
      item.append(note);
    }
    el.restorePathList.append(item);
  }
  el.restoreStatus.textContent = `${preview.paths.length} changed paths. Select the paths to restore; conflicts remain skipped unless individually approved.`;
  el.restoreReviewButton.disabled = preview.paths.length === 0;
}

async function reviewSelectedRestore() {
  const project = state.selectedProject;
  const checkpoint = state.selectedCheckpoint;
  if (!project || !checkpoint) return;
  const selectedPaths = [...el.restorePathList.querySelectorAll("[data-restore-select]:checked")].map(input => input.value);
  const approvedConflicts = [...el.restorePathList.querySelectorAll("[data-restore-approve]:checked")].map(input => input.value);
  if (!selectedPaths.length) {
    showError(new ApiError(400, "restore_empty_selection", "Select at least one restorable path."));
    return;
  }
  setBusy(el.restoreReviewButton, true);
  try {
    const preview = await api("POST", restoreEndpoint(checkpoint.id, "restore-preview"), {
      selected_paths: selectedPaths,
      overwrite_conflicts: approvedConflicts,
    });
    state.restoreFinal = preview;
    renderFinalRestorePreview(preview);
  } catch (error) {
    showError(error);
  } finally {
    setBusy(el.restoreReviewButton, false);
  }
}

function renderFinalRestorePreview(preview) {
  el.restorePathList.hidden = true;
  el.restoreReviewButton.parentElement.hidden = true;
  el.restoreDiffList.replaceChildren();
  for (const row of preview.paths || []) {
    const item = document.createElement("section");
    item.className = "restore-diff-item";
    const title = document.createElement("h5");
    title.textContent = `${row.path} · ${row.action} · ${row.status}`;
    item.append(title);
    const meta = document.createElement("p");
    meta.className = "restore-path-meta";
    meta.textContent = row.conflict
      ? `Conflict: ${(row.conflict_reasons || []).join(", ")}${preview.overwrite_conflicts.includes(row.path) ? " · explicitly approved" : " · will be skipped"}`
      : "No conflict detected at preview time.";
    item.append(meta);
    if (row.index_effect) {
      const indexNote = document.createElement("p");
      indexNote.className = "restore-path-meta";
      indexNote.textContent = `Git index consequence: ${row.index_effect}`;
      item.append(indexNote);
    }
    const diff = document.createElement("pre");
    diff.textContent = row.diff || (row.binary ? "Binary content; text diff unavailable." : "No text diff available.");
    item.append(diff);
    el.restoreDiffList.append(item);
  }
  const willWrite = preview.paths.some(row =>
    row.status !== "already_target" && (!row.conflict || preview.overwrite_conflicts.includes(row.path))
  );
  el.restoreFinalWarning.textContent = willWrite
    ? "Final preview is bound to the current HEAD, index, selected paths, and affected file states. It expires in five minutes. A complete pre-restore checkpoint is created before the first write. The Git index and branch are never restored."
    : "No selected path requires a file write. Unapproved conflicts will be skipped, and no recovery checkpoint will be created. The Git index and branch are never restored.";
  el.restoreFinalPanel.hidden = false;
  el.restoreResultPanel.hidden = true;
  el.restoreConfirmButton.disabled = false;
  el.restoreStatus.textContent = `Final review ready · ${preview.selected_paths.length} selected paths · ${preview.overwrite_conflicts.length} conflict approvals.`;
}

async function confirmCheckpointRestore() {
  const project = state.selectedProject;
  const checkpoint = state.selectedCheckpoint;
  const preview = state.restoreFinal;
  if (!project || !checkpoint || !preview) return;
  const skipped = preview.paths.filter(row => row.conflict && !preview.overwrite_conflicts.includes(row.path)).length;
  const willWrite = preview.paths.some(row =>
    row.status !== "already_target" && (!row.conflict || preview.overwrite_conflicts.includes(row.path))
  );
  const recoveryMessage = willWrite
    ? "A complete pre-restore checkpoint will be created before the first write."
    : "No file writes are needed, so no recovery checkpoint will be created.";
  const message = `Restore ${preview.selected_paths.length} selected paths? ${recoveryMessage} ${preview.overwrite_conflicts.length} conflicting paths are approved for overwrite; ${skipped} unapproved conflicts will be skipped. The Git index, HEAD, and branch will not be changed.`;
  if (!window.confirm(message)) return;
  setBusy(el.restoreConfirmButton, true);
  let completed = false;
  try {
    const result = await api("POST", restoreEndpoint(checkpoint.id, "restore"), {
      preview_token: preview.preview_token,
      confirm: true,
      overwrite_conflicts: preview.overwrite_conflicts,
    });
    completed = true;
    el.restoreResultPanel.hidden = false;
    el.restoreResultTitle.textContent = result.status === "partial_failure"
      ? "Restore stopped with errors"
      : result.status === "completed_with_skips"
        ? "Restore finished with conflicts skipped"
        : "Restore finished";
    el.restoreResultNote.textContent = result.pre_restore_checkpoint_id
      ? `Recovery checkpoint: ${result.pre_restore_checkpoint_id}. It protects supported working-tree bytes only, not the Git index or staged/unstaged distinction.`
      : "No file writes were needed, so no pre-restore checkpoint was created.";
    el.restoreResultList.replaceChildren();
    for (const row of result.paths || []) {
      const li = document.createElement("li");
      li.textContent = `${row.path || "Repository"} · ${row.status}${row.reason ? ` · ${Array.isArray(row.reason) ? row.reason.join(", ") : row.reason}` : ""}`;
      if (row.index_effect) li.textContent += ` · Git index consequence: ${row.index_effect}`;
      el.restoreResultList.append(li);
    }
    el.restoreStatus.textContent = `Restore result: ${result.status}. HEAD preserved: ${result.head_preserved}. Index preserved: ${result.index_preserved}.`;
    el.restoreConfirmButton.disabled = true;
    await loadCheckpoints();
  } catch (error) {
    showError(error);
    if (error && typeof error.code === "string" && error.code.startsWith("restore_")) {
      state.restoreFinal = null;
      el.restoreConfirmButton.disabled = true;
      el.restoreFinalPanel.hidden = true;
      el.restorePathList.hidden = false;
      el.restoreReviewButton.parentElement.hidden = false;
      el.restoreReviewButton.disabled = false;
      if ([
        "restore_recovery_required",
        "restore_stopped_with_recovery_point",
        "restore_recovery_checkpoint_incomplete",
        "restore_recovery_checkpoint_failed",
        "restore_recovery_coverage_incomplete",
      ].includes(error.code)) {
        await loadCheckpoints();
      }
    }
  } finally {
    setBusy(el.restoreConfirmButton, false);
    if (completed) el.restoreConfirmButton.disabled = true;
  }
}

function closeRestorePanel() {
  state.selectedCheckpoint = null;
  state.restoreDiscovery = null;
  state.restoreFinal = null;
  el.restorePanel.hidden = true;
  el.welcomePanel.hidden = false;
  el.viewerTitle.textContent = "Choose a file";
  el.viewerMeta.textContent = "";
}

el.loginForm.addEventListener("submit", login);
el.projectForm.addEventListener("submit", previewProject);
el.registerButton.addEventListener("click", registerProject);
el.cancelPreview.addEventListener("click", cancelPreview);
el.removeProject.addEventListener("click", removeSelectedProject);
el.createCheckpoint.addEventListener("click", () => void createCheckpoint());
el.restoreReviewButton.addEventListener("click", () => void reviewSelectedRestore());
el.restoreConfirmButton.addEventListener("click", () => void confirmCheckpointRestore());
el.restoreBackButton.addEventListener("click", () => {
  state.restoreFinal = null;
  el.restoreFinalPanel.hidden = true;
  el.restorePathList.hidden = false;
  el.restoreReviewButton.parentElement.hidden = false;
  el.restoreReviewButton.disabled = false;
  el.restoreStatus.textContent = "Adjust the selection and review it again.";
});
el.restoreCancelButton.addEventListener("click", closeRestorePanel);
async function doSave() {
  if (!state.fileInfo || !state.selectedProject) return;
  if (!state.editorAvailable || !state.editor) {
    showError(new ApiError(0, "editor_unavailable", "CodeMirror is unavailable. Cannot save."));
    return;
  }
  if (!state.dirty || state.saving) return;
  const content = state.editor.getValue();
  const baseSha = state.fileInfo.sha256;
  if (!baseSha) {
    showError(new ApiError(400, "missing_base_sha256", "Missing base hash for save."));
    return;
  }
  state.saving = true;
  if (el.saveButton) el.saveButton.disabled = true;
  try {
    const res = await api(
      "PUT",
      `/api/projects/${state.selectedProject.id}/file?path=${encodeURIComponent(state.fileInfo.path)}`,
      { content, base_sha256: baseSha },
    );
    state.fileInfo.loadedContent = content;
    if (state.activeDocument) { state.activeDocument.content = content; state.activeDocument.dirty = false; }
    state.fileInfo.sha256 = res.sha256;
    state.fileInfo.size = res.size;
    state.dirty = false;
    if (state.activeDocument) state.activeDocument.dirty = false;
    renderDocumentTabs();
    state.lastStat = { sha256: res.sha256, size: res.size, mtime_ns: res.mtime_ns, path: res.path };
    state.lastNotifiedStatSha = res.sha256;
    hideConflict();
    el.viewerMeta.textContent = formatSize(res.size);
    state.saving = false;
    updateDirtyState();
    try {
      const st = await api("GET", `/api/projects/${state.selectedProject.id}/file/stat?path=${encodeURIComponent(state.fileInfo.path)}`);
      state.lastStat = st;
      if (st && st.sha256) {
        state.fileInfo.sha256 = st.sha256;
        state.lastNotifiedStatSha = st.sha256;
      }
    } catch {}
  } catch (error) {
    state.saving = false;
    updateDirtyState();
    if (error instanceof ApiError && error.status === 409 && error.code === "file_conflict") {
      showConflict("conflict", error.message || "The file changed on disk since it was loaded.");
      return;
    }
    if (error instanceof ApiError && error.status === 409 && error.code === "file_identity_changed") {
      showConflict("identity", error.message || "The file identity changed on disk.");
      return;
    }
    showError(error);
  }
}

async function overwriteCurrentFile() {
  if (!state.fileInfo || !state.selectedProject) return;
  if (!state.editorAvailable || !state.editor) {
    showError(new ApiError(0, "editor_unavailable", "CodeMirror is unavailable. Cannot overwrite."));
    return;
  }
  const content = state.editor.getValue();
  const baseSha = state.fileInfo.sha256 || "0".repeat(64);
  state.saving = true;
  if (el.saveButton) el.saveButton.disabled = true;
  try {
    const res = await api(
      "PUT",
      `/api/projects/${state.selectedProject.id}/file?path=${encodeURIComponent(state.fileInfo.path)}`,
      { content, base_sha256: baseSha, resolution: "overwrite" },
    );
    state.fileInfo.loadedContent = content;
    if (state.activeDocument) { state.activeDocument.content = content; state.activeDocument.dirty = false; }
    state.fileInfo.sha256 = res.sha256;
    state.fileInfo.size = res.size;
    state.dirty = false;
    if (state.activeDocument) state.activeDocument.dirty = false;
    renderDocumentTabs();
    state.lastStat = { sha256: res.sha256, size: res.size, mtime_ns: res.mtime_ns, path: res.path };
    state.lastNotifiedStatSha = res.sha256;
    hideConflict();
    el.viewerMeta.textContent = formatSize(res.size);
    state.saving = false;
    updateDirtyState();
    try {
      const st = await api("GET", `/api/projects/${state.selectedProject.id}/file/stat?path=${encodeURIComponent(state.fileInfo.path)}`);
      state.lastStat = st;
      if (st && st.sha256) {
        state.fileInfo.sha256 = st.sha256;
        state.lastNotifiedStatSha = st.sha256;
      }
    } catch {}
  } catch (error) {
    state.saving = false;
    updateDirtyState();
    if (error instanceof ApiError && error.status === 409 && error.code === "file_identity_changed") {
      showConflict("identity", error.message || "The file identity changed on disk.");
      return;
    }
    showError(error);
  }
}

async function reloadCurrentFile(discard) {
  if (!state.fileInfo || !state.selectedProject) return;
  if (discard && state.dirty && !window.confirm("Reload from disk will discard your unsaved changes. Continue?")) {
    return;
  }
  hideConflict();
  try {
    const path = state.fileInfo.path;
    const project = state.selectedProject;
    state.pollToken += 1;
    const token = state.pollToken;
    let stat = null;
    try {
      stat = await api("GET", `/api/projects/${project.id}/file/stat?path=${encodeURIComponent(path)}`);
    } catch {}
    const data = await api("GET", `/api/projects/${project.id}/file?path=${encodeURIComponent(path)}`);
    if (token !== state.pollToken) return;
    if (!state.fileInfo || state.currentFile !== path) return;
    state.fileInfo.content = data.content;
    state.fileInfo.loadedContent = data.content;
    if (state.activeDocument) { state.activeDocument.content = data.content || ""; state.activeDocument.dirty = false; }
    state.fileInfo.sha256 = stat && stat.sha256 ? stat.sha256 : null;
    state.lastStat = stat;
    state.lastNotifiedStatSha = stat && stat.sha256 ? stat.sha256 : null;
    if (state.editor && state.editorAvailable) {
      state.saving = true;
      state.editor.setValue(data.content || "");
      state.saving = false;
    } else {
      el.fileContent.textContent = data.content || "";
    }
    state.dirty = false;
    renderDocumentTabs();
    el.viewerMeta.textContent = formatSize(data.size);
    updateDirtyState();
  } catch (error) {
    showError(error);
  }
}

if (el.saveButton) {
  el.saveButton.addEventListener("click", () => void doSave());
}
if (el.conflictReload) {
  el.conflictReload.addEventListener("click", () => { hideConflict(); void reloadCurrentFile(true); });
}
if (el.conflictOverwrite) {
  el.conflictOverwrite.addEventListener("click", () => { hideConflict(); void overwriteCurrentFile(); });
}
if (el.conflictCancel) {
  el.conflictCancel.addEventListener("click", () => hideConflict());
}

function moveActiveDocument(delta) {
  const current = state.openFiles.indexOf(state.activeDocument);
  const next = current + delta;
  if (current < 0 || next < 0 || next >= state.openFiles.length) return;
  const [doc] = state.openFiles.splice(current, 1);
  state.openFiles.splice(next, 0, doc);
  renderDocumentTabs();
  document.querySelectorAll("#editor-tab-list .editor-tab-activate")[next]?.focus();
}

document.addEventListener("keydown", (event) => {
  if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === "s") {
    if (!state.activeDocument || !state.dirty || state.saving) return;
    event.preventDefault();
    void doSave();
    return;
  }
  if (key === "w" && state.activeDocument) {
    event.preventDefault();
    closeDocument(state.activeDocument);
    return;
  }
  if (key === "tab" && state.openFiles.length > 1) {
    event.preventDefault();
    const current = state.openFiles.indexOf(state.activeDocument);
    const delta = event.shiftKey ? -1 : 1;
    const next = (current + delta + state.openFiles.length) % state.openFiles.length;
    activateDocument(state.openFiles[next]);
    return;
  }
  if ((key === "arrowleft" || key === "arrowright") && event.shiftKey && state.activeDocument) {
    event.preventDefault();
    moveActiveDocument(key === "arrowleft" ? -1 : 1);
  }
});

function initWorkspaceViewSwitcher() {
  const tabs = Array.from(document.querySelectorAll("[data-workspace-view]"));
  if (!tabs.length || !el.appView) return;
  const allowed = new Set(["explorer", "tasks", "history"]);
  function activate(view) {
    if (!allowed.has(view)) return;
    el.appView.dataset.workspaceView = view;
    for (const tab of tabs) {
      const active = tab.dataset.workspaceView === view;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
      tab.tabIndex = active ? 0 : -1;
    }
  }
  for (const tab of tabs) {
    tab.addEventListener("click", () => activate(tab.dataset.workspaceView));
    tab.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const current = tabs.indexOf(tab);
      const delta = event.key === "ArrowRight" ? 1 : -1;
      const next = tabs[(current + delta + tabs.length) % tabs.length];
      activate(next.dataset.workspaceView);
      next.focus();
    });
  }
  activate("explorer");
}

initWorkspaceViewSwitcher();
void boot();

async function boot() {
  setStatus("Checking session", "idle");
  try {
    const status = await request("GET", "/api/auth/status");
    if (status.authenticated) {
      await loadBootstrap();
    } else {
      showLogin();
    }
  } catch (error) {
    showError(error);
    showLogin();
  }
}


let _pollInterval = null;
let _pollVisHandler = null;
let _pollFocusHandler = null;

function startPolling() {
  stopPolling();
  _pollVisHandler = function() {
    if (!document.hidden) {
      void pollStat();
    }
  };
  _pollFocusHandler = function() {
    if (!document.hidden) {
      void pollStat();
    }
  };
  try { document.addEventListener("visibilitychange", _pollVisHandler); } catch {}
  try { window.addEventListener("focus", _pollFocusHandler); } catch {}
  _pollInterval = window.setInterval(function() { void pollStat(); }, 5000);
}

function stopPolling() {
  if (_pollInterval) {
    try { window.clearInterval(_pollInterval); } catch {}
    _pollInterval = null;
  }
  if (_pollVisHandler) {
    try { document.removeEventListener("visibilitychange", _pollVisHandler); } catch {}
    _pollVisHandler = null;
  }
  if (_pollFocusHandler) {
    try { window.removeEventListener("focus", _pollFocusHandler); } catch {}
    _pollFocusHandler = null;
  }
}

async function pollStat() {
  if (typeof document !== "undefined" && document.hidden) return;
  if (!state.fileInfo || !state.selectedProject || !state.currentFile) return;
  if (state.pollInFlight) return;
  const projectId = state.selectedProject.id;
  const filePath = state.currentFile;
  const token = state.pollToken;
  state.pollInFlight = true;
  try {
    const st = await api("GET", "/api/projects/" + projectId + "/file/stat?path=" + encodeURIComponent(filePath));
    if (token !== state.pollToken) return;
    if (!state.fileInfo || state.currentFile !== filePath) return;
    if (!st || !st.sha256) {
      state.lastStat = st;
      return;
    }
    var lastSha = null;
    if (state.lastStat && state.lastStat.sha256) lastSha = state.lastStat.sha256;
    else if (state.fileInfo.sha256) lastSha = state.fileInfo.sha256;
    if (!lastSha) {
      state.lastStat = st;
      if (st.sha256) {
        state.fileInfo.sha256 = st.sha256;
        state.lastNotifiedStatSha = st.sha256;
      }
      return;
    }
    if (lastSha !== st.sha256) {
      if (state.lastNotifiedStatSha === st.sha256) {
        state.lastStat = st;
        if (st.sha256) state.fileInfo.sha256 = st.sha256;
        return;
      }
      if (state.dirty) {
        state.lastStat = st;
        if (st.sha256) state.fileInfo.sha256 = st.sha256;
        state.lastNotifiedStatSha = st.sha256;
        showError(new ApiError(409, "file_conflict", "File changed on disk. Save may conflict."));
      } else {
        state.lastStat = st;
        if (st.sha256) state.fileInfo.sha256 = st.sha256;
        state.lastNotifiedStatSha = st.sha256;
        if (typeof window !== "undefined" && window.confirm && window.confirm("File changed on disk. Reload from disk?")) {
          await reloadCurrentFile(false);
        }
      }
      return;
    }
    state.lastStat = st;
    if (st.sha256) {
      state.fileInfo.sha256 = st.sha256;
    }
  } catch (e) {
    // ignore
  } finally {
    state.pollInFlight = false;
  }
}
