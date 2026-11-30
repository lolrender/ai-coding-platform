# Repository Guide for Coding Agents

## Purpose and current release boundary

A local-first, browser-first AI-assisted coding workspace. The current release supports project browsing/editing, Git inspection, checkpoints and guarded restore, task/run history, isolated OpenCode runtime lifecycle, and workspace review/selective apply.

**Important:** This is not yet a live AI coding agent. OpenCode can start inside a per-run isolated workspace, but the platform does not submit model prompts or enable provider egress. Do not add provider credentials, prompts, or external provider networking without a separately reviewed design and explicit implementation gate.

## Runtime and constraints

- Python 3.14+; standard library only.
- Vanilla HTML/CSS/ES modules; no frontend build step.
- SQLite persistence; HTTP JSON APIs and server-sent events.
- Low-memory Chromebook target; keep CPU, memory, disk, and startup costs modest.
- Loopback-only local server. Do not broaden network exposure.
- Preserve CodeMirror vendored licenses and manifest.

## Architecture

- `ai_platform/http_server.py`: HTTP routes, auth/CSRF/origin checks, service wiring.
- `ai_platform/workspaces.py`: isolated per-run copies, change review, guarded apply, recovery and discard.
- `ai_platform/opencode_runtime.py`, `opencode_runtime_manager.py`, `opencode_sandbox.py`: supervised isolated runtime lifecycle, Bubblewrap boundary, private API bridge, resource controls, and cleanup.
- `ai_platform/mcp_server.py`: authenticated, per-run read-only workspace tools.
- `ai_platform/tasks.py`, `events.py`, `db.py`: task/run/event persistence.
- `web/`: browser UI, API client, styles, and vendored editor assets.
- `tests/`: standard-library regression and integration tests.

## Current implementation state

- Project registration, safe file browsing/editing, bounded Git inspection, immutable checkpoints, and guarded restore are implemented.
- Task creation, context notes, activity updates, run history, and approval history are implemented.
- A task run can own an OpenCode runtime lifecycle. Runtime startup uses the server-resolved executable, a copied workspace, existing sandbox/resource controls, and a health check. It does not accept browser-supplied executable paths, commands, prompts, or credentials.
- The runtime has private read-only MCP workspace access. Workspace changes remain isolated until a user reviews them and explicitly applies selected clean paths.
- Workspace apply and checkpoint restore must remain fail-closed and retain their existing stale-state, path-validation, and recovery protections.
- Provider prompts, provider credentials, and external provider access remain disabled.

## Required engineering practices

- Add regression tests for behavior and security boundaries.
- Run Python compilation, the full unittest suite, and browser-module syntax checks.
- Do not claim a feature works based only on UI markup; cover API integration and failure cases.
- Keep user-visible status truthful. Never imply that a model is coding when no prompt was submitted.
- Do not weaken sandboxing, resource limits, auth, CSRF, origin checks, workspace review/apply, or checkpoint recovery to make a demo work.
