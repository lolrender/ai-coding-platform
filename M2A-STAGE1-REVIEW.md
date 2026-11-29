# M2A Stage 1 Review

Inspection-only review of the M1 repository against `M2A-IMPLEMENTATION-PLAN.md` Stage 1 and the file map. No application source, tests, dependencies, vendor assets, configuration, or planning documents were edited.

## Baseline

- `HEAD`: `23f57376b7ef45abdc185db8f09217e2451cf702` (`Build M1 secure local foundation`).
- Tracked working tree is clean. Only planning/review Markdown files are untracked.
- `python --version` and `python3 --version`: `3.14.8`.
- `git --version`: `2.56.0`.
- No `web/vendor/`, `ai_platform/git_service.py`, `checkpoints.py`, editor module, package manifest, lockfile, or dependency manifest.
- Database schema remains `SCHEMA_VERSION = 1`; no checkpoint table or migration.
- Repository-local Git user identity exists; no local `core.hooksPath`.

## Baseline Test Results

- Required baseline command:
  `python -m unittest discover -s tests -v`
  Result: 44 tests passed, 0 failures, 0 errors, 8.864s.
- Stage 1 gate command:
  `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v`
  Result: 44 tests passed, 0 failures, 0 errors, 8.879s.
- Compile gate:
  `PYTHONPYCACHEPREFIX=/tmp/opencode/m2a-stage1-pyc python -m compileall -q ai_platform tests`
  Result: exit 0. Bytecode was redirected outside the repository; no tracked or untracked repository files were created.

## Files Inspected

- `ai_platform/config.py`
- `ai_platform/security.py`
- `ai_platform/files.py`
- `ai_platform/http_server.py`
- `ai_platform/projects.py`
- `ai_platform/db.py`
- `ai_platform/__main__.py`
- `tests/__init__.py`
- `tests/test_http.py`
- `tests/test_paths.py`
- `tests/test_security.py`
- `tests/test_db.py`
- `tests/test_events.py`
- `web/index.html`
- `web/app.js`
- `web/api.js`
- `web/styles/base.css`, `web/styles/layout.css`, `web/styles/theme-dark.css`
- `M2A-IMPLEMENTATION-PLAN.md` sections 2, 3, 4.1, 4.8, 4.9, 6.4, 8 Stage 1, 9, and 11.
- Repository layout, `.gitignore`, and repository-local Git configuration.

## Current Interfaces and Constraints

- `Config` is a frozen, slotted dataclass. `data_dir` and `static_dir` are required; existing limits have defaults. `ServerHarness` constructs it with keyword overrides, so new limits must also have defaults.
- Existing limits are 64 KiB JSON body, 8 KiB URL, 4 KiB path, 1 MiB readable file, 2,000 directory entries, and 4 SSE clients. The global JSON body limit must remain unchanged.
- `AppError` currently accepts exactly `status`, `code`, and `message`. Existing tests inspect `status` and `code`; they do not assert an exact error-envelope key set.
- `_send_error()` currently emits only `error.code` and `error.message`. Conditional `details` serialization can preserve M1 shape when no details are present.
- `_read_json()` applies the global `max_json_body`; it has no route-specific limit parameter. A save-specific 8 MiB body reader must be added later without changing unrelated routes.
- `PROJECT_ROUTE` currently recognizes only `files`, `file`, and `open`. `PUT file` currently reaches the route and returns 405, matching the M1 test.
- `STATIC_FILES` is a fixed allowlist of existing M1 assets. Unknown paths return 404; no vendor directory exists.
- `relative_parts()` rejects absolute paths, NUL, traversal, empty segments, and `.git`; `canonical_project_path()` rejects symlinked roots and denied roots.
- `ProjectFiles` uses fd-relative, no-follow traversal and opens files read-only with `O_NOFOLLOW | O_NONBLOCK`. It has no write, ownership, fsync, or atomic-replace path.
- `ProjectStore.require()` exists and is the intended project lookup interface for file and Git routes.
- `tests.ServerHarness` starts a real loopback server and supplies login, CSRF, registration, raw-request, and SSE helpers. No separate Git fixture helper exists.

## Plan-to-Repository Comparison

No factual plan/repository mismatch was found in the inspected baseline or file map:

- Plan HEAD, version, test-count, route, static-allowlist, test-location, and module-state claims match the repository.
- The plan correctly describes `AppError` as lacking details, `_read_json()` as globally limited, and the error envelope as details-free.
- The plan correctly identifies the missing M2A interfaces: stat/hash, save, Git service, editor assets, and focused editor/Git tests.
- The Stage 1 work is not yet implemented: new `Config` limits, `AppError.details`, and conditional `details` serialization are absent. This is expected because this review is inspection-only.
- The plan's Stage 1 file-map item “conservative config-scan/read limits” has no corresponding named defaults in §4.9. This is a planning detail to resolve during Stage 1 implementation; it does not contradict the current repository.

## Risks to Carry Into Stage 2

1. New `Config` fields must have defaults so `Config(**overrides)` and `ServerHarness` continue to work.
2. `AppError.details` must default to `None`; `_send_error()` must omit the key entirely when absent, not emit `"details": null`.
3. Details must remain bounded and must not expose raw Git stderr, file content, or paths outside the project root.
4. A save-specific body limit must not alter `_read_json()` behavior for unrelated endpoints; use a separate read path or an explicit limit parameter.
5. The save primitive must not reuse the read helper as a write helper. `_open_file()` closes its directory descriptor, so Stage 2 needs a path that retains the directory fd for no-follow replacement and directory fsync.
6. The plan should settle concrete names/defaults for config-scan/read limits before Git Stage 6.
7. Existing M1 tests do not directly test optional `details` omission; add focused compatibility coverage when Stage 1 changes are implemented.

## Decision

**PASS for Stage 1 inspection.**

No plan/repository mismatch requires correction before proceeding to Stage 2. The planned Stage 1 code changes were intentionally not applied in this inspection-only review; apply them and rerun the Stage 1 gate before beginning Stage 2 implementation.
