# AI Coding Platform

A local-first, browser-first coding workspace built with Python 3.14+ and browser-native HTML, CSS, and JavaScript. It has no Python package dependencies or frontend build step.

## What works today

- Register local projects and browse/edit supported text files.
- Inspect Git status, history, and diffs through bounded read-only operations.
- Create immutable project-scoped checkpoints and perform guarded, selected-path restores with explicit conflict approval and recovery checkpoints.
- Create tasks, save context notes, and inspect activity, run history, and approval history.
- Create a per-run copy of a project, start and stop a supervised OpenCode runtime inside the isolated workspace, and inspect workspace changes.
- Review workspace changes, select individual clean paths, and explicitly confirm applying those paths back to the registered project.
- Keep task/run and workspace state visible in the browser; the integrated terminal is optional and secondary.

## Important current limitation

This is **not yet a live AI coding agent release**. The OpenCode runtime can be started and stopped for a task run, but the platform does not submit prompts to a model or enable provider network access. The runtime is intentionally credential-free and network-isolated. Provider execution remains disabled until a separately reviewed provider egress and credential-broker design, provider/session integration, cancellation/recovery handling, and security validation are completed.

Creating a task or run record does not itself cause AI coding. Starting OpenCode currently validates and runs the isolated local runtime; it does not contact a model. Workspace changes are copied back only through the explicit review and selected-apply flow. No automatic project writes occur.

## Run locally

From the repository root:

```sh
python3 -m ai_platform
```

The server binds to loopback by default. Use the one-time startup token printed in the terminal to unlock the browser session. Do not expose the server to a network.

## Security boundaries

- Keep the server loopback-only.
- OpenCode runs in a Bubblewrap-isolated workspace with outbound networking blocked and a credential-free child environment.
- Missing required isolation or resource-control primitives must fail closed.
- Workspace apply is guarded by signed review state, stale-state checks, path validation, and recovery journaling.
- Checkpoint restore requires a fresh preview, explicit conflict choices, and a verified pre-restore checkpoint.
- Never treat OpenCode's own permission UI as an operating-system security boundary.

## Tests

```sh
python3 -m compileall -q ai_platform tests
python3 -m unittest discover -s tests -v
```

GitHub Actions also checks browser-module syntax on Python 3.14.
