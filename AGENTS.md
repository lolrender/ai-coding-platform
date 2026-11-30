# Repository Guide for Coding Agents

## Project purpose
A local-first AI-assisted coding platform. The current application provides a loopback web UI for project registration, file browsing/editing, Git status/history/diff, task/run persistence, and disposable workspaces with review/apply/recovery backend logic.

## Runtime and constraints
- Python 3.14+; standard library only. Do not add runtime dependencies or a frontend build step without an explicit design decision.
- Frontend is vanilla HTML, CSS, and ES modules. CodeMirror is vendored under `web/vendor/codemirror/`; preserve its license and manifest.
- SQLite persistence; HTTP JSON APIs and server-sent events.
- Target hardware is a low-memory Chromebook. Keep memory, CPU, disk, and startup costs modest.
- The app is local-first and loopback-only. Do not broaden network exposure.

## Architecture
- `ai_platform/__main__.py`: process entry point and startup.
- `ai_platform/config.py`: runtime configuration and limits.
- `ai_platform/http_server.py`: HTTP server, route dispatch, auth/CSRF/origin checks, response handling, and service wiring.
- `ai_platform/db.py`, `projects.py`, `tasks.py`, `events.py`: persistence and project/task/event domain services.
- `ai_platform/files.py`: safe project file operations.
- `ai_platform/git_service.py`: bounded, controlled Git inspection operations.
- `ai_platform/workspaces.py`: copied per-run workspaces, baseline/change review, guarded apply, recovery journal inspection/finalization, and discard.
- `ai_platform/agents.py`: provider-neutral contracts and fake/test adapter. It is not permission to execute a real provider.
- `ai_platform/opencode.py`: bounded OpenCode v1 HTTP/SSE client, supporting authenticated loopback TCP for isolated tests and the runtime's private Unix-socket API bridge.
- `ai_platform/opencode_runtime.py`: supervised OpenCode server process lifecycle. The independent crash guardian owns the Bubblewrap-launched process group and kills it when the application's control pipe closes. OpenCode runs in a network namespace with loopback-only access; the host reaches its API through a mode-0600 Unix socket inside a mode-0700 per-run directory. When explicitly passed a `ProjectFiles` instance, the runtime also starts a per-run read-only MCP server on a private Unix socket and asks the in-namespace bridge to expose it only on sandbox loopback. The runtime returns a per-run MCP URL/token pair to trusted application code; it does not write OpenCode configuration yet. The child receives a minimal credential-free environment. A required user systemd scope enforces cgroup memory, swap, CPU, and task-count limits; the guardian also applies file-size, descriptor, core-dump, and wall-clock limits. Missing Bubblewrap, user systemd scope support, or sandbox setup fails closed. Runtime execution is not wired to task/run execution.
- `ai_platform/opencode_sandbox.py`: Bubblewrap filesystem/network sandbox used by `OpenCodeRuntime`. It exposes `/usr` and selected system configuration read-only, mounts only the chosen workspace and private runtime directories writable, hides host home and temporary paths, and enables PID/IPC/UTS/network namespaces plus parent-death handling. Only loopback is brought up inside the network namespace; a private Unix-socket bridge is the sole host-to-runtime API path. Outbound network access is intentionally blocked.
- `ai_platform/mcp_server.py`: session-bound MCP Streamable HTTP server over a private Unix socket. It exposes only read-only workspace listing and UTF-8 file reading, with per-run bearer authentication, protocol-version/session checks, Origin validation, bounded JSON requests, and no TCP listener.
- `ai_platform/_mcp_loopback_bridge.py`: fixed-destination TCP-to-Unix proxy launched by the in-sandbox OpenCode bridge when the runtime is explicitly given MCP workspace access. It binds only to 127.0.0.1, validates the private per-run `mcp.sock`, caps concurrent connections, and forwards bytes only to that socket. OpenCode is not configured to use the endpoint yet.
- `web/`: browser UI, API client, styles, and vendored editor assets.
- `tests/`: unittest suite; keep regression tests alongside the behavior they cover.

## Current implementation state
- M1 local foundation is present.
- Task/run persistence and provider-neutral agent contracts are present; the fake adapter is a test aid, not a real coding agent.
- OpenCode M3.1–M3.3 protocol foundations are merged. The client requires a final wildcard-deny agent rule, checks the registered tool catalog and platform MCP connection, and sends an explicit per-prompt tool permission map. The event decoder normalizes bounded SSE events and ignores unscoped session errors unless single-session operation is explicitly confirmed. M3.4 now includes a supervised runtime, Bubblewrap filesystem and network isolation, a private Unix-socket API bridge, credential-free child environment, cgroup resource limits, inherited rlimits, and an independent crash guardian. It remains disconnected from task/run execution. The guardian is not a security boundary against its own failure or hostile same-user processes.
- Workspace backend includes create, review, apply, recovery inspection/finalization, and discard operations.
- The checkpoint backend exposes project-scoped create/list/detail and guarded restore APIs. Creation writes immutable blobs, trees, a synthetic commit, and a platform-owned hidden ref only; it never updates the normal index, HEAD, branches, or tags. Incomplete checkpoints are inspection-only. Restore uses expiring, one-time preview tokens; selected checkpoint deltas; per-path conflict approval; and a mandatory, verified pre-restore checkpoint before the first project write. Restore never writes the Git index, HEAD, branch, tag, or commit. Recovery checkpoints protect supported working-tree bytes and modes, not the index or staged/unstaged distinction. Interrupted and partial operations remain visible through the authenticated recovery-status API and UI.
- `create_server()` wires `WorkspaceService`. The HTTP layer exposes the full per-run lifecycle: create, metadata, changes, review, apply, recovery inspection, finalize, and discard. Every mutation requires the validated local Origin, an authenticated session, and a valid CSRF token.
- The frontend includes project/file browsing and editing plus task creation, task context notes, activity history, run history, and read-only approval history. It does not create run records or launch agents from the UI.
- The optional MCP runtime path now starts the host-side session-bound MCP server and its fixed-destination proxy inside the isolated network namespace. The MCP server exposes only read-only workspace listing and UTF-8 file reading; it has no workspace write/apply tools. OpenCode configuration, task/run orchestration, and provider prompt submission remain disconnected.
- Real provider execution is **NO-GO**. The runtime blocks all outbound networking, exposes only its local API over a private Unix socket, hides the host home/auth files, and passes no provider keys or OpenCode server password to the child. The default systemd cgroup limits are 1 GiB memory, zero swap, 150% CPU, and 128 tasks; inherited limits cap individual file size at 256 MiB, open descriptors at 256, disable core dumps, and the guardian enforces a one-hour wall-clock ceiling. Startup fails closed if Bubblewrap or an enforceable user systemd scope is unavailable. Provider execution remains disabled because there is deliberately no approved egress/credential broker yet. A task record or run record is not proof that an agent process is executing.

## Safety and implementation rules
- Preserve existing work. Never use destructive resets, broad clean commands, force pushes, or overwrite user changes.
- Inspect the current code and tests before editing. Treat documentation as potentially stale; source and tests determine actual behavior.
- Keep filesystem operations descriptor-relative/no-follow where the existing service uses that pattern. Reject traversal, symlink escapes, special files, and ambiguous states. Do not weaken validation to make tests pass.
- Workspace apply is multi-file and not globally atomic. Keep recovery evidence; never automatically restore backups over files that may have changed.
- Keep provider IDs/session metadata optional and provider-neutral in core task/run models.
- Keep HTTP handlers thin: validation and transport at the boundary, business logic in services.
- Preserve authentication, CSRF, Origin checks, request-size limits, rate/timeout assumptions, and security headers. Add tests for every route and failure path.
- Do not claim a security guarantee without an explicit test or environmental proof.
- OpenCode permission rules and per-prompt tool maps are not OS isolation. The local filesystem, network, credential, process-tree, and resource gates are now implemented; keep real provider execution disabled until a separately reviewed allowlisted egress and credential-broker design exists.
- Avoid adding generated audit/report documents to the repository. Keep concise, actionable engineering guidance instead.

## Tests and checks
GitHub Actions runs the complete standard-library test suite on Python 3.14 for pushes to `main` and pull requests targeting `main`. Run focused tests first, then the full suite locally when practical:
```sh
python3 -m unittest tests.test_workspaces tests.test_http -v
python3 -m unittest discover -s tests -v
python3 -m compileall ai_platform tests
git diff --check
git status --short
```
Use `GIT_PAGER=cat` or `GIT_PAGER=cat git ...` on minimal systems where `less` is unavailable. The full suite can take around 1–2 minutes on the target Chromebook; avoid unnecessary parallel test runs.

## Working method
1. Read the relevant implementation, tests, and retained design/plan documents.
2. State the exact scope and files to change before broad work.
3. Make the smallest coherent change; preserve unrelated modifications.
4. Add or update regression tests.
5. Run focused checks, then the full suite if feasible.
6. Report changed files, test results, limitations, and anything not verified. Stop at milestone boundaries for review.

## OpenCode session adapter boundary
- `ai_platform/opencode_adapter.py` implements the pinned v1.19.4 provider-neutral session adapter and normalized SSE event stream.
- The adapter rechecks server version, default-deny agent permissions, the required platform MCP connection, and the explicit tool map before session operations.
- Prompt submission is disabled by default. It requires an application-owned execution gate; do not enable that gate until the independently reviewed allowlisted egress and credential-broker milestone is accepted.
- The supervised runtime still supplies no provider credentials and blocks outbound networking. Adapter readiness is not evidence that provider authentication is configured.
