# M2A Stage 3 Implementation Plan

**Status:** Planning only. Not approved for implementation.  
**Milestone:** M2A Stage 3 only. This does not authorize M2B, checkpoints, restore, terminal, agents, or search.  
**Repository baseline:** `23f5737` (`Build M1 secure local foundation`), current working tree modified only by unrelated pre-existing changes (see git status).  
**Date prepared:** 2026-10-31  
**Runtime inspected:** Python 3.14.8, Git 2.56.0, Linux, no Node/npm dependency.

This document is a plan. It does not modify application source, tests, configuration, dependencies, or any existing planning document. No implementation commands were run while preparing it.

---

## 1. Purpose and Scope

### 1.1 Purpose
Stage 3 is the HTTP surface for the safe editor save/stat primitives that were implemented in Stage 2 (M2A). It exposes `GET file/stat` and `PUT file` with the correct limits, validation, auth/CSRF/Origin enforcement, error serialization with optional `details`, and the required M1 regression adaptation. This matches the master plan: `M2A-IMPLEMENTATION-PLAN.md` §8 Stage 3.

### 1.2 In scope
1. Add `GET /api/projects/:id/file/stat` route and handler.
2. Add `PUT /api/projects/:id/file` route and handler.
3. Enforce save-only body cap (`max_save_body`, 8 MiB) checked from `Content-Length` before reading; keep global `max_json_body` (64 KiB) unchanged for other endpoints.
4. Enforce `Content-Type: application/json`, unknown-field rejection, and strict request schema for save.
5. Wire `ProjectFiles.stat_text_file()` / `save_text_file()` through `http_server.py`.
6. Apply the single documented M1 adaptation in `tests/test_http.py` (replace the `PUT file` 405 probe with an unsupported method that still rejects and confirms no write occurred). Use the actual repository location: `tests/test_http.py::ProjectApiTests::test_project_registration_lifecycle_and_mtime`.
7. Add/update HTTP-level tests as needed in `tests/test_editor.py` or `tests/test_http.py` only if strictly necessary to verify routing/security; prefer `tests/test_editor.py` for save semantics.
8. Preserve all M1 behavior and security checks.

### 1.3 Explicitly excluded from Stage 3
- Editor UI wiring (Stage 5), CodeMirror vendoring (Stage 4), Git routes/UI (Stages 6-8).
- Checkpoints/restore, terminal/agent/search, framework/bundler/npm.
- Schema changes.
- Changing existing M1 tests except the single adaptation above.
- Claiming complete prevention of the same-UID hardlink race (detection only; see §2.4).

---

## 2. Architecture and Constraints

### 2.1 Authoritative sources
- `PLAN.md` (master, milestones/gates)
- `M2A-IMPLEMENTATION-PLAN.md` (authoritative M2A plan; Stage 3 defined at §8 Stage 3)
- `M2A-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`
- `M2A-STAGE2-SECURITY-AUDIT.md`, `M2A-BLOCKER-RE-AUDIT.md`, `M2A-ISSUE1-FIX-REPORT.md`
- `M2A-FINAL-SECURITY-AUDIT.md`, `M2A-HARDLINK-FIX-REPORT.md`, `M2A-HARDLINK-PREVENTION-PLAN.md`

### 2.2 Existing decisions to preserve
- Loopback-only, Host/Origin/CSRF/session on mutations.
- fd-relative, no-follow traversal; `.git` blocked; symlink rejection.
- `AppError` with optional `details`; serialize `details` only when present.
- Global JSON body limit unchanged; save uses separate `max_save_body`.
- Save transaction semantics from Stage 2 (revalidation before replace, post-replace verification, no rollback on post-replace failure).
- M1 test adaptation only where specified.

### 2.3 Hardlink limitation (must account for)
- Complete prevention of same-UID hardlink race is not possible (`M2A-HARDLINK-PREVENTION-PLAN.md`).
- Detection is implemented: `_verify_replacement()` checks `st_nlink == 1` and returns `500 file_write_failed` on failure (post-replacement). No rollback.
- Stage 3 must not claim prevention; error behavior remains `file_write_failed` with no unsafe rollback.

### 2.4 Ambiguities/contradictions identified
- **M1 test location**: `M2-REVIEW.md` §9 states `PUT file` 405 is in `tests/test_http.py::test_file_limits_and_read_only_routes`, but actual repo has it in `tests/test_http.py::ProjectApiTests::test_project_registration_lifecycle_and_mtime` at ~line 137-143. The plan says "actual repository wins" and to adapt at the actual location without renaming the test. **This is the only M1 change.**
- **Route regex**: `PROJECT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})(?:/(files|file|open))?$")` currently matches `files`, `file`, `open`. Adding `stat` requires extending the regex or adding explicit routing before/within the match. Must not break existing routes.
- **Body limit routing**: `PUT file` needs 8 MiB limit while other JSON endpoints keep 64 KiB. The limit check must be applied per-route before reading body.
- **Error details**: Save conflicts require `details` with `current_sha256`, `current_mtime_ns`, `current_size`. `AppError.details` exists (added in Stage 1); serialization must only include when present.

No other ambiguities identified that require guessing; follow the plan as written.

---

## 3. Exact Files to Create or Modify

### 3.1 Modify
| File | Changes |
|---|---|
| `ai_platform/http_server.py` | Extend `PROJECT_ROUTE` to include `stat` (or handle explicitly). Add `GET /api/projects/:id/file/stat` handling. Add `PUT /api/projects/:id/file` handling with Origin/auth/CSRF, save-only body cap (`max_save_body`), JSON validation, schema validation, call `ProjectFiles.stat_text_file()` / `save_text_file()`. Serialize `AppError.details` when present. |
| `ai_platform/config.py` | Already has `max_save_body` (added earlier) — verify present; if missing, add per plan (Stage 1). Do not change other limits. |
| `ai_platform/security.py` | Already has `AppError.details` — verify; do not change path helpers. |
| `tests/test_http.py` | Replace `PUT file` 405 probe in `ProjectApiTests.test_project_registration_lifecycle_and_mtime` with an unsupported method (e.g. `PATCH`) that still rejects with 405 and confirms no write occurred (bytes/mtime unchanged). Do not rename test, do not change other assertions. |

### 3.2 Create
None required for Stage 3 per plan.

### 3.3 Must not change
- `ai_platform/files.py` (already complete for Stage 2)
- `ai_platform/db.py`, `ai_platform/events.py`, `ai_platform/sse.py`, `ai_platform/projects.py`, `ai_platform/__main__.py`
- `web/*` (Stages 4-5)
- `ai_platform/git_service.py` (Stage 6)
- All planning/audit/report documents
- Schema/version, checkpoints, terminal/agent/search

---

## 4. API Routes, Request/Response, Validation, Security, Error Handling

### 4.1 Route matching
**Critical correction (verified against source):** The requested endpoint is `/api/projects/:id/file/stat` (a subpath under `file`), not `/api/projects/:id/stat`. The current `PROJECT_ROUTE` is `r"^/api/projects/([0-9a-f]{32})(?:/(files|file|open))?$"` which only matches a single suffix segment - it will **not** match `/file/stat`. 

**Method dispatch (verified):** `PlatformRequestHandler` defines `do_GET`, `do_POST`, `do_DELETE`, `do_PUT`, `do_PATCH`, `do_OPTIONS`, `do_HEAD` all calling `_dispatch(method)`. `_dispatch()` calls `_validate_target()` then `_route(method)`. BaseHTTPRequestHandler would return 501 for unimplemented methods, but all of these are implemented and reach `_route()`. Therefore `OPTIONS` and `HEAD` reach `_route()` like other methods.

**Placement (verified):** In `_route()`, static files are checked first (lines ~163-167). API routes follow in order. The `PROJECT_ROUTE.match()` happens at line ~208. We must handle `/file/stat` **before** `PROJECT_ROUTE.match()` so it cannot fall through.

**Recommended design:**
```python
FILE_STAT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/file/stat$")

def _route(self, method: str) -> None:
    path = self._parsed.path
    if path in STATIC_FILES:
        if method != "GET":
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
        self._serve_static(path)
        return
    # ... other routes ...
    
    stat_route = FILE_STAT_ROUTE.match(path)
    if stat_route:
        project_id = stat_route.group(1)
        if method != "GET":
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
        self._require_auth()
        self._handle_file_stat(project_id)
        return
    
    route = PROJECT_ROUTE.match(path)
    if route:
        ...
```

**Method handling for stat route:** Only `GET` is allowed. All other methods (PUT, POST, PATCH, DELETE, OPTIONS, HEAD, etc.) must return `405 method_not_allowed` **without** invoking the stat handler or save handler, because they reach `_route()`. The check must happen in the stat route branch before calling auth/handler.

Must preserve all existing routes unchanged. Tests must cover exact path `/api/projects/:id/file/stat`, invalid paths like `/api/projects/:id/stat` (should 404), and ensure `/api/projects/:id/file` still works. Tests must cover unsupported methods on `/file/stat` including OPTIONS and HEAD if they reach routing. If any method does not reach `_route()`, that would need separate handling, but based on source inspection all implemented methods reach `_route()`.

### 4.2 GET /api/projects/:id/file/stat
- Auth required.
- Query: `path` (required). Use `self._query_value("path", "")`.
- Call `self._project_files(project_id).stat_text_file(relative_path)`.
- Return 200 with JSON as specified in M2A plan §4.3.
- Errors use existing mapping (400/403/404/413/415 as appropriate).

**Exact stat response shape (from M2A-IMPLEMENTATION-PLAN.md §4.3):**
```json
{
  "path": "src/app.py",
  "size": 1234,
  "mtime_ns": 1720000000000000000,
  "sha256": "<64 lowercase hex or null>",
  "kind": "text",
  "editable": true
}
```
`kind`: `"text"` | `"binary"` | `"oversized"`. `sha256` may be `null`. `editable` true only for text files within limits.

### 4.3 PUT /api/projects/:id/file
- Origin required, auth required, CSRF required (mutation order).
- **Relative file path:** Supplied via query parameter `path` (same as `GET /api/projects/:id/file`), e.g. `PUT /api/projects/:id/file?path=src/app.py`. The handler must use `self._query_value("path", "")` and pass it to `ProjectFiles.save_text_file(relative_path, ...)`. This matches the existing pattern for file operations and the plan.
- **Request body limit:** `max_save_body` (8 MiB). Must be enforced separately from `max_json_body` (64 KiB). 
- Body handling details (see §4.4):
  - Check for `Transfer-Encoding` header - if present, reject with `400 unsupported_transfer_encoding`.
  - Get all `Content-Length` headers via `get_all()` - must have exactly one. If 0 -> `411 content_length_required`. If >1 -> `411 content_length_required` (per existing behavior; must not change).
  - Parse length as int; if ValueError -> `400 invalid_content_length`. If < 0 -> `400 invalid_content_length`.
  - If length > `self.server.config.max_save_body` -> `413 body_too_large` (use save-specific limit).
  - Check `Content-Type`: split on `;`, strip, lowercase - must equal `application/json`. If not -> `415 unsupported_media_type`.
  - Read exactly `length` bytes with `self.rfile.read(length)`. If `len(raw) != length` -> `400 incomplete_body`.
  - Decode as UTF-8 and parse JSON; if decode/json error -> `400 invalid_json`. If not object -> `400 invalid_json`.
- **Request schema (from M2A-IMPLEMENTATION-PLAN.md §4.4):**
```json
{
  "content": "new file text",
  "base_sha256": "<64 lowercase hex>",
  "mtime_ns": 1720000000000000000,
  "resolution": "overwrite"
}
```
- `content`: required, string. Must not contain NUL (`\x00`) - enforce server-side (ProjectFiles also enforces). 
- `base_sha256`: required, exactly 64 lowercase hexadecimal characters.
- `mtime_ns`: **optional, informational only. Never the sole conflict check.** The authoritative plan states this is informational only and not used as the sole conflict check. `ProjectFiles.save_text_file()` does not accept `mtime_ns` as a parameter (signature is `save_text_file(self, relative_path, content, base_sha256, resolution=None)`). Therefore `mtime_ns` must **not** be passed to `save_text_file()`. 
  - **Strict validation if present:** Must be an actual JSON integer. Reject booleans (`true`/`false`) - in Python `bool` is subclass of `int` so `isinstance(True, int)` returns True; must check `type(value) is int and not isinstance(value, bool)`. Reject floating-point numbers (e.g., `123.0` parsed as float by json.loads in some cases, or `123.5`). Reject non-integers with `400 invalid_json` or appropriate error.
  - Do not pass it to `save_text_file()` or use it for concurrency checks.
- `resolution`: optional, if present must be exactly `"overwrite"`.
- Reject unknown fields.
- **Call:** `self._project_files(project_id).save_text_file(relative_path, payload["content"], payload["base_sha256"], payload.get("resolution"))` (passing None if absent).

**Exact save success response (from M2A-IMPLEMENTATION-PLAN.md §4.4):**
```json
{
  "path": "src/app.py",
  "size": 1234,
  "sha256": "<new 64 hex>",
  "mtime_ns": 1720000000000000000
}
```

**Exact conflict response:**
```json
{
  "error": {
    "code": "file_conflict",
    "message": "The file changed on disk since it was loaded.",
    "details": {
      "current_sha256": "<64 hex>",
      "current_mtime_ns": 1720000000000000000,
      "current_size": 1234
    }
  }
}
```
Other save errors: `file_identity_changed` (409), `file_write_failed` (500), `file_too_large` (413), `binary_file`/`unsupported_encoding` (415), various 400s. All must use existing error envelope; include `details` only if present.

### 4.4 Body handling details
The existing `_read_json()` in `http_server.py:270-296`:
- Rejects `Transfer-Encoding` if present (line 271-272)
- Requires exactly one `Content-Length` header via `get_all()` (273-276)
- Parses as int, rejects negative/invalid (277-282)
- Checks against `self.server.config.max_json_body` (282-283) - **this is the global limit**
- Validates `Content-Type` starts with `application/json` (284-286)
- Reads exactly `length` bytes, checks `len(raw) != length` -> `incomplete_body` (287-289)
- Parses JSON, requires object (290-298)

**For PUT /api/projects/:id/file (save), we cannot use `_read_json()` directly because it enforces `max_json_body` (64 KiB).** We need a separate method for save body reading, e.g. `_read_save_body()` or inline logic in `_handle_file_put()`.

Requirements for save body reading:
1. Check `Transfer-Encoding` first - if present -> `400 unsupported_transfer_encoding` (same as before)
2. Get `Content-Length` headers with `get_all()` - if not exactly 1 -> `411 content_length_required`
3. Parse integer; ValueError -> `400 invalid_content_length`; negative -> `400 invalid_content_length`
4. **Check against `self.server.config.max_save_body` (8 MiB), NOT `max_json_body`**. If > max_save_body -> `413 body_too_large`
5. Check `Content-Type` (split on `;`, strip, lowercase) == `application/json` -> else `415 unsupported_media_type`
6. Read exactly `length` bytes with `self.rfile.read(length)`. If incomplete -> `400 incomplete_body`. Must handle short reads correctly.
7. Decode as UTF-8, parse JSON; decode/json errors -> `400 invalid_json`. Must be object -> `400 invalid_json`.
8. Do **not** change global `max_json_body` behavior for any other endpoint.

This preserves all existing checks and only overrides the size limit for the save endpoint.

### 4.5 Security order
Must happen in this order (as per existing patterns):
1. `_dispatch()` catches errors, calls `_validate_target()` which validates URL length, parses target, checks Host header via `validate_host()`
2. `_route()` dispatches
3. For mutations (PUT): `_require_origin()` first? Or check auth/csrf? Looking at existing: `POST /api/projects` does `_require_origin()`, `_require_auth()`, `_require_csrf()`, then handler. `DELETE` same. `POST /api/projects/:id/open` same. So order is: origin, auth, csrf.
4. Then read and validate body with save-specific limits
5. Then call handler

All existing M1 security behavior must be preserved.

### 4.6 Error serialization
Update `_send_error()` to include `details` when present:
```python
error_payload: dict[str, object] = {"code": error.code, "message": error.message}
if error.details is not None:
    error_payload["details"] = error.details
self._send_json(error.status, {"error": error_payload})
```
Preserve existing behavior when details absent. `AppError` already has `details` field (Stage 1).

---

## 5. Implementation Steps (Small, Testable)

### Step 1: Verify prerequisites
- Confirm `max_save_body` in `Config` (exists).
- Confirm `AppError.details` exists.
- Confirm `ProjectFiles.stat_text_file()` and `save_text_file()` exist and work (Stage 2 complete).
- Run baseline tests.

### Step 2: Extend routing in http_server.py
- Add explicit handling for `GET /api/projects/:id/file/stat` **before** `PROJECT_ROUTE.match()`. Use regex like `re.compile(r"^/api/projects/([0-9a-f]{32})/file/stat$")` or string check.
- In `_route()`, check for stat path first: if matches, extract project_id, require auth, call `_handle_file_stat(project_id)`.
- Handle `PUT` on `/api/projects/:id/file` via existing `PROJECT_ROUTE` (suffix is `file`) or ensure routing works. `PROJECT_ROUTE` currently matches suffix `file` for any method? Looking at current code: for suffix `file` and method `GET` it calls `_handle_file(project_id)`. We need to add handling for `suffix == "file"` and method `PUT`.
- Add helper methods `_handle_file_stat()` and `_handle_file_put()`. Must not change behavior for existing routes.

### Step 3: Implement stat handler
```python
def _handle_file_stat(self, project_id: str) -> None:
    browser = self._project_files(project_id)
    relative_path = self._query_value("path", "")
    self._send_json(200, browser.stat_text_file(relative_path))
```
Route this before `PROJECT_ROUTE.match()` using a dedicated regex for `/file/stat`. For non-GET methods on the stat route, raise `405 method_not_allowed` in the stat route branch before calling auth/handler.

### Step 4: Implement PUT handler with save cap
Add method to read save body with `max_save_body`:
```python
def _read_save_body(self) -> dict[str, object]:
    if self.headers.get("Transfer-Encoding"):
        raise AppError(400, "unsupported_transfer_encoding", "Transfer-Encoding is not supported.")
    lengths = self.headers.get_all("Content-Length") or []
    if len(lengths) != 1:
        raise AppError(411, "content_length_required", "A single Content-Length header is required.")
    try:
        length = int(lengths[0])
    except ValueError as exc:
        raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.") from exc
    if length < 0:
        raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.")
    if length > self.server.config.max_save_body:
        raise AppError(413, "body_too_large", "The request body is too large.")
    content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise AppError(415, "unsupported_media_type", "The request body must be application/json.")
    raw = self.rfile.read(length)
    if len(raw) != length:
        raise AppError(400, "incomplete_body", "The request body was incomplete.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(400, "invalid_json", "The request body is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise AppError(400, "invalid_json", "The request body must be a JSON object.")
    return payload
```

In `_route()`, when suffix is `file` and method is `PUT`:
1. `_require_origin()`
2. `_require_auth()`
3. `_require_csrf()`
4. Call `_handle_file_put(project_id)`

In `_handle_file_put()`:
- Get relative path from query: `relative_path = self._query_value("path", "")`
- Read body with `_read_save_body()`
- Validate schema:
  - `content` must be str
  - `base_sha256` must be str of length 64 and all hex lowercase
  - if `mtime_ns` present, must be int (validate type but do not pass to save)
  - if `resolution` present, must be `"overwrite"`
  - reject unknown fields
- Call `self._project_files(project_id).save_text_file(relative_path, content, base_sha256, resolution)`
- Send 200 with result

### Step 5: Update error serialization for details
Modify `_send_error()` to include details when present:
```python
error_payload: dict[str, object] = {"code": error.code, "message": error.message}
if error.details is not None:
    error_payload["details"] = error.details
self._send_json(error.status, {"error": error_payload})
```
Preserve existing behavior when details absent.

### Step 6: Apply M1 test adaptation
In `tests/test_http.py` `ProjectApiTests.test_project_registration_lifecycle_and_mtime` (actual location), replace the `PUT file` 405 probe with e.g. `PATCH`:
```python
file_path = self.project_path / "readme.txt"
before_bytes = file_path.read_bytes()
before_mtime = file_path.stat().st_mtime_ns
attempt_write = harness.request(
    "PATCH",
    f"/api/projects/{project['id']}/file?path={quote('readme.txt')}",
)
self.assertEqual(attempt_write.status, 405)
self.assertEqual(file_path.read_bytes(), before_bytes)
self.assertEqual(file_path.stat().st_mtime_ns, before_mtime)
```
Do not rename the test. Do not change other assertions.

### Step 7: Test and verify
Run focused tests, full suite, compileall, diff-check.

---

## 6. Required Tests

### 6.1 HTTP routing/security tests (add to tests/test_http.py or use existing)
- `GET /api/projects/:id/file/stat` returns correct shape for text/binary/oversized, requires auth
- `GET /api/projects/:id/stat` returns 404
- Unsupported methods on `/api/projects/:id/file/stat` (PUT, POST, PATCH, DELETE, OPTIONS, HEAD) return 405 without invoking handlers (all reach `_route()`)
- `PUT /api/projects/:id/file` requires origin/auth/csrf
- `PUT file` rejects wrong content-type, transfer-encoding, multiple content-length
- `PUT file` enforces 8 MiB limit (413)
- `PUT file` validates schema (missing fields, wrong types, unknown fields, invalid base_sha256, invalid resolution)
- `PUT file` rejects boolean `mtime_ns` (`true`/`false`) and float `mtime_ns`
- `PUT file` accepts integer `mtime_ns` if present but ignores it (does not pass to save)
- Path supplied via query parameter

### 6.2 Save semantics (covered by tests/test_editor.py already)
Existing tests cover conflicts, identity changes, verification failures, etc. HTTP layer should propagate correctly.

### 6.3 Regression
- All existing HTTP tests pass (except the single adapted test)
- M1 security/path tests pass
- Full suite passes

---

## 7. Resource and Performance Considerations (Chromebook)
- No new dependencies
- Use existing fd-relative operations
- Body reading limited to 8 MiB max for save only
- No new background threads
- Static asset allowlist unchanged
- Keep response sizes minimal

---

## 8. Dependencies
None. Use Python 3.14 stdlib only.

---

## 9. Acceptance Criteria

- [ ] `GET /api/projects/:id/file/stat` works at exact path, returns correct schema, requires auth; `/api/projects/:id/stat` returns 404
- [ ] Unsupported methods (PUT, POST, PATCH, DELETE, OPTIONS, HEAD) on `/api/projects/:id/file/stat` return 405 without invoking stat or save handler (all reach `_route()`)
- [ ] `PUT /api/projects/:id/file` works with path in query, enforces all validations, requires origin/auth/csrf in correct order
- [ ] Save-only 8 MiB limit enforced via separate reader; global 64 KiB unchanged for other endpoints
- [ ] Duplicate/malformed Content-Length, Transfer-Encoding, short reads, invalid Content-Type handled correctly
- [ ] `mtime_ns` if present must be actual JSON integer (reject booleans and floats), ignored, not passed to save
- [ ] Boolean `mtime_ns` (`true`/`false`) and float `mtime_ns` rejected
- [ ] Conflict returns `file_conflict` with details
- [ ] Identity changes return `file_identity_changed`
- [ ] Post-replace verification failures return `file_write_failed` (no rollback)
- [ ] Hardlink detection post-replacement still returns `file_write_failed` (detection only, no prevention claimed)
- [ ] M1 test adapted at correct location (`ProjectApiTests.test_project_registration_lifecycle_and_mtime`) without renaming
- [ ] Tests for exact stat path, invalid neighbor paths, and unsupported methods on stat route (including OPTIONS/HEAD)
- [ ] All tests pass
- [ ] Only `ai_platform/http_server.py` and `tests/test_http.py` modified
- [ ] No planning/audit/report documents modified
- [ ] `compileall` and `git diff --check` pass

---

## 10. Verification Commands
```sh
python3 -m unittest tests.test_editor tests.test_http -v
python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events -v
python3 -m compileall ai_platform tests
python3 -m unittest discover -s tests -v
git diff --check
git status --short
```

---

## 11. Implementation Notes
- When reading body for PUT, be careful about content-length vs actual bytes
- For save cap, must use separate reader (not `_read_json()`) because it enforces global `max_json_body`
- Route order: check static files first, then specific API routes like `/file/stat`, then `PROJECT_ROUTE` match
- Ensure CSRF/origin/auth checked before reading large body
- The `/file/stat` path must be handled explicitly (not via the existing suffix regex)
- Error details serialization must be backward compatible

## 12. Corrections Made (Review Findings Addressed)

1. **ROUTING**: Changed from extending `PROJECT_ROUTE` suffix to explicit handling of `/api/projects/:id/file/stat` before regex match (verified against actual `_route()`). Only GET allowed on stat route; PUT/POST/PATCH/DELETE/etc return 405 without invoking handlers. `/api/projects/:id/stat` returns 404. Added tests for exact path, invalid neighbors, and unsupported methods on stat route.
2. **PUT REQUEST CONTRACT**: Clarified relative path comes from query parameter `path` (same as GET). Inspected `ProjectFiles.save_text_file()` signature - takes `(relative_path, content, base_sha256, resolution=None)`, no `mtime_ns`. `mtime_ns` optional/informational only per plan §4.4; if present must be actual JSON integer (reject booleans and floats), validated but not passed to save, no concurrency checks.
3. **RESPONSE CONTRACTS**: Added exact stat response shape from §4.3 and save success/conflict shapes from §4.4.
4. **BODY HANDLING**: Documented existing `_read_json()` behavior, specified need for separate `_read_save_body()` using `max_save_body` (not `max_json_body`), handled duplicate/malformed Content-Length, Transfer-Encoding, short reads, invalid Content-Type.
5. **SECURITY**: Confirmed Host validation in `_validate_target()`, then origin/auth/csrf for mutations in correct order, then body limits. Preserved all M1 behavior.

## 13. Remaining Uncertainties

None. All items verified against actual source (`_route()`, `_dispatch()`, method handlers, `_query_value()`, `_read_json()`, `ProjectFiles.save_text_file()` signature).

---

## Final Report
- Exact Stage 3 scope: HTTP routes for file stat (`GET /api/projects/:id/file/stat`) and safe save (`PUT /api/projects/:id/file`) as defined in `M2A-IMPLEMENTATION-PLAN.md` §8 Stage 3
- Files planned for modification: `ai_platform/http_server.py`, `tests/test_http.py` only
- Unresolved decisions: None critical; minor implementation details noted above follow existing codebase patterns
- Testing: `python3 -m unittest tests.test_editor tests.test_http -v`, `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events -v`, `python3 -m compileall ai_platform tests`, `python3 -m unittest discover -s tests -v`, `git diff --check`
- No existing files modified: Confirmed. Only amended `M2A-STAGE3-IMPLEMENTATION-PLAN.md`. No planning/audit/report/application code/tests modified.
