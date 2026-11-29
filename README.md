# AI Coding Platform

A local-first coding workspace built with Python 3.14+ and browser-native HTML, CSS, and JavaScript. The application has no Python package dependencies or frontend build step.

## Product experience

A browser-first local coding workspace: the dashboard, project browser, editor, AI task/chat workspace, visual approvals, and Git/checkpoint views are the primary experience. The integrated terminal is optional and secondary; normal workflows must not require terminal interaction.

## Current capabilities

- Register local projects and browse their files.
- Edit supported text files with the vendored CodeMirror editor and conflict-aware saving.
- Inspect Git status, history, and diffs through bounded read-only operations.
- Create immutable, project-scoped Git checkpoints without changing the normal index, HEAD, branches, or tags.
- Preview checkpoint changes and perform guarded, selected-path restores with explicit per-path conflict approval.
- Inspect interrupted or partially completed restore operations and their recovery checkpoints.
- Create task records, save progress/context notes, and review persisted activity, run records, and approval history.
- Create isolated per-run workspaces, inspect changes, review them, apply selected changes, and inspect/finalize recovery data through the authenticated HTTP API.
- Use the OpenCode v1 HTTP/SSE client and a supervised runtime isolated with Bubblewrap, a private Unix-socket API bridge, credential-free child environment, and enforced resource limits. The runtime is not yet connected to task/run execution.

## Run locally

From the repository root:

```sh
python3 -m ai_platform
```

The server binds to loopback by default. Use the one-time startup token printed in the terminal to unlock the browser session. Keep the server local; do not expose it to a network.

## Checkpoint restore boundaries

Restore is a deliberate, multi-step operation:

- The app shows the checkpoint delta and affected paths before execution.
- Conflicting paths are skipped unless individually approved.
- A complete pre-restore checkpoint must be created and verified before any project file is changed.
- Restore does not change Git's index, HEAD, branch, tags, or commits.
- Recovery checkpoints protect supported working-tree file contents and modes; they do not preserve or reconstruct the staged/unstaged distinction.
- Unsupported paths, stale previews, incomplete checkpoints, and incomplete recovery coverage fail closed.

## Important execution boundary

The task UI currently manages plans, notes, and persisted history only. Saving a task does not launch an AI coding agent. The OpenCode v1 client and supervised process runtime are implemented, including filesystem/network isolation, a private Unix-socket API bridge, credential separation, and resource limits, but they are not connected to task/run execution. Outbound networking is intentionally blocked. Real provider execution remains disabled until a separately reviewed allowlisted egress and credential-broker design, session adapter, task/run integration, and cancellation/recovery flow are implemented and validated.

The workspace API is a backend capability. Changes are not written to a project merely because a task or workspace exists: the explicit review/apply flow is required, and recovery data must be handled before discard.

## Tests

The project uses the Python standard-library unittest runner:

```sh
python3 -m compileall -q ai_platform tests
python3 -m unittest discover -s tests -v
```

GitHub Actions runs the suite on Python 3.14. Its hosted Linux runner enables user namespaces inside the disposable CI VM because the Git process-supervision tests require them; the application itself continues to fail closed when those primitives are unavailable.
