# AI Coding Platform — Release Plan

**Repository:** `lolrender/ai-coding-platform`  
**Product direction:** lightweight, local-first, browser-first coding workspace  
**Runtime:** Python 3.14+ standard library; vanilla HTML/CSS/JavaScript; SQLite  
**Primary target:** low-memory Linux Chromebook

## Current status

The local workspace and guarded file-management foundation are implemented. The browser can manage projects, edit supported text files, inspect Git, create checkpoints, restore selected paths safely, create tasks and run records, start/stop an isolated OpenCode runtime, inspect workspace changes, and explicitly review and apply selected clean changes.

The current release is **not yet a live AI coding agent**. OpenCode runs in an isolated per-run workspace and can access the platform's read-only workspace MCP tools, but the platform does not submit model prompts and outbound provider networking is blocked. The UI and documentation must continue to state this clearly.

## Completed release capabilities

- Local loopback server with authenticated browser session, CSRF/origin validation, bounded APIs, and SQLite persistence.
- Project registration, file browsing/editing, and controlled Git status/history/diff.
- Immutable project-scoped checkpoints and preview-bound selected-path restore with conflict approval and verified recovery checkpoints.
- Persistent tasks, notes, activity events, run history, and approval history.
- Supervised OpenCode runtime lifecycle owned by the server and associated with persisted task runs.
- Bubblewrap filesystem/network isolation, private Unix-socket API bridge, credential-free child environment, cgroup/rlimit controls, and crash guardian.
- Per-run authenticated read-only MCP workspace tools.
- Browser workspace change inspection, signed review, per-file selection, explicit apply confirmation, stale-state checks, and recovery journaling.

## Release acceptance still required

1. Run the full GitHub Actions suite on the final documentation-cleanup commit.
2. Perform manual acceptance on the target Chromebook:
   - start the local server and authenticate;
   - register a disposable test project;
   - create a task and run record;
   - start and stop the isolated OpenCode runtime;
   - confirm workspace changes remain isolated;
   - review changes, apply only selected clean paths, and verify the original project;
   - exercise a rejected/stale apply and confirm no unintended writes occur.
3. Confirm startup fails closed when required isolation/resource-control primitives are unavailable.
4. Keep the release label honest: local coding workspace with isolated OpenCode runtime, not live AI coding.

## Explicitly gated future work

### Provider execution — NO-GO until separately reviewed

Before any model prompt or provider egress is enabled, design and validate:
- an allowlisted provider egress boundary that cannot reach arbitrary destinations;
- a credential broker that keeps provider secrets out of the browser, workspace, child environment, logs, and database;
- provider/account authentication and terms/eligibility checks for the exact auth mode;
- session/prompt lifecycle, event reconciliation, cancellation, crash recovery, and default-deny permission handling;
- security tests for DNS, redirects, alternate protocols, subprocesses, and network escape attempts.

Do not enable provider execution as part of documentation cleanup or UI polish.

### Later milestones

- Live provider integration after the security gate.
- Additional coding engines only after their official protocols and authentication modes are verified.
- Optional terminal improvements and cross-engine handoff after the first provider-backed workflow is stable.

## Development checks

```sh
python3 -m compileall -q ai_platform tests
python3 -m unittest discover -s tests -v
```

GitHub Actions also validates browser-module syntax. All changes require passing CI before merge.
