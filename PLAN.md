# AI Coding Platform — Implementation Plan

**Status:** Implementation in progress; milestone gates remain enforced  
**Repository:** `lolrender/ai-coding-platform` (private GitHub repository)  
**Target:** Local-first, lightweight, dark-themed web platform for AI-assisted coding  
**Primary hardware:** Arch Linux XFCE Chromebook, Intel Celeron N4020, approximately 4 GB RAM  
**Latest merged application-code commit:** `e43e849fc1e9621cb047e5195cde26be6e7d0c88`

### Current delivery snapshot (2026-11-29)

- **M1 — Secure local foundation:** implemented. The repository includes loopback HTTP/session security, project registration and browsing, bounded file operations, SQLite persistence, SSE, and regression coverage.
- **Editor and Git inspection:** implemented. Supported text files can be edited with conflict-aware saving; Git status, history, and diff use the controlled inspection layer.
- **M2.4B — Workspace HTTP lifecycle:** implemented. The authenticated API exposes per-run workspace creation, inspection, review, selected apply, recovery inspection/finalization, and discard. Filesystem and recovery safeguards remain in `WorkspaceService`.
- **M2.5 — Task planning/history UI:** implemented. The UI can create task records, append context/progress notes, and inspect activity, run records, and approval history. The API persists run records; supervised provider launch is a later gated integration.
- **M2.6A/B and M2.7 — Git checkpoints and guarded restore:** implementation is merged. Checkpoint creation, immutable storage, preview-bound delta restore, explicit per-path conflict approval, mandatory verified recovery checkpoints, and interrupted-restore reporting are available. The final Python 3.14 CI run passed all 423 tests. Manual acceptance on the target Chromebook remains to be performed.
- **M3 — OpenCode protocol foundation:** M3.1–M3.3 are implemented and merged. The repository has a loopback-only HTTP/SSE client, health/version checks, session operations, agent permission inspection, registered tool-ID discovery, explicit per-prompt tool maps, MCP connection checks, and bounded event normalization with fixture coverage.
- **M3.4A–D and M3.5 session-adapter foundation:** supervised OpenCode lifecycle, independent crash guardian, Bubblewrap filesystem and network isolation, private Unix-socket API bridge, credential-free child environment, mandatory systemd cgroup resource limits, inherited rlimits, guardian wall-clock limit, and a pinned provider-neutral session adapter are merged. Outbound network is deliberately blocked; a separately reviewed provider egress/credential broker is required before live provider use.
- **Completed:** M3.5A — connect one-time provider permission decisions to the session adapter. The adapter accepts only session-bound, one-time approval or rejection replies.
- **Completed:** M3.5B-1 — make provider-session attachment and the run's starting-to-planning transition one atomic database operation.
- **Completed:** M3.5B-2 — add a session-bound MCP Streamable HTTP server over a private Unix socket, exposing only read-only workspace listing and UTF-8 file reading.
- **Completed:** M3.5B-3A — add and test a fixed-destination TCP-to-Unix proxy that binds only to 127.0.0.1 and forwards to one private per-run MCP socket.
- **Completed:** M3.5B-3B — optionally start the per-run read-only MCP server from an explicit `ProjectFiles` instance and launch its fixed-destination proxy inside the existing Bubblewrap network namespace. The end-to-end namespace test proves MCP initialize/list/read through the proxy while host TCP listeners remain unreachable.
- **Current increment:** M3.5B-3C — generate a private per-run OpenCode v1.19.4 config for the read-only MCP server, using the namespace-local Streamable HTTP endpoint and bearer header. The config is outside the project workspace, mode 0600 in a mode-0700 runtime directory, and selected with `OPENCODE_CONFIG`; the bearer token is never added to the child environment. Verify the exact pinned v1 schema and startup behavior without enabling prompt submission or provider egress. Real provider execution remains **NO-GO**.
- **M4–M7:** not started. PTY terminal, additional providers, and cross-engine failover remain later milestones.

The GitHub Actions workflow checks Python 3.14 compilation, browser-module syntax, and the full standard-library unittest suite. `AGENTS.md` is the concise, current guide for coding-agent sessions; this plan remains the formal milestone and safety contract.

**Revision note (2026-10-25):** This revision keeps the architecture and goals, while tightening delivery and safety boundaries:

- The first usable release is limited to a reliable OpenCode integration. Codex, Claude, and automatic cross-engine failover are later milestones.
- No engine or account integration is claimed as supported until its official documentation, installed protocol behavior, and usage terms have been verified for the intended auth mode.
- Checkpoint restore is a guarded operation that preserves the working tree and index, lists affected files, and requires explicit approval before overwriting anything.
- CodeMirror and xterm.js are pinned, vendored browser assets with license notices, not Python runtime dependencies. Terminal initialization failure must not disable the editor.
- Milestone acceptance criteria are concrete and testable, and each milestone must pass before the next begins. M1 remains loopback-only and has no agent execution.

---

## 1. Objective

Build a local-first AI coding platform inspired by OpenCode, with:

- Project and file browsing
- Source editor with save and conflict detection
- Optional integrated terminal panel (secondary to the browser-based editor and AI workspace)
- Git status, diff, history, checkpoints, and guarded rollback
- Persistent tasks, runs, approvals, and event history
- A normalized adapter interface that can support multiple coding engines over time
- Account-based authentication through official provider mechanisms
- Automatic cross-engine failover as a later, explicitly gated milestone
- A polished, lightweight, dark-first interface suitable for 4 GB RAM
- No Electron, Node runtime, Python package installation, or background cloud service

The first usable release is deliberately limited to one local user, one active agent per project, and a reliable OpenCode integration. Codex, Claude, and automatic cross-engine failover are later milestones. No second engine will be described as supported until its official documentation, protocol behavior, and usage terms have been verified for the intended authentication mode.

---

## 2. Goals

### Product goals

- Make AI coding feel like a complete, browser-first local workspace rather than a terminal application or a chat window.
- Make the browser UI the primary product surface: a dashboard, project browser, editor, AI task/chat workspace, visual approvals, and graphical Git/checkpoint views.
- Keep the integrated terminal optional and secondary. It must open as a collapsible/lazy-loaded panel and must never be required for normal project, task, agent, approval, or Git workflows.
- Keep project files, task state, approvals, and Git activity visible in one cohesive website-style interface; terminal sessions are an optional secondary tool.
- Preserve work across failures through checkpoints and explicit handoff; cross-engine failover is a later milestone.
- Use provider-native authentication whenever possible.
- Support both personal local use and a later distributable product without rewriting the auth model.
- Remain responsive on low-end hardware.
- Prefer transparent behavior and explicit approvals for destructive actions.

### Engineering goals

- Use only the Python 3.14 standard library at runtime.
- Use a build-free browser frontend.
- Keep adapter-specific logic isolated behind a stable interface.
- Persist task and event state so restarts, and later engine switches, do not erase context.
- Keep secrets out of the database, logs, prompts, and browser.
- Make security boundaries testable.
- Pin engine versions and detect protocol drift explicitly.

### Non-goals for the MVP

- Multi-user or team collaboration
- Remote access over the network
- Cloud synchronization
- Mobile application
- Bundled model runtime or local inference
- Electron desktop shell
- Automated browser UI scraping of provider websites
- Google Antigravity/Gemini integration
- Reimplementing provider billing, quotas, or OAuth token storage
- Guaranteeing perfect context transfer between different providers
- Installing Node, Go, pip, or a frontend build toolchain

---

## 3. Verified Environment and Constraints

### Verified runtime

- Python 3.14.8
- Git 2.56.0
- SQLite available through Python
- `sqlite3` CLI available
- Linux with Bash

### Missing tools and runtimes

- Go
- Node
- npm
- pip3
- esbuild
- Bun
- Deno
- ripgrep (`rg`)
- `agy`
- `gemini`

### Local engine and authentication constraints

- OpenCode v1.19.4 is installed locally. Runtime code must resolve the executable from an explicit setting or the user's PATH and verify its version before use.
- Do not hard-code per-user executable paths or record provider-authentication status in tracked documentation.
- Provider authentication remains user-managed. Before any live use, verify the selected provider's applicable terms and eligibility requirements. Never inspect, copy, or log credential contents.
- Other coding engines remain outside the first-release scope until their own verification milestones pass.

No prompts were sent and no credential files were inspected during research.

### Hardware constraints

- 3.7 GiB total memory
- 1 GiB swap
- Intel Celeron N4020
- Design target: idle server should stay well under 120 MB, with at most one active coding engine and one active terminal workload at a time

### Constraints arising from the environment

- A Node/Go/Electron stack would require installing missing toolchains and using more memory.
- A Python standard-library backend is the fastest and lightest path.
- A frontend build pipeline is undesirable; browser assets should be vendored and served as static files.
- Search cannot rely on `rg`; it must use `git grep` when available and a bounded Python fallback otherwise.
- File watching cannot rely on a third-party inotify library; low-frequency polling is acceptable for one project at a time.
- Codex app-server is experimental and must be version-pinned and feature-detected.
- OpenCode v2 exists, but the installed v1.19.4 API is the target.

---

## 4. Research Findings and Implications

**Support-verification rule:** The findings below describe documented interfaces and feasibility, not a claim that the platform supports every engine. Codex and Claude remain later integration candidates until their official documentation, installed protocol behavior, and usage terms have been verified for the intended auth mode and accepted in their milestone. Only OpenCode is in scope for the first usable release.

### 4.1 OpenCode

Verified from official documentation:

- `opencode serve` runs a headless HTTP server exposing an OpenAPI 3.1 specification.
- Default host is `127.0.0.1`; default port is `4096`.
- `OPENCODE_SERVER_PASSWORD` enables HTTP basic auth; `OPENCODE_SERVER_USERNAME` overrides the default username.
- The server exposes health, global event SSE, project, path/VCS, config, provider/auth, session, message, command, file, agent, auth, and event APIs.
- Session APIs include create, list, status, abort, diff, revert, fork, summarize, and permission responses.
- Message APIs include synchronous and asynchronous prompt submission.
- File APIs cover listing, reading, finding text, finding files, symbols, and tracked-file status.
- SSE is available at `/event`; the first event is `server.connected`.
- OpenCode v2 is now available, so the installed v1.19.4 server API must be pinned and version-checked.

Implications:

- OpenCode is the only engine in scope for the first usable release; its local server API is the pinned integration target. Provider authentication availability is not assumed.
- The platform can use OpenCode's server instead of driving its TUI.
- Permission prompts and diffs can be integrated without scraping.
- A version check and adapter capability detection are required before using endpoints.
- Before any live smoke test, recheck the exact installed version's official docs, protocol behavior, provider terms, and eligibility requirements; support is claimed only after M3 acceptance.

### 4.2 Codex app-server

Verified from official documentation and CLI help:

- `codex app-server` is the rich-client interface used by Codex integrations.
- It supports bidirectional JSON-RPC 2.0 messages, with the `"jsonrpc":"2.0"` header omitted on the wire.
- Default transport is `stdio://` using newline-delimited JSON.
- WebSocket and Unix-socket transports exist, but WebSocket mode is experimental and not supported for production workloads.
- Core primitives are threads, turns, and items.
- The lifecycle is `initialize`, `initialized`, `thread/start` or `thread/resume`, `turn/start`, streamed notifications, and `turn/completed`.
- Notifications include `item/agentMessage/delta`, command output deltas, file-change updates, tool progress, and turn status.
- `turn/interrupt` cancels an in-flight turn.
- `thread/resume` resumes an existing thread.
- The server can request command and file-change approvals with explicit decisions:
  - Command execution: `accept`, `acceptForSession`, `decline`, `cancel`, `acceptWithExecpolicyAmendment`.
  - File changes: `accept`, `acceptForSession`, `decline`, `cancel`.
- Approval requests include `threadId` and `turnId`; clients respond and the server emits `serverRequest/resolved`.
- Sandbox policy supports `readOnly` and `workspaceWrite`, including writable roots and network access control.
- `codex app-server generate-ts` and `generate-json-schema` produce artifacts matching the installed version.
- The app-server command and WebSocket transport are explicitly experimental and are not supported for production workloads.

Sign in with ChatGPT / SIWC Codex app-server findings:

- The official SIWC path requires the host app to obtain its own OAuth access token authorized for ChatGPT plan usage.
- The app passes the access token to the app-server child process through an environment variable.
- The provider is configured with `model_provider="openai_chatgpt_plan"`, a Responses base URL, and `wire_api="responses"`.
- The app must include a stable `clientInfo.name`, title, and version during `initialize`.
- Requests must set `store: false` and `stream: true`.
- The app must manage token renewal, restart app-server with the renewed token, and resume the saved thread.
- The OAuth result must include `chatgpt.tokens.use.direct`; otherwise ChatGPT plan usage must be treated as disabled.
- Error handling includes `subscription_sharing_user_not_eligible`, `subscription_sharing_usage_limit_exceeded`, `subscription_sharing_usage_unavailable`, `subscription_sharing_unsupported_capability`, `subscription_sharing_route_not_supported`, `subscription_sharing_invalid_user`, and related refresh errors.
- This is a partner/preview integration path, not a local-login shortcut. It requires client registration and deployment coordination.

Implications:

- Codex is a later candidate, not part of the first usable release. If pursued, use app-server over stdio.
- Do not claim Codex support until official docs, the installed protocol, and usage terms are verified for personal and distribution modes.
- For personal local use, rely on the installed Codex CLI login rather than implementing SIWC OAuth.
- For later distribution, support API-key auth or an approved SIWC client; do not silently reuse local subscription credentials.
- Pin Codex 0.163.0 and generate a schema snapshot during development.
- Feature-detect app-server methods and fail clearly if the installed version is incompatible.
- Do not use WebSocket transport for the first Codex integration.
- Do not use screen scraping or the non-interactive `codex exec` mode as the primary integration.

### 4.3 Claude Code

Verified from official documentation:

- `claude -p` runs non-interactively.
- `--output-format stream-json --verbose --include-partial-messages` emits NDJSON events, including text deltas and a final result.
- `--resume <session_id>` continues a prior session.
- `--permission-prompt-tool` allows an MCP tool to mediate permission requests.
- `--permission-prompts none` denies prompts when no human is available.
- `--allowedTools` pre-approves specific tools.
- `--bare` skips host discovery and is recommended for scripted/SDK calls, but it does not use subscription OAuth; it requires `ANTHROPIC_API_KEY` or another billing path.
- `--permission-mode` supports modes such as `auto`, `dontAsk`, and `acceptEdits`.
- Stream events include session initialization, API retries, permission denials, tool calls, and final result metadata.
- Official guidance restricts third-party products from offering claude.ai login or subscription rate limits without approval.
- The Agent SDK and Claude Code CLI share the same agent loop, but programmatic embedding has policy constraints.

Implications:

- Claude is a later candidate, not part of the first usable release. Do not claim support until official docs and usage terms are verified for the intended auth mode.
- Personal local use can use the normal Claude CLI login.
- A distributable product should use `ANTHROPIC_API_KEY` or another approved provider path, not consumer subscription OAuth.
- Do not use `--bare` with a personal subscription login.
- Interactive permission handling requires an MCP permission bridge that asks the platform and waits for a decision.
- If the bridge is unavailable, offer a clearly labeled restricted mode rather than silently auto-approving.
- Never use `--dangerously-skip-permissions` as a convenience path.

### 4.4 Google Antigravity / Gemini

Verified from official documentation:

- Gemini CLI is transitioning to Antigravity CLI.
- `agy -p` supports headless mode with `text`, `json`, and `stream-json` output.
- `--input-format stream-json` supports continuous multi-turn sessions over stdin.
- Headless mode uses cached credentials and requires an interactive login first.
- Permissions in headless mode are policy-driven; tools that need unavailable approval are soft-denied while the run continues.
- `--dangerously-skip-permissions` auto-approves all tools and is explicitly risky.
- Antigravity documentation states that wrapping `agy` inside third-party coding agents or applications is not supported under consumer plans.

Implications:

- Exclude Google/Antigravity from the MVP.
- Do not build a `agy` adapter that conflicts with consumer-plan support guidance.
- A future direct Gemini API adapter is acceptable, separate from Antigravity CLI wrapping.
- Gemini CLI should not be targeted because it is legacy.

---

## 5. Locked Decisions

1. **Backend:** Python 3.14 standard library only.
2. **Frontend:** Vanilla HTML/CSS/ES modules, no build step.
3. **Editor:** Vendored, pinned CodeMirror 5 browser asset with license notice; not a Python runtime dependency.
4. **Terminal:** Optional, collapsible, lazily loaded xterm.js browser panel with a Python PTY backend; not a Python runtime dependency. Normal workflows must not require terminal interaction.
5. **Database:** SQLite in WAL mode.
6. **Transport:** HTTP JSON plus Server-Sent Events; terminal input over POST.
7. **First usable release engine:** OpenCode 1.19.4 only.
8. **Later engine candidate:** Codex app-server, pinned and experimental; not supported or claimed until verification.
9. **Later engine candidate:** Claude Code CLI; not supported or claimed until verification.
10. **Google:** Excluded from MVP.
11. **Product path:** Personal local first, with distribution-ready auth boundaries.
12. **Execution model:** One active agent per project; no concurrent agent writers.
13. **Security posture:** Loopback-only, explicit approvals, no blanket bypass.
14. **Checkpointing:** Hidden Git refs; preserve the user's index and unrelated working-tree changes; guarded restore with explicit approval.
15. **Failover:** Later milestone; supervised, checkpointed, visible, and limited.
16. **Milestone gates:** Each milestone must pass its acceptance tests before the next begins; M1 has no agent execution.

---

## 6. System Architecture

### 6.1 High-level diagram

```text
Browser
  ├── Vanilla ES modules
  ├── CodeMirror 5 editor
  ├── xterm.js terminal
  └── SSE + fetch
        │
        ▼
Python standard-library server
  ├── HTTP router, static files, SSE
  ├── Authentication and CSRF checks
  ├── Project/file service
  ├── Git service
  ├── PTY manager
  ├── Task/run coordinator
  ├── Approval manager
  ├── Fallback coordinator (later; not in first release)
  ├── Event bus and persistence
  └── Adapter manager
        ├── OpenCode adapter (first usable release)
        ├── Codex app-server adapter (later; verification-gated)
        └── Claude CLI adapter (later; verification-gated)
```

### 6.2 Runtime model

- Use `http.server.ThreadingHTTPServer` for the local API and static file serving.
- Use one SQLite connection per thread or a short-lived connection per operation.
- Enable WAL mode, foreign keys, and a busy timeout.
- Run each adapter in its own child process or process group.
- Use bounded queues for adapter output to prevent unbounded memory growth.
- Use background reader threads for adapter stdout/stderr and PTY output.
- Use SSE for server-to-browser streams.
- Use POST requests for browser-to-server actions, including terminal keystrokes.
- Use a single server lock file to prevent multiple platform instances from managing the same data directory.
- Persist enough process metadata to detect and clean up orphans after a restart.

### 6.3 Suggested repository layout

```text
ai_platform/
  __init__.py
  __main__.py
  config.py
  db.py
  security.py
  http_server.py
  router.py
  sse.py
  events.py
  projects.py
  files.py
  search.py
  git_service.py
  terminal.py
  approvals.py
  auth_status.py
  runner.py
  fallback.py               # later failover milestone
  checkpoints.py
  adapters/
    __init__.py
    base.py
    opencode.py
    codex.py                # later milestone
    claude.py               # later milestone
web/
  index.html
  app.js
  router.js
  api.js
  state.js
  components/
    project-sidebar.js
    file-tree.js
    editor.js
    diff-view.js
    task-timeline.js
    approval-card.js
    terminal.js
    status-bar.js
    settings.js
  styles/
    base.css
    layout.css
    theme-dark.css
    theme-light.css
  vendor/
    MANIFEST.json
    codemirror/
    xterm/
docs/
  capability-matrix.md
tests/
  test_security.py
  test_paths.py
  test_db.py
  test_events.py
  test_git.py
  test_checkpoints.py
  test_editor.py
  test_terminal.py
  test_ui_assets.py
  test_opencode.py
  test_runner.py
  test_fallback.py          # later milestone
  test_codex.py             # later milestone
  test_claude.py            # later milestone
  adapters/
    test_opencode_fixtures.py
    test_codex_fixtures.py  # later milestone
    test_claude_fixtures.py # later milestone
  fixtures/
    opencode/
    codex/                  # later milestone
    claude/                 # later milestone
```

No `pyproject.toml` is required for the MVP. Run with `python3 -m ai_platform`.

### 6.4 Backend modules

**`config.py`**

- Application data directory
- Project registry path
- Server host and port
- Startup token
- Optional environment-based API keys
- Adapter version pins
- Feature flags
- Log level

**`db.py`**

- SQLite connection management
- Schema creation
- Migration runner
- Transaction helpers
- WAL and busy-timeout configuration

**`security.py`**

- Startup token generation
- Cookie and CSRF token handling
- Origin and Host validation
- Constant-time comparisons
- Path canonicalization helpers
- Secret redaction helpers

**`http_server.py` / `router.py`**

- HTTP routing
- JSON request/response helpers
- Static asset serving
- Request size limits
- Error envelope formatting
- SSE connection handling
- Range/read limits for large files

**`sse.py` / `events.py`**

- Append-only event persistence
- Per-run sequence numbers
- Event fan-out to connected browsers
- Replay using `Last-Event-ID`
- Heartbeats
- Bounded in-memory history
- Redaction before logging or persistence

**`projects.py`**

- Add, open, list, and remove projects
- Canonical path validation
- Project metadata
- Project-level lock
- Last-opened tracking
- Project settings

**`files.py`**

- Lazy directory listing
- File reading with size and binary checks
- Safe file writing with optimistic concurrency
- Content hashing
- Symlink rejection or resolution checks
- Ignore rules for `.git`, caches, and generated directories

**`search.py`**

- `git grep` fast path for Git repositories
- Bounded Python `os.walk` fallback
- Binary-file skipping
- Result limits and cancellation support
- No shell interpolation of user search text

**`git_service.py`**

- Repository detection
- Status, branch, log, and diff
- Staged/unstaged/untracked reporting
- Diff parsing for UI
- Checkpoint creation and guarded restore
- Conflict detection, including unrelated user changes in affected files
- Safe invocation of Git with `subprocess` argument lists

**`checkpoints.py`**

- Snapshot tracked and untracked files without changing the user's index or working tree
- Use a temporary Git index, `git write-tree`, and `git commit-tree`
- Store snapshots under hidden refs such as `refs/ai-platform/checkpoints/...`
- Record base commit, task, label, timestamp, file count, and snapshot manifest
- Handle repositories with no commits and non-Git projects separately

**Restore safety requirements**

- Restore by materializing files, never by `git reset --hard`, destructive `git checkout`, or index-mutating commands.
- Create a pre-restore checkpoint before any file is changed.
- List every affected file and show the exact diff before asking for approval.
- Detect staged, unstaged, untracked, deleted, and unrelated user modifications.
- Never silently overwrite unrelated user changes. Preserve or skip them unless the user explicitly marks each path for overwrite.
- Preserve the user's index exactly; never stage, unstage, or reset it as part of restore.
- Use temporary files plus atomic rename per file; report partial failure and keep the pre-restore checkpoint as the recovery point.
- Verify restored content after writing and record the result in the task event history.
- Test the full restore matrix: staged, unstaged, untracked, modified, deleted, binary, and no-commit repositories.

**`terminal.py`**

- PTY creation using `pty`/`os.forkpty`
- Per-session process group
- Output ring buffer
- Input and resize handling
- Scrollback limits
- Idle timeout and explicit close
- Cleanup on server shutdown
- Clear warning that terminal commands run with the user's privileges

**`approvals.py`**

- Unified approval types: command, file change, network, permissions, MCP/user input
- Risk classification
- Once/turn/session scope
- Default deny on timeout
- Persistence and replay
- Adapter-specific response mapping
- No automatic approval for destructive or filesystem-wide actions

**`auth_status.py`**

- Invoke official CLI status commands
- Parse only non-secret status output
- Show installed/version/auth/model information
- Never read auth token files
- Provide login guidance and commands
- Optionally launch an official login command in a controlled terminal session

**`runner.py`**

- Task lifecycle
- Run lifecycle
- Adapter selection
- Project locking
- Event normalization
- Cancellation
- Checkpoint triggers
- Crash recovery
- Usage and error reporting

**`fallback.py`**

- Failover policy
- Eligibility checks
- Handoff generation
- Switch limits and cooldowns
- User-visible decision log
- Prevention of duplicate writers

**`adapters/base.py`**

- Common adapter protocol
- Capability declaration
- Installed/version/auth detection
- Start, resume, cancel, approve
- Event emission contract
- Cleanup contract

### 6.5 Frontend architecture

The frontend uses ES modules and no bundler.

Major components:

- **Project sidebar:** project switcher, add/open project, recent projects.
- **File tree:** lazy directories, search, Git status decorations.
- **Editor:** vendored CodeMirror 5, syntax modes, save, conflict warning, unsaved-change state.
- **Diff viewer:** unified or side-by-side diff, file navigation, checkpoint comparison.
- **Task timeline:** user messages, agent text, tool calls, commands, file changes, errors, usage.
- **Approval cards:** command preview, cwd, risk label, diff summary, once/turn/session choices.
- **Terminal:** optional panel with xterm.js tabs, resizing, clear, kill, and reconnect; loaded only when opened and kept secondary to the editor and AI workspace.
- **Status bar:** engine, model, auth state, run status, checkpoint, usage, fallback.
- **Settings:** engine order, fallback policy, theme, approval defaults, version pins.

UI requirements:

- Dark theme by default; optional light theme.
- Keyboard-accessible controls.
- Visible focus states.
- No emoji-based iconography unless explicitly requested.
- Inline SVG icons.
- Responsive layout for a Chromebook-sized display.
- Lazy-load large assets and file contents.
- Preserve task and run state across page reloads.
- Show explicit “unknown usage” when an engine does not expose usage.
- Never hide provider errors behind generic messages.

**Vendored browser assets**

- CodeMirror 5 and xterm.js are third-party browser assets, not Python runtime dependencies. They are committed under `web/vendor/` and served locally; no CDN is used.
- Pin exact versions and record source, version, SHA-256, and license in `web/vendor/MANIFEST.json`.
- Include upstream license and notice files.
- Vendor only the required editor modes, addons, and terminal components.
- Test offline loading and verify the page works without network access.
- Lazy-load terminal assets only when the terminal is opened.
- Isolate failures: if xterm.js or terminal initialization fails, show a clear error and keep the editor, file tree, Git views, and task timeline usable.
- Measure editor and terminal memory separately on the 4 GB target; unload inactive terminal instances.

### 6.6 SQLite schema

**`projects`**

- `id`
- `name`
- `path`
- `created_at`
- `last_opened_at`
- `settings_json`

**`tasks`**

- `id`
- `project_id`
- `title`
- `objective`
- `acceptance_criteria`
- `status`
- `active_run_id`
- `parent_task_id`
- `created_at`
- `updated_at`

**`runs`**

- `id`
- `task_id`
- `adapter`
- `model`
- `status`
- `started_at`
- `ended_at`
- `exit_code`
- `error_code`
- `error_message`
- `handoff_json`
- `usage_json`

**`events`**

- `id`
- `run_id`
- `seq`
- `type`
- `payload_json`
- `created_at`

Index on `(run_id, seq)` and `created_at`.

**`approvals`**

- `id`
- `run_id`
- `kind`
- `payload_json`
- `decision`
- `scope`
- `created_at`
- `resolved_at`

**`checkpoints`**

- `id`
- `project_id`
- `task_id`
- `ref`
- `commit_sha`
- `base_sha`
- `label`
- `manifest_json`
- `created_at`

**`provider_sessions`**

- `id`
- `adapter`
- `task_id`
- `provider_session_id`
- `cwd`
- `created_at`

**`terminal_sessions`**

- `id`
- `project_id`
- `pid`
- `status`
- `created_at`
- `ended_at`

**`settings`**

- `key`
- `value_json`
- `updated_at`

### 6.7 Task and run states

Task states:

- `draft`
- `queued`
- `running`
- `awaiting_approval`
- `paused`
- `completed`
- `failed`
- `cancelled`

Run states:

- `starting`
- `running`
- `awaiting_approval`
- `cancelling`
- `completed`
- `failed`
- `cancelled`
- `interrupted`

Rules:

- A task can have only one active run.
- A project can have only one active agent run.
- A new run cannot start until the previous adapter process has exited.
- A run marked `running` at server startup is treated as interrupted.
- Orphan process groups are terminated during recovery.

### 6.8 Normalized event model

Required event types:

- `run.started`
- `run.status`
- `text.delta`
- `text.completed`
- `tool.started`
- `tool.completed`
- `command.started`
- `command.output`
- `command.completed`
- `file.changed`
- `diff.updated`
- `approval.requested`
- `approval.resolved`
- `usage.reported`
- `auth.required`
- `fallback.started`
- `fallback.completed`
- `run.completed`
- `run.failed`
- `run.cancelled`

Event payloads must include enough metadata for replay and UI rendering without adapter-specific parsing.

### 6.9 Adapter interface

Each adapter must provide:

```text
capabilities() -> {
  resume, approvals, diff, usage, models,
  commandApprovals, fileApprovals, networkApprovals,
  sessionFork, imageInput
}

detect() -> {
  installed, version, auth_state, models, limitations
}

start_task(task, project, emit) -> RunHandle

continue_task(task, provider_session, emit) -> RunHandle

cancel(run) -> Result

respond_to_approval(approval, decision, scope) -> Result

get_diff(run) -> Diff | Unsupported

dispose() -> Result
```

Adapters must not:

- Store credentials
- Read provider token files
- Modify the user's global provider configuration
- Silently approve permissions
- Hide usage or auth errors
- Write outside the project workspace without an explicit approval flow

---

## 7. Engine Integrations

### 7.0 Support status and verification gate

Only OpenCode is in scope for the first usable release. The table below is a planning matrix, not a support claim.

| Engine | First usable release | Support claim |
|---|---|---|
| OpenCode | Yes | Claimed only after M3 acceptance on the pinned version |
| Codex app-server | No | Not claimed; later verification gate required |
| Claude Code | No | Not claimed; later verification gate required |
| Google/Antigravity | No | Excluded from MVP |

Before any integration is described as supported:

1. Review current official documentation for the installed CLI version.
2. Review the provider's usage terms for the intended personal and distribution auth modes.
3. Verify the actual installed protocol or API against fixtures and a disposable live smoke test where permitted.
4. Verify approval, sandbox, cancellation, resume, and error behavior.
5. Record the result and date in a provider capability matrix.
6. Obtain an explicit milestone go/no-go decision.

Never infer support from a successful command-line probe alone.

### 7.1 Authentication modes

The platform supports two conceptual modes.

**Personal local mode**

- Uses official CLI logins already present on the machine.
- Shows auth state by running official status commands.
- Does not copy, inspect, or persist access tokens.
- Is the default for the MVP.
- May rely on provider subscription entitlements as permitted by the provider's own client.

**Portable/distribution mode**

- Uses environment-provided API keys or a dedicated secret store.
- Does not depend on a user's local subscription login.
- Uses provider-approved OAuth only after registration and approval.
- Keeps provider-specific policy constraints explicit.
- Is feature-flagged and can be enabled later without changing the adapter interface.

### 7.2 OpenCode adapter

**Status:** Only engine in the first usable release. Support is claimed only after M3 acceptance on the pinned version.

**Process model**

- Spawn `opencode serve --hostname 127.0.0.1 --port <configured-port>` with the project as the working directory.
- Set `OPENCODE_SERVER_PASSWORD` to a high-entropy per-session value.
- Set `OPENCODE_SERVER_USERNAME` if needed.
- Health-check `GET /global/health`.
- Reuse one server process per project session where practical.
- Terminate the process group on shutdown.

**Integration**

- List providers and models through `/provider` and `/config/providers`.
- Check auth state through official CLI status or provider APIs without exposing tokens.
- Create a session through `POST /session`.
- Send prompts asynchronously through `/session/:id/prompt_async`.
- Stream events through `/global/event` or `/event`.
- Map permission requests and respond through `/session/:id/permissions/:permissionID`.
- Fetch diffs through `/session/:id/diff`.
- Abort through `/session/:id/abort`.
- Resume through the stored OpenCode session ID.
- Read files and search through the platform's own services or OpenCode APIs where appropriate.

**Compatibility**

- Require OpenCode 1.19.x for the first release.
- Probe `/global/health` for the version.
- Disable or warn if the server version is outside the tested range.
- Do not auto-upgrade to OpenCode v2.
- Treat provider OAuth and model availability as runtime capabilities.

**Limitations**

- OpenCode may spawn its own background processes.
- Provider errors vary by underlying model provider.
- Usage reporting may be partial.
- Permission semantics must be verified against the installed version's OpenAPI spec.

### 7.3 Codex adapter

**Status:** Later candidate; not part of the first usable release and not supported until the verification gate in §7.0 is complete.

**Verification gate before implementation**

- Confirm current app-server documentation, schema, and usage terms for the intended auth mode.
- Generate a schema snapshot from the installed pinned version.
- Complete a disposable live feasibility test under the provider's terms before committing to the milestone.
- Do not claim support in UI, docs, or release notes until M5 acceptance.

**Process model**

- Spawn `codex app-server --listen stdio://` in the project directory.
- Communicate using newline-delimited JSON-RPC.
- Send `initialize` with stable `clientInfo.name`, title, and version.
- Send `initialized`.
- Start with `thread/start`.
- Use `approvalPolicy: "unlessTrusted"` for interactive approval behavior.
- Use `sandbox: "workspaceWrite"` with the project as the writable root.
- Disable network access by default.
- Use `turn/start` for user requests.
- Use `turn/interrupt` for cancellation.
- Use `thread/resume` for continuation.
- Terminate the process group on shutdown.

**Streaming**

- Map `item/agentMessage/delta` to `text.delta`.
- Map command and file-change items to normalized events.
- Map `turn/completed` status to completed, failed, or interrupted.
- Preserve thread and turn IDs.

**Approvals**

- Handle `item/commandExecution/requestApproval`.
- Handle `item/fileChange/requestApproval`.
- Handle `item/permissions/requestApproval` when supported.
- Respond with only the decisions exposed by the server.
- Use `decline` rather than trying to force an unsupported decision.
- Wait for `serverRequest/resolved` and item completion.

**Protocol compatibility**

- Pin Codex 0.163.0 for the first tested Codex milestone.
- Generate a JSON Schema snapshot with `codex app-server generate-json-schema`.
- Feature-detect methods and fields.
- Fail with a clear compatibility error rather than guessing.
- Keep experimental API opt-in disabled unless a specific feature requires it.

**Authentication**

- Personal mode: rely on the installed Codex CLI login.
- Portable mode: use an API key or an approved SIWC integration.
- Do not implement SIWC OAuth silently.
- Do not reuse a local ChatGPT subscription login in a distributed product without approval.
- Do not use `codex exec --json` as the primary interactive path; it is only a diagnostic fallback.

**Limitations**

- App-server is experimental and not supported for production workloads.
- Protocol changes may occur between versions.
- ChatGPT plan usage through SIWC has specific scopes, token-refresh requirements, and eligibility errors.
- Hosted tools and some Responses features are unsupported in the SIWC path.

### 7.4 Claude adapter

**Status:** Later candidate; not part of the first usable release and not supported until the verification gate in §7.0 is complete.

**Verification gate before implementation**

- Confirm current headless/SDK documentation and third-party usage terms for personal and distribution modes.
- Verify whether the intended auth mode is permitted for this product.
- Complete a disposable live feasibility test under the provider's terms before committing to the milestone.
- Do not claim support in UI, docs, or release notes until M6 acceptance.

**Process model**

- Spawn `claude -p` per turn.
- Use `--output-format stream-json --verbose --include-partial-messages`.
- Use `--resume <session_id>` to continue.
- Use `--permission-prompt-tool` with a local MCP permission bridge for interactive approvals.
- Use `--permission-prompts none` only in explicit unattended mode.
- Prefer scoped `--allowedTools` or permission rules over broad approval.
- Never use `--dangerously-skip-permissions`.

**Permission bridge**

- Run a small local MCP server that exposes a permission-prompt tool.
- The tool forwards the request to the platform's approval manager over a loopback-only channel.
- The approval manager waits for the user, or denies on timeout.
- The bridge returns the decision to Claude.
- Tool names, inputs, cwd, and risk classification are displayed before approval.

**Authentication**

- Personal mode: use the normal Claude CLI login and do not pass `--bare`.
- Portable mode: use `ANTHROPIC_API_KEY` or another approved provider path.
- `--bare` may be used in portable mode because it deliberately avoids subscription OAuth.
- Never offer claude.ai login or subscription rate limits from a third-party product without approval.

**Streaming and errors**

- Parse `system/init`, text deltas, tool events, `system/api_retry`, permission denials, and final result metadata.
- Map `authentication_failed`, `oauth_org_not_allowed`, `billing_error`, `rate_limit`, `overloaded`, and related errors to actionable states.
- Preserve session IDs for resume.
- Display unknown usage as unknown rather than inventing values.

**Limitations**

- Process-per-turn has startup overhead.
- Background work can keep a run open.
- Permission mediation requires the MCP bridge.
- Third-party product restrictions affect distribution.

### 7.5 Google adapter

**Status:** Excluded from MVP.

- Do not wrap `agy` in a third-party application.
- Do not target Gemini CLI as a new integration.
- Leave room for a later direct Gemini API adapter using an API key.
- Do not add Google-specific code paths until explicitly approved.

---

## 8. Failover and Handoff Design

**Status:** Later milestone. Automatic cross-engine failover is not part of the first usable release and must remain disabled until at least two engines have completed their verification gates and passed independent acceptance tests. Manual handoff may be designed, but no automatic writer switch is implemented before that gate.

### 8.1 Principles

- Failover is supervised, not a blind retry.
- The user must see why a switch happened.
- No provider session is assumed to be portable.
- The workspace, not the provider conversation, is the source of truth.
- A switch must never create two active writers.
- A switch must preserve enough state for another engine to continue safely.

### 8.2 Automatic failover triggers

Allowed:

- Usage limit or quota exhaustion
- Authentication expiry
- Provider outage or transport failure
- Adapter process crash
- Repeated bounded retries exhausted

Not allowed:

- Permission denial
- Security policy rejection
- Invalid request or unsupported capability
- User cancellation
- Destructive-operation refusal
- Approval timeout
- A failure caused by a local configuration error that another engine cannot fix

### 8.3 Failover sequence

1. Detect a structured trigger from the active adapter.
2. Set the run to `cancelling`.
3. Interrupt the current turn if possible.
4. Terminate and reap the adapter process group.
5. Confirm no agent process remains.
6. Create a Git checkpoint.
7. Mark the run failed or interrupted with its exact error.
8. Build a handoff artifact.
9. Acquire the project lock for the next engine.
10. Start the next adapter with a fresh session.
11. Inject the handoff and task state.
12. Record `fallback.started` and `fallback.completed`.
13. Require the new engine to validate the workspace before editing.

### 8.4 Handoff contents

- Task objective
- Acceptance criteria
- Current state
- Changed files
- Current diff summary
- Checkpoint ref
- Commands and tests already run
- Test results
- Known failures
- Constraints and user preferences
- Open questions
- Pending approvals that were not resolved
- What the previous engine was doing when it stopped

The handoff must not include credentials, raw provider tokens, or unrelated conversation history.

### 8.5 Limits

- At most two automatic switches per task by default.
- Cooldown after a switch.
- No switch while an approval is pending.
- No switch if the workspace has uncheckpointed changes.
- No switch if the current process cannot be confirmed dead.
- User can disable automatic failover per task or globally.
- User can manually choose the next engine.

### 8.6 Risks specific to failover

- Engine sessions are not portable; the new engine may not understand the previous engine's internal plan.
- File changes may be partially applied.
- Tests may be in an intermediate state.
- A new engine may repeat work or undo progress.
- Usage limits may affect the next engine as well.

Mitigations:

- Checkpoint before switching.
- Persist task state continuously.
- Include the diff and test state in the handoff.
- Require workspace validation before edits.
- Cap switches and make the entire process visible.
- Preserve the previous run's event history for review.

---

## 9. Security Model

### 9.1 Network boundary

- Bind only to `127.0.0.1` by default.
- Reject non-loopback Host headers.
- Require a random startup token for the initial browser session.
- Use a SameSite=Strict cookie.
- Require a CSRF token for all mutations.
- Validate Origin on state-changing requests.
- Do not expose the server on a LAN or the public internet in the MVP.
- Do not use permissive CORS.
- Use restrictive Content Security Policy headers.
- Serve no remote scripts by default.

### 9.2 Authentication and secrets

- Never store provider access tokens, refresh tokens, or API keys in SQLite.
- Never print secrets to logs.
- Read portable-mode API keys only from environment variables or a future dedicated secret store.
- Show auth status by invoking official CLI status commands.
- Do not inspect `auth.json`, keychains, or credential files.
- Redact known secret patterns from errors and event payloads.
- Support login through official CLI flows in a controlled terminal.
- Do not implement a fake provider login page.

### 9.3 Filesystem safety

- Resolve every requested path to a canonical path.
- Require the result to remain inside the selected project root.
- Reject symlink escapes.
- Reject device files and special paths.
- Enforce read size limits.
- Detect binary files before rendering.
- Enforce write size limits.
- Use content hashes and mtimes for optimistic concurrency.
- Do not follow user-controlled paths outside the project.
- Ignore `.git` internals for editor writes unless explicitly requested.

### 9.4 Process safety

- Spawn adapters in separate process groups.
- Terminate the entire process group on cancellation and shutdown.
- Use bounded stdout/stderr buffers.
- Apply request timeouts.
- Reap child processes to avoid zombies.
- Limit concurrent adapter and terminal processes.
- Detect orphaned processes after restart.
- Never interpolate user input into shell command strings.
- Use argument arrays for Git and subprocess calls.

### 9.5 Approval safety

- Default deny on timeout.
- Destructive commands require explicit confirmation.
- Filesystem-wide writes require explicit confirmation.
- Network access is off by default for agents.
- Do not auto-approve commands merely because they succeeded previously.
- “Accept for session” must be scoped to the current task/run.
- Show the command, cwd, and risk classification before approval.
- Show file-change diffs before approval where available.
- Never translate a provider's “deny” into an automatic retry through another engine.

### 9.6 Terminal safety

- Terminal sessions run with the user's privileges.
- Display a clear warning before opening the first terminal.
- Do not run terminal commands through the agent approval queue unless the user explicitly routes them there.
- Kill terminal process groups on close.
- Limit scrollback and output rate.
- Do not expose terminal input/output to adapters by default.

### 9.7 Git checkpoint safety

- Use hidden refs, not user branches.
- Use a temporary index to avoid modifying the user's index or working tree.
- Never run `git reset --hard`, destructive checkout, or index-mutating rollback commands.
- Record the base commit, checkpoint commit, and snapshot manifest.
- Handle untracked, deleted, binary, and no-commit repository cases intentionally.
- Refuse checkpointing outside a Git repository unless a separate snapshot mechanism is implemented.
- Create a pre-restore checkpoint before any restore.
- List affected files, show the exact diff, and require explicit approval before overwriting.
- Preserve unrelated user changes and the index; skip or require per-path opt-in for conflicts.
- Verify paths and restored content after writing.
- Test restore with staged, unstaged, untracked, modified, deleted, and binary files.

### 9.8 Logging and privacy

- Log metadata, not full prompts by default.
- Redact secrets and tokens.
- Bound log size and rotate.
- Keep event payloads local.
- Do not send analytics or telemetry.
- Do not upload project files anywhere except through the selected provider's official API/CLI.

---

## 10. User Interface Plan

### 10.1 Layout

- Top bar: project name, branch, engine, model, auth state, run state, fallback indicator.
- Left sidebar: projects, file tree, Git status, task history.
- Center panel: task timeline, agent messages, tool calls, approvals, errors.
- Right panel: editor, diff, checkpoints.
- Bottom panel: terminal tabs, output, process controls.
- Status bar: checkpoint state, usage, connection, version information.

### 10.2 Core workflows

**Open a project**

- Select a directory.
- Validate it.
- Detect Git.
- Show files and status.
- Remember the project.

**Start a task**

- Enter objective and optional acceptance criteria.
- Choose engine and model.
- Confirm workspace and permission mode.
- Create a task and start a run.

**Review agent work**

- See streamed text and tool calls.
- Approve or deny commands and file changes.
- Inspect diffs.
- Run tests in the terminal.
- Create a checkpoint.
- Resume or cancel the run.

**Switch engines**

- Manual switch through a visible action.
- Automatic switch only through the failover policy.
- Show handoff summary and checkpoint.
- Prevent editing until the new engine validates the workspace.

**Recover**

- Reload the page and restore task/event state.
- Reconnect SSE using `Last-Event-ID`.
- Detect interrupted runs.
- Preserve checkpoints and diffs.

### 10.3 Visual direction

- Dark-first palette with high contrast.
- Restrained accent colors for status and risk.
- Clear typography for code and logs.
- Compact but readable spacing.
- No decorative gradients that reduce readability.
- Inline SVG icons.
- Accessible focus states and keyboard navigation.

---

## 11. Milestones

**Gate policy:** Each milestone must be completed, its acceptance tests must pass, and regressions from earlier milestones must be checked before the next milestone begins. A partially complete milestone does not unlock the next one. M1 must not spawn an agent adapter or PTY, and must not expose project file writes.

### M0 — Research and plan

Status: complete except for final approval of this revision.

Deliverables:

- Environment inspection
- Provider research
- Architecture decisions
- Security and failover design
- This plan, including the support-verification and restore-safety revisions

Acceptance:

- No application code written
- No runtime packages installed
- Plan revised and reviewed; implementation requires separate explicit approval

### M1 — Secure local foundation

Deliverables:

- Python package entrypoint
- Configuration and data directory
- SQLite schema and migrations
- Loopback HTTP server
- Startup token, cookie, CSRF, Origin checks
- Static asset serving
- SSE heartbeat and reconnect
- Project registry
- Path validation and symlink protection
- Lazy file tree and bounded file reads
- Git-aware search fast path and bounded fallback
- Dark UI shell with read-only file view
- Security, path, database, and event tests

Acceptance:

- `python3 -m ai_platform` starts the server bound only to `127.0.0.1`.
- `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events -v` passes.
- `python3 -m compileall ai_platform tests` passes.
- The app works without pip, Node, Go, or a frontend build step.
- Non-loopback Host and invalid Origin/CSRF requests are rejected by tests.
- Path traversal and symlink escape tests are rejected.
- SSE reconnect does not duplicate events.
- Registered projects and events survive restart.
- M1 spawns no agent adapter, opens no PTY, and performs no project file writes.
- Idle RSS is measured with `ps -o rss= -p <pid>` and remains under 120 MB after startup plus basic file browsing.

### M2 — Editor, Git, and checkpoints

**Status:** Implementation and automated Python 3.14 regression acceptance complete; manual target-Chromebook acceptance remains.

Deliverables:

- Vendored CodeMirror 5 with pinned version, manifest, and license
- File save with conflict detection
- Git status, branch, log, and diff
- Checkpoint creation using hidden refs
- Checkpoint comparison and guarded restore
- Basic diff viewer
- Unsaved-change indicators
- Agent-aware editor warning
- Editor, Git, and checkpoint tests

Acceptance:

- `python3 -m unittest tests.test_editor tests.test_git tests.test_checkpoints -v` passes.
- Edits are saved safely and concurrent changes are detected.
- CodeMirror loads offline from `web/vendor/` with its license notice present.
- Checkpoint creation does not change the user's index or working tree; tests compare Git state before and after.
- Restore requires explicit approval, lists affected files, and shows the exact diff first.
- Restore creates a pre-restore checkpoint and preserves staged, unstaged, untracked, modified, deleted, and binary cases as specified.
- Unrelated user changes are never silently overwritten; conflicts require per-path opt-in.
- Git operations are safe for repositories with no commits.
- M1 acceptance tests still pass.

### M3 — OpenCode vertical slice

**Status:** In progress. M3.1–M3.4D are merged. The supervised runtime and local isolation boundaries are implemented, but the runtime is not wired to task/run execution. Live provider execution remains disabled until an independently reviewed allowlisted egress and credential-broker design is implemented and validated.

Completed foundations:

- Bounded loopback HTTP/SSE client with Basic authentication, health/version checks, session operations, and fixture tests
- Agent permission inspection with a required final wildcard-deny rule
- Registered tool-ID discovery and explicit per-prompt tool permission maps
- MCP connection-state verification and v1 permission-reply contract

Remaining deliverables:

- Independently reviewed allowlisted provider egress and credential-broker design/implementation (required before any live provider request; default-deny and fail-closed)
- OpenCode session adapter and version/auth detection (adapter foundation implemented; exact v1.19.4 pin and auth-unavailable state are explicit)
- Session creation and resume through the adapter
- Async prompt submission behind a disabled-by-default execution gate
- SSE event ingestion and normalized event mapping through the adapter
- Permission approval cards
- Diff retrieval
- Cancellation and resume
- Task/run persistence
- Usage/error display where available
- OpenCode fixture and contract tests

Acceptance:

- OpenCode official docs and usage terms are rechecked and recorded in `docs/capability-matrix.md` before any live smoke test.
- `python3 -m unittest tests.test_opencode tests.test_runner -v` passes.
- A disposable live task can be started, streamed, approved, denied, cancelled, and resumed only after the egress/credential gate is accepted; until then, live provider execution stays disabled.
- No duplicate writers; the project-lock test rejects a second concurrent run.
- The OpenCode process group is cleaned up on exit and after cancellation.
- A version mismatch produces a clear error and disables the adapter.
- Event history survives reload without duplication.
- Codex, Claude, and automatic failover paths are absent or disabled.
- M1 and M2 acceptance tests still pass.

This completes the OpenCode vertical slice. It does not complete the first usable release until M4 is accepted.

### M4 — Terminal and full task UI

Deliverables:

- Python PTY manager
- Vendored xterm.js with pinned version, manifest, and license
- Terminal tabs
- Input, resize, clear, and kill
- Task timeline refinements
- Approval history
- Checkpoint panel
- Status and usage display
- Reload/reconnect behavior
- Terminal failure-isolation and memory tests

Acceptance:

- `python3 -m unittest tests.test_terminal tests.test_ui_assets -v` passes.
- Terminal and agent can run together without process leaks.
- Terminal output is bounded and inactive terminal memory is released.
- xterm.js loads offline and its license notice is present.
- If xterm.js is missing or initialization fails, the editor, file tree, Git views, and task timeline remain usable and a clear error is shown.
- Approval history is auditable.
- UI remains responsive with a long event stream.
- M1–M3 acceptance tests still pass.

M1–M4 constitute the first usable release. It supports OpenCode only; Codex, Claude, and automatic failover are not included.

### M5 — Codex adapter

Gate: Do not start M5 implementation until the §7.0 verification gate is complete and a documented go/no-go decision is recorded. Codex remains disabled by default until M5 acceptance.

Deliverables:

- Verification record with docs, terms, schema, and feasibility result
- Codex app-server process manager
- JSON-RPC framing and handshake
- Thread and turn lifecycle
- Streaming event mapping
- Command and file approval mapping
- Sandbox policy configuration
- Interrupt and resume
- Version/schema detection
- Auth status integration

Acceptance:

- The verification record is linked from `docs/capability-matrix.md`.
- `python3 -m unittest tests.test_codex -v` passes against a fixture JSON-RPC server.
- An explicitly opted-in live smoke test succeeds on the pinned version under the verified terms.
- Equivalent task flow works through Codex.
- Approvals map to native decisions.
- Unsupported protocol versions fail clearly.
- Experimental APIs are not required for the basic flow.
- No SIWC OAuth is attempted in personal mode.
- Codex remains disabled by default until this acceptance passes.
- M1–M4 acceptance tests still pass.

### M6 — Claude adapter

Gate: Do not start M6 implementation until the §7.0 verification gate is complete and a documented go/no-go decision is recorded. Claude remains disabled by default until M6 acceptance.

Deliverables:

- Verification record with docs, terms, auth-mode decision, and feasibility result
- Claude CLI process manager
- Stream-json parsing
- Session resume
- MCP permission bridge
- Usage and retry event mapping
- Personal and portable auth modes
- Restricted mode fallback when no permission host is available

Acceptance:

- The verification record is linked from `docs/capability-matrix.md`.
- `python3 -m unittest tests.test_claude -v` passes against a fixture stream-json process.
- An explicitly opted-in live smoke test succeeds on the verified auth mode under the verified terms.
- Interactive approval works.
- Resume works.
- Auth errors are actionable.
- `--bare` is used only with API-key mode.
- Subscription OAuth is not offered in portable mode.
- Claude remains disabled by default until this acceptance passes.
- M1–M4 acceptance tests still pass.

### M7 — Failover, hardening, and packaging

Gate: Automatic cross-engine failover requires at least two independently verified engines: OpenCode plus either Codex (M5) or Claude (M6). It cannot begin until both have passed their verification gates and acceptance tests.

Deliverables:

- Failover coordinator
- Checkpoint-before-switch enforcement
- Structured handoff
- Switch limits and cooldowns
- Crash recovery
- Security test suite
- Memory profiling
- Packaging and launcher
- Documentation
- Updated provider capability matrix with verification dates

Acceptance:

- Two engines have independent verification records and passing acceptance tests.
- Forced usage/outage tests switch engines safely in disposable projects.
- Every switch creates a checkpoint and a visible handoff before the next writer starts.
- No overlapping edits occur; the project lock and failover tests pass.
- Restore safety and index-preservation tests still pass.
- Restart recovery works.
- Security tests pass.
- Idle and active memory are profiled on the target Chromebook.
- The app runs on the target Chromebook.
- The plan’s risks are documented and mitigated where possible.

---

## 12. Testing Strategy

### Python tests

Use `unittest` from the standard library.

- `python3 -m unittest discover -s tests -v`
- `python3 -m compileall ai_platform tests`

### Unit tests

- Path canonicalization and symlink escapes
- CSRF and Origin validation
- Secret redaction
- SQLite migrations
- Event sequencing and replay
- Task/run state transitions
- Git status and diff parsing
- Checkpoint creation and guarded restore
- Restore matrix: staged, unstaged, untracked, modified, deleted, binary, and no-commit repositories
- Restore preserves the index and unrelated user changes, creates a pre-restore checkpoint, and requires approval
- Fallback eligibility and limits (later milestone)
- Approval timeout and default-deny behavior
- File save conflict detection
- Bounded search behavior
- M1 startup creates no adapter process and opens no PTY

### Adapter contract tests

- Fixture-driven parsing for OpenCode SSE events
- Fake OpenCode server lifecycle tests
- Version mismatch behavior
- Auth-required behavior
- Usage-limit behavior
- Codex JSON-RPC and Claude stream-json fixtures are added only in their later milestones, after verification

### Security tests

- Directory traversal
- Symlink escape
- Non-loopback Host rejection
- Missing/invalid CSRF token
- Oversized request rejection
- Oversized file read rejection
- Binary file handling
- Process-group cleanup
- SSE replay isolation
- Log redaction

### Integration tests

- Temporary Git repository
- Temporary project directory
- SQLite persistence across restart
- Server start/stop
- SSE reconnect
- Terminal start/input/resize/kill
- Terminal failure isolation when xterm.js assets are missing
- Editor remains usable after terminal initialization failure
- CodeMirror and xterm.js load offline with license notices
- OpenCode fake server
- Codex fake JSON-RPC server in M5, after its verification gate
- Claude fake stream-json process in M6, after its verification gate

### Live smoke tests

- Explicitly opt-in
- Require installed and authenticated CLIs
- Require the integration’s verification record and usage-terms review to be complete
- Use a disposable project
- Never run destructive commands automatically
- Never run in CI by default
- Record date, CLI version, auth mode, and result in the capability matrix

### Performance checks

- Idle server memory
- Event stream memory growth
- File tree load time
- Search result limits
- Terminal scrollback limits
- CodeMirror and xterm.js memory separately on the 4 GB target
- Adapter output backpressure
- One-agent-at-a-time enforcement

### Manual acceptance

- Chromebook-sized viewport
- Keyboard-only navigation
- Dark and light themes
- Long-running task
- Reload during a run
- Approval denial
- Cancellation
- Provider failure
- Checkpoint restore with staged and unstaged user changes
- Restore conflict approval
- Editor remains usable when the terminal fails to initialize

---

## 13. Risks and Mitigations

### 13.1 Codex app-server is experimental

Risk: Protocol changes, missing methods, or production-support limitations.

Mitigation:

- Pin Codex 0.163.0.
- Generate and store a schema snapshot.
- Feature-detect methods.
- Fail clearly on incompatibility.
- Do not use WebSocket transport.
- Treat SIWC as a separate, approved integration.

### 13.2 OpenCode v1/v2 drift

Risk: The recorded v1.19.4 install is now a legacy target. Upstream states that v1 receives critical fixes only, while v2 is a separate, actively developed implementation. Current online API docs may describe v2 and must not be assumed to match the installed v1 server.

Mitigation:

- Keep the recorded v1 target only until an explicit version decision is made; do not silently migrate the user's installation.
- Before live smoke testing, choose and pin an exact supported v1 patch or approve a deliberate v2 adapter migration.
- Probe /global/health and retrieve the installed server's /doc OpenAPI specification.
- Contract-test the exact endpoints and schemas used by the adapter.
- Disable unsupported features and fail closed on version or schema mismatch.
- Do not auto-upgrade.

### 13.3 OpenCode is not a security sandbox

Risk: OpenCode's own threat model says its agent is not sandboxed; its permission prompts are a user-experience control, not a security boundary. Agent tools can execute shell commands, access files, and use the web.

Recorded target-host preflight: bubblewrap 0.13.1 and unprivileged user namespaces are available; bubblewrap user/PID/mount/IPC/UTS/cgroup namespace smoke tests and Landlock ABI 11 succeeded. bubblewrap network namespace isolation failed in the tested seccomp context, and the user cgroup v2 mount is not writable/delegated. This is not yet a complete sandbox.

Mitigation:

- Never treat OpenCode permissions as process isolation.
- Treat bubblewrap plus Landlock as a candidate filesystem/process boundary only; do not claim network isolation or aggregate cgroup resource limits.
- Keep live execution disabled until the platform independently contains project filesystem access, credential access, child processes, network listeners, and resource use.
- Require a startup probe for every isolation primitive and fail closed if any required primitive is unavailable.
- Keep protocol fixtures and disabled-by-default adapter development separate from live provider execution.
- Record the isolation design and test evidence in the M3 verification record.

### 13.3 Claude authentication and policy constraints

Risk: Third-party subscription login use may violate provider policy; `--bare` behavior differs from normal login.

Mitigation:

- Personal mode uses official CLI login.
- Portable mode uses API keys.
- Do not implement claude.ai login in the product.
- Do not use `--bare` with subscription auth.
- Document auth mode explicitly.

### 13.4 Google exclusion

Risk: Users expecting Gemini support.

Mitigation:

- Clearly label Google as unsupported in the MVP.
- Explain the Antigravity consumer-plan restriction.
- Offer a future direct API-key adapter only after approval.

### 13.5 Failover during incomplete work

Risk: The next engine may misunderstand or undo work.

Mitigation:

- Checkpoint first.
- Persist a structured handoff.
- Show the handoff to the user.
- Require validation before edits.
- Cap switches.
- Preserve the previous run history.

### 13.6 Non-portable provider sessions

Risk: Provider-specific context cannot be transferred.

Mitigation:

- Treat the workspace as the source of truth.
- Include diff, tests, and open questions in the handoff.
- Start a fresh session in the next engine.
- Do not claim seamless context transfer.

### 13.7 Concurrent file modification

Risk: Agent and user, or two agents, modify the same files.

Mitigation:

- One active agent per project.
- Project lock.
- Optimistic editor saves.
- External-change detection.
- Checkpoints.
- Clear warnings.

### 13.8 Low-memory hardware

Risk: Chromebook slowdowns or OOM kills.

Mitigation:

- Python stdlib server.
- No Node/Electron.
- One engine and one terminal at a time.
- Lazy asset loading.
- Bounded event and terminal buffers.
- Low-frequency polling.
- Avoid large in-memory diffs and file trees.
- Profile idle and active memory.

### 13.9 Python HTTP server concurrency

Risk: `http.server` is not a high-performance application server.

Mitigation:

- Accept the single-user constraint.
- Use `ThreadingHTTPServer`.
- Use short-lived requests.
- Use SSE for streaming.
- Keep per-connection state minimal.
- Bound queues and request sizes.
- Avoid blocking the main thread on child processes.

### 13.10 Git checkpoint complexity

Risk: Capturing untracked files, binary files, and no-commit repositories is tricky. Restore can overwrite unrelated user work or disturb the index.

Mitigation:

- Use a temporary index and hidden refs.
- Preserve the index and unrelated working-tree changes.
- Create a pre-restore checkpoint.
- List affected files and show the exact diff before approval.
- Require per-path opt-in for conflicting modifications.
- Restore with temporary files and atomic renames, not destructive Git commands.
- Test the staged, unstaged, untracked, modified, deleted, binary, and no-commit matrix.
- Refuse unsupported cases with a clear message.

### 13.11 Vendored browser assets

Risk: Licensing, stale assets, missing modes, or terminal failures disabling the workspace.

Mitigation:

- Pin versions and record checksums, sources, and licenses.
- Include license files.
- Vendor only required modes and addons.
- Test offline loading.
- Keep `web/vendor/MANIFEST.json` current.
- Lazy-load xterm.js and isolate its failures from the editor and task UI.
- Profile editor and terminal memory separately on the 4 GB target.

### 13.12 Premature engine support claims

Risk: Documented protocol research is mistaken for verified product support, especially for Codex app-server and Claude auth policy.

Mitigation:

- Keep Codex and Claude disabled until their verification gates and milestone acceptance pass.
- Record docs, usage terms, installed version, smoke-test date, and auth mode.
- Do not advertise an integration based on CLI presence or a successful probe.
- Keep the capability matrix explicit about verified, experimental, and unsupported states.

### 13.13 Opaque usage and quota reporting

Risk: Providers expose inconsistent or missing usage data.

Mitigation:

- Normalize usage when available.
- Display “unknown” otherwise.
- Parse structured error codes.
- Do not scrape UI.
- Do not infer reset times without evidence.

### 13.14 Installation and packaging

Risk: A later distribution target may require installers or dependencies.

Mitigation:

- Keep runtime dependencies to Python stdlib.
- Provide a simple launcher.
- Keep auth and data paths configurable.
- Avoid global configuration changes.
- Document the supported Python version.

---

## 14. API Surface Sketch

The exact endpoints will be finalized in M1, but the intended surface is:

### Bootstrap and auth

- `GET /api/bootstrap`
- `GET /api/auth/status`
- `POST /api/auth/check`
- `GET /api/events`

### Projects and files

- `GET /api/projects`
- `POST /api/projects`
- `POST /api/projects/open`
- `DELETE /api/projects/:id`
- `GET /api/projects/:id/files`
- `GET /api/projects/:id/file`
- `PUT /api/projects/:id/file`
- `GET /api/projects/:id/search`

### Git and checkpoints

- `GET /api/projects/:id/git/status`
- `GET /api/projects/:id/git/diff`
- `GET /api/projects/:id/git/log`
- `POST /api/projects/:id/checkpoints`
- `GET /api/projects/:id/checkpoints`
- `GET /api/projects/:id/checkpoints/:id/restore-preview`
- `POST /api/projects/:id/checkpoints/:id/restore` with explicit paths and a preview token; the server rechecks hashes before writing

### Tasks and runs

- `GET /api/tasks`
- `POST /api/tasks`
- `GET /api/tasks/:id`
- `POST /api/tasks/:id/runs`
- `POST /api/runs/:id/cancel`
- `POST /api/runs/:id/resume`
- `POST /api/runs/:id/switch` (later failover milestone only)

### Approvals

- `GET /api/approvals`
- `POST /api/approvals/:id/resolve`

### Terminal

- `POST /api/projects/:id/terminals`
- `POST /api/terminals/:id/input`
- `POST /api/terminals/:id/resize`
- `DELETE /api/terminals/:id`

### Adapters and settings

- `GET /api/adapters`
- `GET /api/adapters/:name/status`
- `GET /api/settings`
- `PATCH /api/settings`

All mutation endpoints require CSRF validation and same-origin checks.

---

## 15. Implementation Rules

- Do not add runtime dependencies outside the Python standard library.
- Do not add a frontend build step.
- Do not use Electron.
- Treat CodeMirror and xterm.js as pinned, vendored browser assets, not Python dependencies; keep their manifest and licenses current.
- Do not restore a checkpoint without a pre-restore checkpoint, a diff, affected-file list, and explicit approval.
- Do not overwrite unrelated user changes or modify the user's index during checkpoint restore.
- Do not read or store provider token files.
- Do not implement SIWC OAuth without explicit approval and registration.
- Do not use `--dangerously-skip-permissions`.
- Do not auto-approve destructive or filesystem-wide actions.
- Do not allow two active agent runs in one project.
- Do not switch engines without a checkpoint and visible handoff.
- Do not scrape provider websites.
- Do not hide provider errors.
- Do not modify files outside the selected project.
- Do not add Google/Antigravity support in the MVP.
- Keep the first usable release focused on OpenCode; do not include Codex, Claude, or automatic failover.
- Do not claim engine support before its verification gate and milestone acceptance are complete.
- Verify each milestone with tests and regression checks before starting the next.
- Keep M1 free of agent adapters, PTYs, and project file writes.

---

## 16. First Release Definition

The first usable release is complete when:

- The server runs locally using Python 3.14 only.
- A user can add and browse a project.
- The editor can safely read and save files.
- CodeMirror loads offline from vendored assets with its license notice.
- Git status and diff are visible.
- Checkpoints can be created and restored only through the guarded restore flow.
- Restore preserves the index and unrelated user changes and requires explicit approval after showing the diff.
- OpenCode can run a real coding task; it is the only supported engine.
- Agent text, tool calls, commands, and approvals stream into the UI.
- The user can approve or deny actions.
- The user can cancel and resume.
- The event history survives reload.
- The terminal works from vendored xterm.js, and a terminal failure does not disable the editor or task UI.
- Codex, Claude, and automatic failover are absent or disabled and are not claimed as supported.
- The interface is usable on the target Chromebook within the documented memory target.
- No secrets are stored or logged.
- The app remains loopback-only by default.

---

## 17. Future Work

After the first release, and only after the relevant verification gate:

- Codex app-server adapter as an unverified-until-tested candidate
- Claude Code adapter as an unverified-until-tested candidate
- Automatic failover after two engines pass verification and acceptance
- Portable distribution auth
- Direct Gemini API adapter
- Additional editors or LSP integration
- Richer task planning and acceptance tracking
- Optional desktop launcher
- Optional remote access with strong authentication
- Provider/model capability matrix
- Import/export of task history
- Richer checkpoint browsing and partial restore
- Performance tuning for larger repositories

---

## 18. Implementation Authorization and Remaining Gates

The user explicitly authorized implementation and direct repository changes in the current project conversation on **November 28, 2026**. This supersedes the original pre-implementation approval requirement above the plan's history. It does not waive milestone acceptance, regression tests, or the security requirements in this document and the M2 safety addenda.

**Completed:** M3.4A — standalone OpenCode process supervision. The supervisor validates executable/workspace paths, launches only a loopback-bound server command, supplies a minimal environment with isolated HOME/XDG directories and a per-process server password, captures bounded/redacted output, and terminates the process group. It is deliberately not connected to task/run execution.

**Completed:** M3.4B-1 — process-group descendant cleanup. The supervisor sends a final group-wide kill after the graceful-stop window, even if the session leader exits first. Fixture coverage verifies a child that ignores SIGTERM cannot outlive a normal stop. This remains best-effort lifecycle cleanup, not crash-proof supervision or an OS sandbox.

**Completed:** M3.4B-2 — authenticated startup readiness. The runtime exposes a bounded readiness wait that polls the authenticated `/global/health` endpoint, validates the healthy response and semantic version through the existing HTTP client, and fails closed if the process exits or the deadline expires. This confirms API readiness only; it does not establish isolation or provider readiness.

**Completed:** M3.4B-3 — independent crash guardian. OpenCode is launched by a separate-session guardian process. The application keeps a private control pipe open; EOF or an explicit stop request makes the guardian terminate the complete OpenCode process group, including descendants that outlive the session leader. The guardian continues draining child output after the application's log pipes close. This protects against the main application process disappearing while the guardian remains healthy; it is not protection against guardian failure, OS failure, or hostile same-user processes.

**Completed:** M3.4C-1 — filesystem sandbox command and Linux integration proof. The Bubblewrap builder creates a fresh mount namespace with read-only `/usr` and selected system configuration, no host home or host temporary directory, a writable run-specific workspace, private runtime directories, PID/IPC/UTS namespaces, and parent-death handling. CI verifies a host-only sentinel is invisible, workspace writes succeed, and `/usr` is read-only.

**Current increment:** M3.4D — complete the local runtime isolation gates. The runtime launches Bubblewrap with a fresh network namespace and brings up only loopback. OpenCode's local API is reachable from the host only through a mode-0600 Unix socket in a mode-0700 per-run directory; the bridge forwards to the server's loopback listener inside the namespace. Host home and provider auth files are not mounted, and the child environment contains no provider keys or server password. A mandatory `systemd-run --user --scope` cgroup applies 1 GiB memory, zero swap, 150% CPU, and 128-task limits. The guardian applies 256 MiB per-file size, 256 file descriptors, disabled core dumps, and a one-hour wall-clock limit. Missing Bubblewrap, network namespace setup, or enforceable systemd scope fails closed. The runtime remains disconnected from task/run execution; external network access is intentionally unavailable.

**M3.4 remaining:** the local filesystem/network, credential, process-tree, and resource-control boundaries are implemented in this increment. The remaining security design is a separately reviewed, narrowly allowlisted outbound egress proxy plus a credential broker for whichever provider/auth mode is approved. Until that exists and is independently verified, the sandbox has no external network and real provider execution remains **NO-GO**. Provider support must not be claimed without current official-documentation, protocol, terms, eligibility, authentication, and live-smoke verification for the selected version and mode.

Each milestone must be implemented on its own branch, reviewed against its contracts, tested on CI, and merged only when its acceptance criteria pass. Preserve existing user data and work; do not use force pushes or destructive cleanup. Keep generated audit/report clutter out of the repository.
