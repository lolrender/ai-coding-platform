# Project Status and Next Steps

Audit date: 2026-11-25

## Repository state

- Branch: `master`
- HEAD: `23f57376b7ef45abdc185db8f09217e2451cf702` — `Build M1 secure local foundation`
- Recent history: only that M1 commit and `5b1af1d Initial project baseline` appear in the latest eight-commit query.
- The tree is not clean. The tracked modifications and untracked files below are existing work and were preserved. No source was changed as part of this audit.

Tracked modifications:

`ai_platform/config.py`, `db.py`, `events.py`, `files.py`, `http_server.py`, `projects.py`, `security.py`; `tests/test_db.py`, `test_events.py`, `test_http.py`; `web/app.js`, `web/index.html`.

Untracked planning and audit reports:

`M2-IMPLEMENTATION-PLAN.md`, `M2-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`, `M2A-AUDIT-REPORT.md`, `M2A-BLOCKER-FIX-PLAN.md`, `M2A-BLOCKER-FIX-REPORT.md`, `M2A-BLOCKER-RE-AUDIT.md`, `M2A-FINAL-SECURITY-AUDIT.md`, `M2A-FINAL-VERIFICATION.md`, `M2A-HARDLINK-FIX-REPORT.md`, `M2A-HARDLINK-PREVENTION-PLAN.md`, `M2A-IMPLEMENTATION-PLAN.md`, `M2A-ISSUE1-FIX-PLAN.md`, `M2A-ISSUE1-FIX-REPORT.md`, `M2A-ISSUE1-INVESTIGATION.md`, `M2A-PLAN-CORRECTIONS.md`, `M2A-STAGE1-FINAL-AUDIT.md`, `M2A-STAGE1-IMPLEMENTATION-REPORT.md`, `M2A-STAGE1-REVIEW.md`, `M2A-STAGE2-IMPLEMENTATION-REPORT.md`, `M2A-STAGE2-REVIEW.md`, `M2A-STAGE2-SECURITY-AUDIT.md`, `M2A-STAGE3-IMPLEMENTATION-PLAN.md`, `M2A-STAGE3-IMPLEMENTATION-REPORT.md`, `PASS3B-PART2-IMPLEMENTATION-PLAN.md`, `PASS3B-PART3-IMPLEMENTATION-PLAN.md`.

Untracked implementation and test work:

`ai_platform/agents.py`, `git_service.py`, `tasks.py`, `workspaces.py`; `tests/git_helpers.py`, `test_agents.py`, `test_editor.py`, `test_git.py`, `test_stage1.py`, `test_tasks.py`, `test_workspaces.py`; and the eight files under `web/vendor/` (CodeMirror assets, license/authors, and vendor notes/manifest).

This means the M2+ implementation is currently a large working-tree change, not committed history. Do not assume it is safely captured elsewhere.

## Completed milestones and present backend

Verified in the current tree:

- **M1 local foundation:** project registration, local authentication/session, filesystem listing and safe text-file operations, event transport, and local web app are wired through `ai_platform/__main__.py` → `create_server()` in `ai_platform/http_server.py`.
- **M2.1 execution gate:** prior project status records NO-GO. Real provider execution is not wired into server startup or HTTP routes.
- **M2.2 provider-neutral contract:** `ai_platform/agents.py` defines normalized provider/session/capability/event types and a deterministic in-process fake adapter. Task persistence stores generic provider/session metadata and normalized events. The fake adapter has no filesystem or process access. Cancellation is explicitly a request; the fake result does not claim process termination.
- **M2.3 workspaces:** `ai_platform/workspaces.py` provides run-scoped copied workspaces, baseline manifests, bounded copying, change scans, and guarded cleanup/recovery markers. Its manifest records schema, project/run IDs, state/timestamps, byte/file counts, project-root identity, baseline entries, and unsupported entries. Traversal uses directory descriptors and no-follow opens; copies avoid hardlinks.
- **M2.4A review/apply backend:** current untracked workspace code also contains `review_changes`, `apply_changes`, and read-only `inspect_recovery`. Review compares baseline, live original, and workspace; categorizes added/modified/deleted/conflicted/unsupported/unchanged paths; fingerprints entries; and binds a review to project/run/workspace. Apply rechecks selected paths and associations, accepts only explicit clean regular-file changes, and records backups and per-path journal outcomes. It does not roll back or discard automatically.
- **Editor/Git work:** current modified/untracked code includes safe text saving, file-stat checks, local Git status/log/diff service, and HTTP support for those capabilities. Git integration is optional for a project; workspace copying also supports non-Git projects.

The current HTTP server does **not** wire `WorkspaceService` or expose workspace review/apply/recovery/discard routes. Task/run/context/approval/event APIs exist, but there is no UI task creation or run monitoring flow. No real provider adapter exists.

## Tests and verification

The prior resumption handoff reports 28 focused workspace tests and 275 tests passing in full discovery, plus `py_compile` on workspace code/tests. Those results were not rerun in this audit. This audit was read-only and skipped test execution. Historical M2A reports show older counts (up through 101); those are not the latest result for the present tree. Current test modules include workspace, agent-contract, task, editor, Git, HTTP, persistence, event, and security/path coverage.

## What a user can do today

If launched with `python3 -m ai_platform`, the user gets a loopback web app and a one-time startup token. The visible UI supports registering a directory, browsing files, reading and editing supported text files, saving with conflict checks, and viewing the available local Git status/log/diff information. It uses bundled CodeMirror assets. The UI itself still labels the experience “M1” and “Local editor. No terminal, search, or agents.”

The user cannot yet create/monitor tasks in the UI, select an agent, see provider activity/approvals, review workspace diffs, apply selected changes, inspect recovery, or continue a task across providers through the app. The fake adapter is a contract/test aid, not an AI agent. The backend workspace/apply APIs are not reachable through HTTP.

## Product and architecture assessment

The current backend direction is compatible with a project- and provider-neutral platform: arbitrary registered directories, Git-optional workspace support, generic task/run/context records, and a provider protocol with explicit capabilities. M2.4A operates on ordinary files rather than Git reset/restore.

Risks to watch:

- `PLAN.md` contains provider-specific milestone planning, including OpenCode and named future providers. Keep these as adapter sequencing only; provider IDs, lifecycle assumptions, credentials, and UI flows must not become core task/run concepts.
- The frontend selects syntax support for JavaScript and Python, with plain text fallback. Do not let this editor convenience become a supported-language restriction.
- Keep task context and handoff records platform-owned and provider-neutral. Provider session IDs/metadata should remain optional adapter data.
- Workspace APIs currently live outside server construction; future wiring should keep the service boundary and avoid pushing filesystem mutation logic into HTTP handlers or UI code.

## Security status and known limits

Real provider execution remains disabled.

- **Network namespace:** the earlier M2.1 feasibility check reported Bubblewrap network namespace creation failing with `Operation not permitted`. This was not retested in this audit. Never fall back to unrestricted host networking.
- **ACP listener:** containment/exposure for an OpenCode ACP listener remains unresolved; do not start ACP or another provider process.
- **Credentials:** isolation of provider credentials from agents remains unproven. No credentials should be passed to an agent until a separately verified boundary exists.
- **Process supervision/cancellation:** the provider interface distinguishes a cancellation request from confirmed termination, but there is no real agent process supervisor. Git subprocess controls, where implemented, do not prove provider process supervision.
- **Filesystem confinement:** workspaces are copied; review/apply uses descriptor-relative, no-follow operations, private per-run journal/backups, revalidation, same-directory temporary replacements, and result checks. Tests support these implemented paths, but this is not a hostile same-user security boundary.
- **Same-user races:** concurrent same-user processes can still race filesystem checks and mutations. Do not claim perfect race exclusion or atomic compare-and-swap.
- **Partial apply/recovery:** apply is multi-file and explicitly non-atomic. Journal entries and backups persist; recovery inspection is read-only. There is no recovery-finalization operation, and discard refuses to remove a workspace with an apply journal. Interrupted or uncertain operations need manual handling; do not automatically restore backups over files that may have changed.
- **Journal/review persistence:** review approval signatures use a process-lifetime secret, so an old review will not survive a service restart as valid approval; request a fresh review. Journal integrity checks detect corruption but do not make storage tamper-proof against the same OS user.

## Recommended order and roadmap

1. **Next: explicit recovery finalization backend.** Define a narrow, explicit finalization rule that verifies journal integrity, all intended resulting path states, backup integrity/availability where needed, and absence of temporary files before removing recovery data. Decide how an operator resolves genuinely uncertain outcomes; never restore automatically. Add focused tests before exposing apply over HTTP.
2. **HTTP integration.** Wire `WorkspaceService` in `create_server()` and add authenticated, origin/CSRF-protected endpoints for inspect/review, selected apply, recovery inspection/finalization, and safe discard. Test malformed inputs, stale reviews, partial failures, and every route’s access controls. Keep workspace operations out of handler logic.
3. **Frontend review.** Add task/run and workspace navigation, file-level diff/review, explicit selected-path apply, progress/recovery states, and an intentional discard flow. Show conflicts/unsupported changes as non-applicable. Keep language syntax optional.
4. **Agent-workspace UX design.** Define provider-neutral task/run controls, normalized events, approval presentation, context/handoff, and recovery states before adding provider-specific UI.
5. **Provider readiness gate.** Independently solve and verify network isolation, ACP/listener containment, credential isolation, process supervision/cancellation, filesystem boundaries, and fail-closed behavior. Run adversarial tests and an independent security review. Only then make a separate provider-integration decision. Keep real execution disabled until that gate passes.

Minimum path to a genuinely usable AI development platform: finish recovery handling; expose and test task/run/workspace APIs; build task creation, monitoring, approval, review, and recovery UI; then pass the independent execution security gate and integrate one provider behind the neutral adapter. Multi-provider handoff/failover comes after at least two adapters are independently verified.

## Suggested next implementation prompt

> Implement the next backend-only milestone: explicit, safe finalization of M2.4A workspace recovery data. First inspect the current tree and preserve all existing work. Add a `WorkspaceService` finalization operation that validates the run/project association, journal integrity, observed final path states, backup integrity, and absence of apply temporary files before removing journal/backups. Refuse finalization when any path is uncertain or required recovery evidence is missing; do not restore files automatically. Define and test how completed and partially applied journals can be explicitly finalized without overwriting concurrent project changes. Add focused tests in `tests/test_workspaces.py` for completed apply, partial apply, uncertain/concurrently changed files, corrupted journal/backups, leftover temps, and safe discard after successful finalization. Do not add HTTP routes/UI, provider execution, migrations, dependencies, or commits. Run focused workspace tests, report race limits, and stop for review.

## Audit scope

Inspected branch/HEAD/status/history, server entry point/wiring, workspace/task/agent/project/file implementations, relevant tests, frontend entry files, and planning/security reports. No source files were changed. Tests and runtime/server startup were not run during this audit.
