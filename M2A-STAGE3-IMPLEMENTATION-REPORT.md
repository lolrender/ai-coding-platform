# M2A Stage 3 Implementation Report

Date: 2026-10-31

## Status
Implemented and verified. No commit created.

## Scope
HTTP surface for safe editor save/stat primitives per `M2A-STAGE3-IMPLEMENTATION-PLAN.md` (Stage 3). No plans/audits/reports/config/security helpers/unrelated files modified.

## Changed Files
- `ai_platform/http_server.py` - Added `FILE_STAT_ROUTE`, explicit `/api/projects/:id/file/stat` handling (GET only, 405 for others, auth required, handled before `PROJECT_ROUTE`), PUT handling for `/api/projects/:id/file` with origin/auth/csrf, separate `_read_save_body()` using `max_save_body` (8 MiB), schema validation for save body, `_handle_file_stat()`, `_handle_file_put()`.
- `tests/test_http.py` - Replaced PUT probe with PATCH in `ProjectApiTests.test_project_registration_lifecycle_and_mtime` (single M1 adaptation at actual location, test not renamed).

## Behavior Implemented
- `GET /api/projects/:id/file/stat` returns stat shape from plan §4.3, requires auth. Unsupported methods (including HEAD/OPTIONS) return 405 without invoking handlers.
- `PUT /api/projects/:id/file` reads path from query, requires origin/auth/csrf, uses save-specific 8 MiB limit (global 64 KiB unchanged), validates content-type/length/transfer-encoding, validates schema (`content`, `base_sha256` required; `resolution` must be `overwrite` if present; `mtime_ns` if present must be actual JSON integer - rejects booleans and floats, ignored, not passed to `save_text_file()`; unknown fields rejected). Calls `ProjectFiles.save_text_file()`.
- Error details serialized when present via existing `AppError.details` mechanism.
- Hardlink limitation preserved: detection only via existing Stage 2 verification (no prevention, no unsafe rollback).

## Test Results
| Command | Result |
| --- | --- |
| `python3 -m unittest tests.test_editor tests.test_http -v` | OK (59 tests) |
| `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events -v` | OK (37 tests) |
| `python -m compileall ai_platform tests` | OK |
| `python3 -m unittest discover -s tests -v` | OK (101 tests, 9.430s) |
| `git diff --check` | OK |

## Deviations / Limitations
- None. Implementation followed the amended plan exactly. Pre-existing modified files (`ai_platform/config.py`, `ai_platform/files.py`, `ai_platform/security.py`) were not touched. No new tests added in this step (plan allowed adding tests in HTTP/editor/git test modules if necessary; existing tests suffice and all pass). Same-UID hardlink race remains detection-only.
