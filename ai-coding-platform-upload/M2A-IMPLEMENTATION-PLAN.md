# M2A Implementation Plan — Safe Editor and Read-Only Git

**Status:** Planning only. Not approved for implementation.  
**Milestone:** M2A only. This is not full M2 and does not authorize M2B.  
**Repository baseline inspected:** `23f5737` (`Build M1 secure local foundation`)  
**Date prepared:** 2026-10-25  
**Runtime inspected:** Python 3.14.8, Git 2.56.0, Linux, no Node/npm dependency.

This document is a plan. It does not modify application source, tests, configuration, dependencies, or any existing planning document. No implementation commands were run while preparing it.

---

## 1. Purpose, Scope, and Explicit Non-Goals

### 1.1 Purpose

M2A turns the M1 read-only file browser into a lightweight, safe editing surface with read-only Git awareness. It is deliberately smaller than the full M2 described in `M2-REVIEW.md`. The reduced scope follows `M2-IMPLEMENTATION-PLAN.md` §12.5: keep the editor, safe save, and bounded read-only Git status/log/diff; drop checkpoints and restore entirely.

M2A must preserve all M1 security, authentication, project-root restrictions, SSE behavior, and unrelated read-only functionality.

### 1.2 In scope

1. Vendor CodeMirror 5.65.21 for offline use with verified provenance, hashes, license, manifest, and explicit static-file allowlisting.
2. Safe editing and explicit saving of existing supported regular files, with SHA-256 conflict detection, deliberate overwrite resolution, same-directory temporary files, atomic replacement, and post-write verification.
3. Read-only Git status, recent history, and bounded diffs.
4. Preservation of loopback-only HTTP, Host/Origin/CSRF/session checks, project-root no-follow path rules, SSE replay/heartbeat behavior, and all unrelated M1 behavior.
5. Focused editor and Git tests, plus only the M1 test adaptations that are strictly required by the new save endpoint.
6. A minimal, functional, lightweight UI: one CodeMirror instance, a small Git panel, no framework, no bundler, no npm, no terminal, no agent execution, no unnecessary dependencies.

### 1.3 Explicitly excluded from M2A

- Checkpoint creation, checkpoint tables, schema migrations for checkpoints, and any checkpoint database work.
- Checkpoint listing, hidden Git refs, checkpoint manifests, or `refs/ai-platform/...` creation.
- Restore previews, restore execution, pre-restore checkpoints, confirmation tokens for restore, and restore conflict resolution.
- Any Git write operation: `add`, `commit`, `commit-tree`, `write-tree`, `update-ref`, `checkout`, `reset`, `restore`, `stash`, `switch`, `branch`, `tag`, `merge`, `rebase`, `fetch`, `pull`, `push`, `gc`, `prune`, or index mutation.
- Branch changes, commits, staging, unstaging, `.git` modification, or object-database writes.
- AI engine execution, adapters, task/run coordination, approvals workflow for agents, terminal, PTY, xterm.js, or process execution for an engine.
- Search, including `git grep`.
- Non-Git project snapshots.
- Any feature from M2B or later milestones.
- Any new Python runtime dependency, frontend framework, bundler, npm package, CDN asset, or build step.

### 1.4 Relationship to full M2

M2A can pass its own acceptance criteria without satisfying the full M2 checkpoint/restore criteria. M2A must not be described as “M2 complete.” M2B is separately gated by the evidence requirements in section 10.

---

## 2. Baseline Review

This section is based on actual repository inspection at the baseline commit, not on assumptions carried over from earlier planning documents.

### 2.1 Repository state

- `HEAD` is `23f57376b7ef45abdc185db8f09217e2451cf702` (`Build M1 secure local foundation`).
- The tracked working tree was clean when inspected.
- `M2-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`, and `M2-IMPLEMENTATION-PLAN.md` are untracked planning artifacts.
- There is no `web/vendor/` directory. No CodeMirror assets are present.
- There is no `ai_platform/git_service.py`, `checkpoints.py`, `editor` module, or checkpoint schema.
- `python3 --version` reports `3.14.8`; `git --version` reports `2.56.0`.
- The repository’s own Git config has a local user identity and no custom hooks path.
- M1 has 44 tests: 5 in `test_db.py`, 8 in `test_events.py`, 7 in `test_http.py`, 7 in `test_paths.py`, and 17 in `test_security.py`.

### 2.2 Existing modules and APIs

| Path | Actual M1 behavior | M2A implication |
| --- | --- | --- |
| `ai_platform/config.py` | Frozen `Config` dataclass; loopback host; data/static paths; 64 KiB JSON body, 8 KiB URL, 4 KiB path, 1 MiB file read, 2,000 directory entries, 4 SSE clients; request and session timers (`config.py:17-56`). | Add save and Git limits. Do not raise the global JSON body limit for unrelated endpoints. |
| `ai_platform/db.py` | `SCHEMA_VERSION = 1`; `projects` and `events` tables only; WAL; no migration beyond initial creation (`db.py:9-65`). | M2A must not change the schema. Keep version 1. |
| `ai_platform/security.py` | `AppError(status, code, message)` only; startup/session/CSRF; Host/Origin validation; strict CSP/security headers; `relative_parts()` rejects absolute paths, `..`, empty segments, and `.git`; `canonical_project_path()` rejects symlinked roots and denied roots (`security.py:16-236`). | Add optional structured `details` to `AppError`; keep existing error shape when details are absent. Reuse path helpers for save and Git path parameters. |
| `ai_platform/files.py` | `ProjectFiles` performs fd-relative, no-follow traversal; lazy listings; bounded UTF-8 text reads; NUL/binary detection; 1 MiB limit; symlink and `.git` rejection (`files.py:11-156`). | Add stat/hash and explicit save primitives using the same fd-relative no-follow model. Do not reuse read helpers as write helpers. |
| `ai_platform/projects.py` | Project registration, preview, open, remove; canonical paths; no file writes (`projects.py:34-140`). | Use `ProjectStore.require()`; do not change project policy. |
| `ai_platform/events.py`, `ai_platform/sse.py` | Persisted event replay, bounded subscribers, heartbeats, `Last-Event-ID` (`events.py`, `sse.py`). | Preserve unchanged. M2A does not need new event types; if events are emitted, payloads must contain metadata only. |
| `ai_platform/http_server.py` | Fixed route regex for `files`, `file`, `open` (`http_server.py:30`); explicit `STATIC_FILES` allowlist (`http_server.py:31-39`); Host validation on every request; Origin/auth/CSRF on mutations; 64 KiB `_read_json()`; error envelope without details (`http_server.py:270-296, 449-455`). | Extend routes for file stat/save and Git read routes; add explicit vendor static entries; add per-route body limit; serialize `details` only when present. |
| `web/index.html`, `web/app.js`, `web/api.js` | Login gate; project/file browsing; read-only `<pre>` viewer; project CRUD; SSE connection; no editor (`index.html:79-92`, `app.js:353-380`). | Add editor host, save/conflict UX, Git panel, and small local modules. Keep the M1 shell and event/status area intact. |
| `tests/__init__.py` | `ServerHarness` starts a real loopback server, handles login/CSRF, project registration, and SSE. | Keep unchanged unless a small additive helper is necessary. Prefer a separate `tests/git_helpers.py`. |
| `tests/test_db.py` | Asserts `PRAGMA user_version == 1` (`test_db.py:26`) and rejects version `2` (`test_db.py:79-86`). | No adaptation in M2A because no schema change is allowed. See section 9 for why the full-M2 adaptations do not apply. |
| `tests/test_http.py` | Expects `PUT file` to return 405 in `test_project_registration_lifecycle_and_mtime` (`test_http.py:137-143`); `test_file_limits_and_read_only_routes` does not currently contain a `PUT file` case (`test_http.py:191-218`). | One required M1 adaptation at the actual `PUT file` location. Section 9 documents the discrepancy with `M2-REVIEW.md` §9. |

### 2.3 What is missing for M2A

- No file stat/hash endpoint and no `sha256`, `mtime_ns`, or `editable` fields in file responses.
- No safe save implementation or `PUT file` handler.
- No save-specific body limit.
- No structured error `details`.
- No Git service, safe Git invocation helper, repository detection, status/log/diff parsing, or Git UI.
- No vendored editor assets or vendor manifest.
- No editor state, dirty tracking, conflict UI, or external-change detection.
- No `tests/test_editor.py` or `tests/test_git.py`.
- The current static loader uses a fixed whitelist, which is correct for safety but requires an explicit entry for every new asset.

### 2.4 Labeled assumptions

These are assumptions, not verified implementation claims:

- **A1:** The application remains a single-user, loopback-only local tool.
- **A2:** The registered project root must equal the Git worktree top level. A project that is a subdirectory of a repository gets Git features marked unavailable rather than operating on the parent repository.
- **A3:** M2A supports repositories with a standard `.git` directory at the project root. Worktree `.git` files, separate git directories, and submodule roots are reported unavailable.
- **A4:** Git 2.56.0 is the tested version. A missing or unsupported Git executable makes Git features unavailable, not silently degraded.
- **A5:** The filesystem supports same-directory atomic replacement via `os.replace`; Linux is the target.
- **A6:** The current user owns editable files. If ownership or mode cannot be preserved, save is refused.
- **A7:** CodeMirror works under the existing strict CSP without adding `unsafe-inline` or `unsafe-eval`. If it does not, that is a blocker, not a reason to weaken CSP.
- **A8:** There is no browser automation framework in M1. Asset/offline checks are deterministic static checks plus a documented manual browser check.
- **A9:** `M2-REVIEW.md` and `M2-IMPLEMENTATION-PLAN.md` are design inputs, not descriptions of completed code. Where they disagree with the actual repository, the repository wins. Section 9 identifies one such discrepancy.

---

## 3. File-by-File Implementation Map

### 3.1 Existing files to modify

| File | Planned change | Why |
| --- | --- | --- |
| `ai_platform/config.py` | Add `max_save_body`, `max_git_status_entries`, `max_git_log_entries`, `max_diff_files`, `max_diff_bytes`, `max_git_output_bytes`, `git_timeout_seconds`, and conservative config-scan/read limits. Keep all existing limits and defaults. | Enforce new work server-side before expensive reads or subprocesses. |
| `ai_platform/security.py` | Add `AppError.details: dict[str, object] \| None = None`. Add no new path shortcuts; continue using `relative_parts()` for all project-relative paths. | Return conflict metadata and bounded Git error details without changing existing error responses. |
| `ai_platform/files.py` | Add text stat/hash helpers and a separate `save_text_file()` path. Add atomic temp-file replacement, mode/ownership preservation, conflict detection, and verification. | Implement safe save without touching Git. |
| `ai_platform/http_server.py` | Add `GET file/stat`, `PUT file`, `GET git/status`, `GET git/log`, `GET git/diff`; add save-only body cap; add `details` serialization; add explicit vendor/static entries. | Expose the M2A API without weakening M1 routing or limits. |
| `web/index.html` | Add local CodeMirror CSS/scripts, editor host, save/dirty/conflict controls, Git panel, and unavailable-state regions. Keep M1 login/project/file/status structure. | Minimal editor and Git UI. |
| `web/app.js` | Wire editor and Git modules into the existing project/file flow. Keep project and file browser behavior. | Avoid replacing the working M1 shell. |
| `web/styles/layout.css` | Add compact editor, conflict, Git list, and diff styles. Reuse existing dark theme variables. | No new UI framework or CSS dependency. |
| `tests/test_http.py` | Apply the single documented save-method adaptation in section 9. Do not rename the method-boundary test. | The 405 assertion for `PUT file` is intentionally superseded by the save endpoint; a rename is not required. |
| `web/vendor/MANIFEST.json` | New manifest with package, version, license, provenance, archive hashes, acquisition date, and per-file SHA-256 values. | Required provenance record. |
| `web/vendor/README.md` | New short provenance/update note. Not necessarily served over HTTP. | Explain pin and update procedure. |

### 3.2 New files

| File | Purpose |
| --- | --- |
| `ai_platform/git_service.py` | Safe read-only Git detection, bounded invocation, config safety gate, status/log/diff parsing, and stable unavailable states. |
| `web/editor.js` | One CodeMirror instance, mode selection, dirty tracking, save, conflict handling, and external-change polling. Falls back to read-only display if CodeMirror fails to initialize. |
| `web/git.js` | Minimal Git status/log/diff rendering and unavailable states. No write controls. |
| `web/vendor/codemirror/codemirror.js` | Vendored CodeMirror 5.65.21 core. |
| `web/vendor/codemirror/codemirror.css` | Vendored CodeMirror CSS. |
| `web/vendor/codemirror/python.js` | Vendored Python mode. |
| `web/vendor/codemirror/javascript.js` | Vendored JavaScript mode. |
| `web/vendor/codemirror/LICENSE` | Upstream MIT license. |
| `web/vendor/codemirror/AUTHORS` | Upstream attribution. |
| `tests/test_editor.py` | Vendor/offline asset tests and file stat/save API and primitive tests, including temp-file flags, durability where testable, cleanup, permissions, identity, conflict, and verification failures. |
| `tests/test_git.py` | Repository detection, bounded status/log/diff, output limits, bounded streaming, process-group cleanup, submodule opacity, marker-file safety, and non-mutation tests. |
| `tests/git_helpers.py` | Temporary Git repository fixtures with controlled local config, mechanical state snapshots, and marker-file helpers. |
| `M2A-IMPLEMENTATION-PLAN.md` | This planning document. |

### 3.3 Files that must not change

- `ai_platform/db.py`: no schema version bump, no checkpoints table, no migration.
- `ai_platform/events.py`, `ai_platform/sse.py`: SSE behavior preserved.
- `ai_platform/projects.py`: project-root and registration policy preserved.
- `ai_platform/__main__.py`: no need to change startup behavior.
- `PLAN.md`, `M1-REVIEW.md`, `M2-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`, `M2-IMPLEMENTATION-PLAN.md`.
- All M1 security tests except the exact adaptation in section 9.
- No `package.json`, `package-lock.json`, `node_modules/`, bundler config, Python dependency manifest, checkpoint module, or terminal/agent code.

---

## 4. API Contracts and Error Behavior

### 4.1 Common HTTP and security rules

- The server remains bound to `127.0.0.1` only.
- Every request still passes `validate_host()`.
- Read API routes require an authenticated session.
- `PUT` and any future mutation require valid Origin, authenticated session, and CSRF token, in that order, before reading the body.
- Static vendor assets follow the existing unauthenticated static-file behavior and are loopback-only, non-sensitive files.
- No permissive CORS, no remote scripts, no CDN, no new inline handlers.
- Error envelope:
  ```json
  {"error": {"code": "stable_code", "message": "Human-readable message", "details": {}}}
  ```
  `details` is omitted when absent, preserving M1 response shape.
- Error messages must not include raw Git stderr, file contents, or filesystem paths outside the registered project root.
- All limits are enforced server-side; UI validation is not a security control.

### 4.2 Existing read route extension

`GET /api/projects/:id/file?path=...`

Existing fields are preserved:

```json
{
  "path": "src/app.py",
  "content": "...",
  "size": 1234,
  "sha256": "<64 lowercase hex>",
  "mtime_ns": 1720000000000000000,
  "editable": true
}
```

- The content must still be a regular, bounded, UTF-8, non-NUL text file.
- Binary, oversized, symlink, non-regular, `.git`, traversal, and unregistered-project cases retain their current M1 status codes.
- `sha256` and `mtime_ns` are returned for successfully read editable text.

### 4.3 New file stat route

`GET /api/projects/:id/file/stat?path=...`

Requires authentication. Path uses existing `relative_parts()` and fd-relative no-follow traversal.

Success response:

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

`kind` values:

- `text`: regular file, at most `max_file_bytes`, valid UTF-8, no NUL in the inspected prefix. `sha256` is the full-file hash; `editable` is true.
- `binary`: regular file with NUL or invalid UTF-8. `sha256` may be `null`; `editable` is false.
- `oversized`: regular file larger than `max_file_bytes`. `sha256` is `null`; `editable` is false.

Missing files, symlinks, `.git`, non-regular entries, traversal, and unregistered projects use the existing error behavior. The editor must never infer editability from file extension.

### 4.4 Save route

`PUT /api/projects/:id/file?path=...`

Requires Origin, authenticated session, and CSRF. `Content-Type` must be `application/json`.

Request body:

```json
{
  "content": "new file text",
  "base_sha256": "<64 lowercase hex>",
  "mtime_ns": 1720000000000000000,
  "resolution": "overwrite"
}
```

Rules:

- `content` is required and must be a string.
- `base_sha256` is required and must be exactly 64 lowercase hexadecimal characters.
- `mtime_ns` is optional, must be an integer if present, and is informational only. It is never the sole conflict check.
- `resolution` is optional and, if present, must be exactly `"overwrite"`.
- Unknown fields are rejected.
- The body limit is `max_save_body` (8 MiB), checked from `Content-Length` before reading. The global `max_json_body` (64 KiB) remains unchanged for all other endpoints.
- The encoded content must be at most `max_file_bytes` (1 MiB) and must not contain NUL. Control characters that JSON can encode are allowed as text, but NUL marks binary content and is rejected.
- The target must already exist as a regular, current-user-owned, supported text file. M2A does not create files.
- The target must not be a symlink, must not be under `.git`, must not be a special file, and must remain inside the unchanged project root.

Success response:

```json
{
  "path": "src/app.py",
  "size": 1234,
  "sha256": "<new 64 hex>",
  "mtime_ns": 1720000000000000000
}
```

Conflict response:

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

Save transaction and verification semantics:

1. Using fd-relative, no-follow filesystem operations, resolve and open the existing target without following symlinks or leaving the unchanged project root. Capture the target's identity (device/inode, regular-file kind, owner, and mode) and its initial content hash.
2. If the initial hash differs from `base_sha256` and `resolution` is absent, write nothing and return `409 file_conflict` with the observed current hash/mtime/size.
3. For both a normal save and an explicit overwrite save, after the conflict decision securely create a temporary file in the target's directory using `O_CREAT | O_EXCL | O_NOFOLLOW` with an unpredictable name and restrictive initial permissions (owner read/write only). Write the new content, apply the supported target permissions and ownership, and `fsync` the temporary file. If `resolution` is `"overwrite"`, the user has explicitly selected overwrite for the version observed in step 1.
4. Immediately before replacement, revalidate the target identity/kind/owner/mode and compare its current content hash with the version observed during the conflict decision (the step 1 hash). If the content hash changed, abort with `409 file_conflict`; if the target identity/kind/owner/mode/path changed or was substituted, abort with `409 file_identity_changed`. Do not replace the target; an overwrite decision does not authorize overwriting an intervening content or identity change.
5. Capture the temporary file's identity before replacement, then replace the target atomically with a same-directory `os.replace` and `fsync` the containing directory where supported. After replacement, verify that the path resolves to the expected new identity, is a regular file, and has the expected content hash, size, mode, and ownership. If verification fails, report `500 file_write_failed`; never claim success when verification fails.
6. On every failure path, remove the temporary file where safe. Pre-replacement failures leave the target unreplaced; a post-replacement verification failure is reported honestly without claiming success or attempting an unsafe rollback. Do not leave partial content, stray temporary files, or silently changed permissions.
7. Preserve supported file permissions safely. Refuse unsupported ownership or filesystem conditions instead of silently changing them; do not silently add or drop ownership, mode, ACL, or extended-attribute semantics that M2A cannot preserve. An unsupported ownership/mode/filesystem condition is `409 file_identity_changed`.
8. The server documents the residual TOCTOU window honestly: there is no portable atomic compare-and-swap for file contents. The initial hash check, target revalidation, and atomic replacement minimize but cannot eliminate a hostile local writer racing the final validation and replacement, or modifying the target between replacement and verification. M2A does not claim perfect protection against hostile same-user processes.

Save must not stage, unstage, commit, or otherwise touch Git. It writes the worktree file only.

### 4.5 Git status route

`GET /api/projects/:id/git/status`

Requires authentication. No body. Optional query: none.

Available response:

```json
{
  "available": true,
  "unborn": false,
  "branch": "master",
  "head": "<40 hex or null>",
  "detached": false,
  "upstream": "origin/master",
  "ahead": 0,
  "behind": 0,
  "truncated": false,
  "unsupported_path_count": 0,
  "entries": [
    {
      "path": "src/app.py",
      "orig_path": null,
      "index_status": "M",
      "worktree_status": " ",
      "untracked": false,
      "unmerged": false,
      "submodule": false
    }
  ]
}
```

Unavailable response (HTTP 200, because the project exists and inspection succeeded):

```json
{
  "available": false,
  "reason": "not_repository"
}
```

Stable reasons:

- `git_not_installed`
- `not_repository`
- `not_repository_root`
- `bare_repository`
- `unsupported_repository_layout`
- `unsafe_repository_configuration`
- `unsafe_repository_ownership`

Execution failures and bounded truncation use these deterministic outcomes, not unavailable guesses:

- Timeout: `504 git_timeout`; the complete process group is terminated and reaped.
- Output limit for diff or another non-truncatable command: `413 git_output_too_large`; no partial payload is returned.
- Output limit for status or log: HTTP 200 with `truncated: true` after the complete process group is terminated and reaped. This is explicit truncation, not a silent success.
- Output limit for the repository config safety scan: HTTP 200 `available: false` with `unsafe_repository_configuration`.
- Unexpected invocation/parse failure: `503 git_unavailable`.
- Invalid input: `400 invalid_path` or `400 invalid_query`.

Repository-level safety-check failures use the same HTTP 200 `available: false` contract, with the same stable reason, on status, log, and diff. If the controlled runner's safety gate has not passed, all three Git routes return `503 git_unavailable`; Git endpoints are never selectively exposed.

Status is capped at `max_git_status_entries` (2,000). If the entry cap is reached or the bounded streaming reader reaches `max_git_output_bytes`, the process group is terminated and reaped, `truncated` is true, and the bounded partial status is returned. Status truncation is explicit and does not authorize an unsafe action.

### 4.6 Git log route

`GET /api/projects/:id/git/log?limit=<n>`

Requires authentication. `limit` defaults to 20, must be an integer in `1..max_git_log_entries` (50), and must appear at most once.

Available response:

```json
{
  "available": true,
  "unborn": false,
  "truncated": false,
  "entries": [
    {
      "sha": "<40 hex>",
      "short_sha": "<short>",
      "parents": ["<40 hex>"],
      "author_name": "Name",
      "author_email": "name@example.com",
      "timestamp": "2026-10-25T12:00:00+00:00",
      "subject": "Commit subject"
    }
  ]
}
```

Unborn repository: `available: true`, `unborn: true`, `entries: []`. No generic failure. Unavailable states and error codes match status. If the bounded streaming reader reaches `max_git_output_bytes`, the process group is terminated and reaped and the response is HTTP 200 with `truncated: true`; log output is never returned as a silently complete list.

### 4.7 Git diff route

`GET /api/projects/:id/git/diff?mode=worktree|staged&path=...`

Requires authentication.

- `mode` defaults to `worktree`; only `worktree` and `staged` are accepted.
- `path` is optional and must pass `relative_parts()`; it is passed as one literal pathspec argument after `--`.
- A path under `.git`, an absolute path, traversal, NUL, or an invalid segment is rejected before Git runs.

Available response:

```json
{
  "available": true,
  "mode": "worktree",
  "path": null,
  "unborn": false,
  "files": [
    {
      "path": "src/app.py",
      "old_path": null,
      "additions": 3,
      "deletions": 1,
      "binary": false
    }
  ],
  "text": "diff --git ..."
}
```

Rules:

- File count is capped at `max_diff_files` (500).
- Patch text is capped at `max_diff_bytes` (512 KiB).
- Total Git output is capped at `max_git_output_bytes` (4 MiB).
- If any cap would be exceeded, terminate and reap the complete Git process group, then return `413 git_output_too_large` with bounded metadata. Never silently truncate a diff and imply it is complete.
- Binary files are listed with `binary: true`; raw binary bytes are never returned. Any Git-generated “Binary files differ” marker is acceptable; binary content is not.
- Diff text must decode as UTF-8. If it does not, return `415 git_diff_unsupported_encoding`; do not substitute replacement characters and claim the diff is exact.
- Unborn repositories: status and log work, and `git diff --cached` has been verified to work on Git 2.56.0 without creating commits. The implementation must re-verify this behavior; if the pinned Git cannot support it safely, return an explicit unavailable/unsupported state rather than a generic error.
- Unavailable states match status.

### 4.8 New stable error codes

| Code | Typical status | Meaning |
| --- | --- | --- |
| `file_conflict` | 409 | On-disk content no longer matches `base_sha256` or the content version observed at the conflict decision. |
| `file_not_editable` | 415 | Binary, unsupported encoding, non-text, or otherwise not safely editable. |
| `file_too_large` | 413 | Existing file or encoded content exceeds the file limit. |
| `invalid_content` | 400 | Missing/wrong content, invalid encoding, NUL, or invalid field. |
| `invalid_base_sha256` | 400 | Missing or malformed base hash. |
| `file_write_failed` | 500 | Temporary write, file or directory sync, replacement, or post-write verification failed. |
| `file_identity_changed` | 409 | Target identity/kind/ownership/mode/path changed, was substituted, or could not be safely preserved. |
| `not_repository` | 200 (available false) | Project is not in a Git worktree. |
| `not_repository_root` | 200 (available false) | Project is a subdirectory of a repository. |
| `bare_repository` | 200 (available false) | Bare repository is unsupported. |
| `git_not_installed` | 200 (available false) | No usable Git executable. |
| `unsupported_repository_layout` | 200 (available false) | Worktree/separate-gitdir/submodule layout not supported in M2A. |
| `unsafe_repository_configuration` | 200 (available false) | Config contains executable/external-behavior keys that M2A refuses. |
| `unsafe_repository_ownership` | 200 (available false) | Ownership or safe-directory check failed. |
| `git_timeout` | 504 | Git exceeded the timeout and its process group was terminated. |
| `git_output_too_large` | 413 | Diff or another non-truncatable Git command exceeded a configured cap; status/log use an explicit `truncated` response instead. |
| `git_unavailable` | 503 | Unexpected Git invocation or parse failure. |
| `git_diff_unsupported_encoding` | 415 | Diff output is not valid UTF-8. |

### 4.9 Limits

| Limit | Default | Applies to |
| --- | --- | --- |
| `max_json_body` | 64 KiB | All existing JSON endpoints, unchanged |
| `max_save_body` | 8 MiB | `PUT file` only |
| `max_file_bytes` | 1 MiB | Readable/editable file content |
| `max_git_status_entries` | 2,000 | Status entries |
| `max_git_log_entries` | 50 | Log entries |
| `max_diff_files` | 500 | Diff file list |
| `max_diff_bytes` | 512 KiB | Unified diff text |
| `max_git_output_bytes` | 4 MiB | Any single Git command’s stdout/stderr |
| `git_timeout_seconds` | 15 | Every Git subprocess |
| `max_path_length` | 4 KiB | Existing path limit |
| `max_url_length` | 8 KiB | Existing URL limit |

---

## 5. CodeMirror Vendoring and Offline Verification

### 5.1 Pin and verified provenance

| Field | Value |
| --- | --- |
| Package | `codemirror` |
| Version | `5.65.21` |
| License | MIT |
| Registry tarball | `https://registry.npmjs.org/codemirror/-/codemirror-5.65.21.tgz` |
| Registry `dist.integrity` | `sha512-6teYk0bA0nR3QP0ihGMoxuKzpl5W80FpnHpBJpgy66NK3cZv5b/d/HY8PnRvfSsCG1MTfr92u2WUl+wT0E40mQ==` |
| Registry `dist.shasum` | `cacf320606c5450ad3b3da34bb9c666afec21068` |
| Archive SHA-256 | `b26d9d7ae0f42e34b44a8f7667d29a3ab0d3df88d0e79c0dad39dc03ba43f6dc` |
| Archive size | 759,412 bytes |

These values were verified against the npm registry and the published tarball while preparing this plan. They must be verified again at acquisition time. The archive contains 338 entries; only the following six files are approved for vendoring.

| Upstream path | Vendored path | SHA-256 | Bytes |
| --- | --- | --- | --- |
| `package/LICENSE` | `web/vendor/codemirror/LICENSE` | `168a4becc968f5001e2ee2e0291b6e4daabafc1894a11ade1e11d56e96096e07` | 1,113 |
| `package/AUTHORS` | `web/vendor/codemirror/AUTHORS` | `1f5bd120a3793d91cc1a94cb5cf1d406218239bc0b515b7395a6634abd995dd5` | 12,982 |
| `package/lib/codemirror.js` | `web/vendor/codemirror/codemirror.js` | `e98aac5ffa07bae58acd4ff07c4293059f8921c0ae0eba506929d8c6f41c9288` | 402,055 |
| `package/lib/codemirror.css` | `web/vendor/codemirror/codemirror.css` | `eb494ea972d2661ef86f7f6ac656dd6786d721e49c9c1b46e1eb967e4b6f9bf3` | 8,720 |
| `package/mode/python/python.js` | `web/vendor/codemirror/python.js` | `19a59ca387addb04e95002c9adbe2b8c231427ce49369ac537107e3088a6947c` | 14,984 |
| `package/mode/javascript/javascript.js` | `web/vendor/codemirror/javascript.js` | `1311c73c66308ba6f78512b4c2e770a6900c80c3629683763329668ee6111163` | 38,894 |

### 5.2 Acquisition procedure

1. Download the pinned tarball once to a temporary directory outside the repository. Do not use npm, npx, a package manifest, or a lockfile.
2. Verify the archive SHA-512 integrity value and SHA-1 shasum against the registry values above.
3. Compute and record the archive SHA-256. It must match the value above.
4. Inspect the tar member list before extraction for absolute paths, `..` components, links, or unexpected large entries.
5. Extract only into a temporary inspection directory; never extract the whole package into `web/`.
6. Copy only the six allowlisted files into `web/vendor/codemirror/`.
7. Recompute SHA-256 for every copied file and compare it to the table above.
8. Create `web/vendor/MANIFEST.json` with:
   - package name, version, license, upstream URL;
   - registry integrity and shasum;
   - archive SHA-256 and size;
   - acquisition date;
   - exact vendored file list with sizes and SHA-256 values;
   - a statement that the files are unmodified upstream copies.
9. Create `web/vendor/README.md` documenting the pin, provenance, that the files are static browser assets rather than Python dependencies, and the update/verification procedure.
10. Do not commit npm caches, tarballs, `package.json`, `node_modules`, extracted package directories, or source maps that are not explicitly allowlisted.

### 5.3 Static allowlisting

Add only these routes to `STATIC_FILES`:

- `/vendor/codemirror/codemirror.js` — `text/javascript; charset=utf-8`
- `/vendor/codemirror/codemirror.css` — `text/css; charset=utf-8`
- `/vendor/codemirror/python.js` — `text/javascript; charset=utf-8`
- `/vendor/codemirror/javascript.js` — `text/javascript; charset=utf-8`
- `/vendor/codemirror/LICENSE` — `text/plain; charset=utf-8`
- `/vendor/codemirror/AUTHORS` — `text/plain; charset=utf-8`
- `/vendor/MANIFEST.json` — `application/json; charset=utf-8`

Do not add a catch-all directory handler. Unknown vendor paths must return 404. The vendored README is a repository artifact and need not be served.

### 5.4 CSP and offline verification

- Keep the existing CSP exactly as strict as M1. Do not add `unsafe-inline`, `unsafe-eval`, or remote sources.
- Load CodeMirror and modes from local `<script src>` entries, and its stylesheet from a local `<link>`. No dynamic network import.
- CodeMirror may manipulate element style properties at runtime. That is not a reason to relax `style-src`; verify editor behavior under the current CSP.
- If the editor cannot initialize under the current CSP, STOP. Report the blocker and investigate a local-stylesheet solution. Do not silently weaken CSP.
- Check that the shipped files contain no runtime external `src`, `href`, `@import`, `url(...)`, `fetch`, or `XMLHttpRequest` references. The upstream files contain documentation URLs in comments; those are not runtime requests and must not be treated as failures by a naive text scan.
- Verify every vendored path is in `STATIC_FILES` and is served with the expected content type and security headers.
- Verify the license and AUTHORS files are present and byte-identical to the manifest.
- Perform the final offline check manually in a browser with network disabled or devtools offline mode: load the app, open a supported file, edit it, and confirm the editor and local modes work with no external requests. This manual check is required because M1 has no browser automation harness.

### 5.5 Editor behavior and fallback

- One CodeMirror instance. Do not create an editor per file or per click.
- Modes: plain text by default, Python for `.py`, JavaScript for `.js` and `.mjs`. Do not claim broader language support.
- Read-only display for binary, oversized, unsupported-encoding, non-regular, or otherwise non-editable files.
- Track loaded content, loaded SHA-256, and dirty state. Save is explicit; no autosave.
- If CodeMirror is missing or fails to initialize, retain a read-only `<pre>` fallback and show a clear error. The file browser and Git panel must remain usable.
- Warn before navigation or page unload when the buffer is dirty.
- After a successful save, update the loaded hash and clear dirty state only if the buffer still equals the content that was saved.
- On a `409 file_conflict`, preserve the buffer and offer:
  1. reload from disk (only after confirmation that local edits will be discarded);
  2. deliberate overwrite via `resolution: "overwrite"`;
  3. cancel.
- On a `409 file_identity_changed`, preserve the buffer, do not offer overwrite, show that the target identity/ownership/mode/path changed, and offer reload or cancel only.
- Poll the current file’s stat at a low frequency (for example every 5 seconds while visible) and on window focus. Do not claim real-time awareness. If the file changed externally while clean, offer reload; if dirty, show a conflict warning.
- The agent-aware warning remains a hook only. M2A runs no agent and must not imply that one is running.

### 5.6 Git UI behavior

- Show branch/HEAD, a bounded status list, bounded recent log, and a bounded diff viewer.
- No checkpoint buttons, restore controls, staging controls, commit controls, branch controls, or any other Git write action.
- Show explicit unavailable states for non-repositories, subdirectory roots, bare repositories, unsupported layouts, unsafe configurations, missing Git, and ownership failures.
- Show explicit errors for oversized diffs, timeouts, unsupported encodings, and the global `503 git_unavailable` safety-gate failure.
- Refresh Git views on project selection and on an explicit refresh button; optional low-frequency refresh only when the panel is visible. Keep polling minimal on the 4 GB target.
- Keep the M1 event/status area and SSE connection intact.

---

## 6. Safe Git Invocation Design and Unresolved Blockers

### 6.1 Trust model

M2A treats repository configuration, global Git configuration, inherited environment, and user-supplied paths as untrusted. Read-only does not mean harmless: repository config can request external programs, hooks, filesystem monitors, external diffs, text conversion, pagers, or alternate configuration.

M2A does not use Git write commands and does not construct checkpoints. It only detects repositories and reads status, log, and diff. Even so, no Git operation is declared safe until the design below is implemented and the marker-file tests pass.

### 6.2 Controlled invocation helper

`ai_platform/git_service.py` should expose one internal runner used by every Git call:

- `subprocess.Popen()` with an argument list and `shell=False`. Never concatenate or interpolate user input into a command string. Never use `os.system`, `os.popen`, or a shell.
- Fixed `cwd` equal to the validated project root.
- `start_new_session=True`; on timeout or output-cap enforcement, terminate the entire process group with `os.killpg`, reap the direct child, and wait until every remaining group member, including spawned children and grandchildren, is gone. On Linux, use a child subreaper or equivalent so orphaned descendants are reparented and reaped. If complete reaping cannot be established, mark the safety gate failed and return `503 git_unavailable`; never claim cleanup succeeded.
- Capture stdout and stderr through a bounded streaming reader. Do not call unbounded `communicate()` or `read()` for potentially large output. Parsing must consume only the bounded stream; no parser may receive unbounded buffered data.
- Enforce `git_timeout_seconds` and `max_git_output_bytes` for every command. Status and log return an explicit `truncated: true` result at the output cap; diff and other non-truncatable commands return `413 git_output_too_large`; the config safety scan returns `unsafe_repository_configuration`. Every output-cap path terminates and reaps the complete process group before returning.
- Use a minimal environment built from an allowlist rather than inheriting the parent environment. Include only what is needed: a controlled `PATH`, controlled `HOME`/`XDG_CONFIG_HOME` under the application data directory, `LC_ALL=C`, `LANG=C`, `TZ=UTC` if needed, and a controlled `TMPDIR`.
- Explicitly unset or omit: `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_COMMON_DIR`, `GIT_NAMESPACE`, `GIT_EXTERNAL_DIFF`, `GIT_DIFF_OPTS`, `GIT_PAGER`, `GIT_SSH_COMMAND`, `GIT_PROXY_COMMAND`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`, and all `GIT_TRACE*` variables.
- Set `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_SYSTEM=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, and `GIT_TERMINAL_PROMPT=0`.
- Set `GIT_PAGER=cat`, `PAGER=cat`, `GIT_OPTIONAL_LOCKS=0`, `GIT_NO_REPLACE_OBJECTS=1`, `GIT_ATTR_NOSYSTEM=1`.
- Pass global flags before the subcommand:
  - `--no-pager`
  - `--no-optional-locks`
  - `--literal-pathspecs`
  - `--no-replace-objects`
- Pass safety overrides with `-c`, which take precedence over repository config:
  - `core.fsmonitor=false`
  - `core.hooksPath=/dev/null`
  - `core.pager=cat`
  - `core.attributesFile=/dev/null`
  - `core.excludesFile=/dev/null`
  - `color.ui=false`
  - `diff.noprefix=false`
  - `submodule.recurse=false`
- For diff commands, always pass `--no-ext-diff --no-textconv --no-color`.
- For log commands, pass `--no-show-signature --no-use-mailmap --no-color`.
- Resolve Git once with `shutil.which()` or an explicitly configured executable. If it is missing or not executable, Git features are unavailable.
- Use `--` before all user-supplied paths. Do not accept refs, revisions, commit SHAs, or pathspec magic from the client.
- Do not invoke `git add`, `commit`, `commit-tree`, `write-tree`, `update-ref`, or any other mutating command.

### 6.3 Repository eligibility gate

Before serving Git data, the service must classify the project in this order, using the controlled environment and probes from §6.2:

1. Resolve the controlled Git executable. If it is missing or not executable, all Git endpoints return `available: false` with `git_not_installed`.
2. The project root still resolves to the registered canonical path and is a directory. If not, use the existing project error; do not guess a Git state.
3. Run the controlled `git rev-parse --is-bare-repository`, `git rev-parse --is-inside-work-tree`, and `git rev-parse --show-toplevel` probes. Map the result deterministically:
   - Bare repository: `bare_repository`. Do not require a `.git` directory first.
   - Not inside a worktree: `not_repository`.
   - Worktree top level different from the project root: `not_repository_root`.
   - Failure to identify a repository: `not_repository`.
4. Only for a worktree whose top level equals the project root, inspect the `.git` entry without following symlinks:
   - A normal, non-symlink `.git` directory is the supported standard layout.
   - A `.git` file, symlink, separate git directory, submodule root, or missing/inconsistent `.git` entry is `unsupported_repository_layout`.
5. The project root’s owner and `.git` owner are the current effective user. Otherwise `unsafe_repository_ownership`.
6. The local config safety scan passes (see 6.4). Otherwise `unsafe_repository_configuration`.
7. `HEAD` may be unborn. Unborn is a valid state, not an error.

If any eligibility or repository safety check fails, status, log, and diff all return HTTP 200 with `available: false` and the same stable reason. Do not fall back to a parent repository, a shell command, or a guessed result, and do not expose one Git endpoint while another reports a different state.

### 6.4 Conservative local-config safety scan

M2A does not try to prove that every possible repository-config behavior is harmless. It refuses repositories whose local configuration contains executable or external-behavior keys that are not needed for read-only inspection.

Use a controlled, read-only config listing command against the repository config with `--no-includes` and bounded output. Do not follow `include.path` or `includeIf.*.path`. If the config is unreadable, oversized, or cannot be parsed safely, report `unsafe_repository_configuration`.

Refuse the repository if any of these keys are present (case-insensitively, with Git key normalization):

- `include.path`
- `includeIf.*.path`
- `core.worktree`
- `core.fsmonitor` with a value other than `false`/empty
- `core.hooksPath` with a value other than the default/unset
- `core.attributesFile` with a custom value
- `diff.external`
- `diff.*.command`
- `diff.*.textconv`
- `filter.*.clean`
- `filter.*.smudge`
- `filter.*.process`
- `core.sshCommand`
- `credential.helper`
- `gpg.program`

This is intentionally conservative. Repositories using LFS filters, custom text conversion, external diff drivers, custom fsmonitor commands, custom hook paths, or external config includes will be reported as `unsafe_repository_configuration` in M2A rather than guessed at. A narrower allowlist requires new marker-file evidence and a separate review.

Also refuse or mark unavailable if Git reports “dubious ownership” or a safe-directory rejection. Do not silence that check by globally trusting directories.

### 6.5 Per-command policy

| Command | Purpose | Required controls | Marker-file test |
| --- | --- | --- | --- |
| `git rev-parse --is-inside-work-tree` | repository detection | controlled env/config, timeout, output cap | No external program expected; still exercise controlled env |
| `git rev-parse --show-toplevel` | root equality | controlled env/config, timeout, output cap | Same as above |
| `git rev-parse --is-bare-repository` | bare detection | controlled env/config, timeout, output cap | Same as above |
| `git rev-parse --verify --quiet HEAD` | unborn detection | controlled env/config, timeout, output cap | Same as above |
| `git config --file <gitdir>/config --no-includes --null --list` | conservative safety scan | controlled env, bounded output, no includes, read-only | Confirm it does not execute a configured external program |
| `git status --porcelain=v2 -z --branch --untracked-files=all --ignore-submodules=all --find-renames` | status | no fsmonitor, no optional locks, no submodule recursion, bounded parser | fsmonitor/hook/external-diff/submodule marker must not appear |
| `git log -z --max-count=<n> --format=<fixed>` | history | no pager/signature/mailmap, bounded output | Hook/pager marker must not appear |
| `git diff --numstat -z ...` | file list/binary detection | `--no-ext-diff --no-textconv`, bounded output | External diff/textconv marker must not appear |
| `git diff --no-ext-diff --no-textconv --no-color ...` | bounded patch | same, bounded output, literal pathspec | External diff/textconv marker must not appear |

Global flags and `-c` overrides are applied to all commands, even where a specific marker test is not listed.

### 6.6 Status parsing

- Use `--porcelain=v2 -z` and parse NUL-delimited records. Do not parse human-readable status.
- Handle branch headers: `# branch.oid`, `# branch.head`, `# branch.upstream`, `# branch.ab`.
- Handle ordinary changed entries (`1`), renamed/copied entries (`2`), unmerged entries (`u`), untracked entries (`?`), and submodule/gitlink indicators from superproject metadata only. Submodules are opaque gitlinks: do not recurse into, read, or execute anything from submodule worktrees, git directories, or config.
- Preserve spaces and newlines in paths by using `-z`; do not split on newlines.
- Decode paths as strict UTF-8. If a path cannot be decoded, omit it and increment `unsupported_path_count`; never substitute a misleading path. Non-UTF-8 paths cannot be targeted by the path-specific diff.
- Cap entries at `max_git_status_entries`. If the entry cap or `max_git_output_bytes` is reached, terminate and reap the complete process group, set `truncated: true`, and return the bounded status with HTTP 200.
- Status does not attempt content-level binary classification. Binary classification belongs to diff, where `--numstat` supplies it.

### 6.7 Log parsing

- Determine unborn state first with `rev-parse --verify --quiet HEAD`; do not treat the expected unborn failure as a generic error.
- Use a fixed `--format` with NUL/unit-separator delimiters, `-z` record separation, and a bounded limit.
- Parse SHA, short SHA, parents, author name/email, timestamp, and subject.
- Do not render signatures, decorations, or arbitrary commit bodies.
- Cap at `max_git_log_entries`. If `max_git_output_bytes` prevents completing the requested list, terminate and reap the complete process group, return HTTP 200, and explicitly set `truncated: true`. Never return a partial list as if it were complete.

### 6.8 Diff strategy and limits

1. Validate `mode` and optional `path`.
2. Run `git diff --numstat -z --no-ext-diff --no-textconv` for the selected mode, adding `--cached` for staged diffs and `-- <path>` when a path is supplied. Use the empty/unborn comparison supported by the pinned Git version; verify `git diff --cached` on an unborn repository during implementation.
3. Reject if the file count exceeds `max_diff_files`.
4. Run a single bounded patch command for the selected mode and path.
5. Reject if patch bytes exceed `max_diff_bytes`, total output exceeds `max_git_output_bytes`, or decoding fails. Never return a truncated patch as if complete.
6. Mark entries from `--numstat` with `-` additions/deletions as binary and do not render raw binary content.
7. For an unborn repository, status and log return valid empty/unborn states. If staged diff cannot be produced safely on the pinned Git, return an explicit unsupported state rather than an error that looks like a repository failure.

### 6.9 Non-mutation evidence

For every Git read operation and every editor save, tests must mechanically compare before and after:

- `git ls-files --stage -z` output (index entries and modes),
- `git for-each-ref` output (ordinary refs),
- `git rev-parse HEAD` and branch name,
- hashes and mtimes of tracked and untracked worktree files,
- presence/absence of hidden `refs/ai-platform/*` refs (should remain absent in M2A),
- temporary-file cleanup in the project directory, platform data directory, and controlled `TMPDIR`.

### 6.10 Unresolved security assumptions and blockers

These are blockers for claiming Git support, not invitations to guess:

- **B1 — External-program neutralization is unproven until marker tests pass.** The design uses argument lists, a minimal environment, config overrides, no pager, no external diff, no text conversion, no fsmonitor, no submodule recursion, and no hooks. This is defensible but not a claim of complete neutralization. If the marker tests fail for any supported command, or complete process-group termination/reaping cannot be established, the controlled runner's safety gate has failed: all three Git endpoints return `503 git_unavailable` and none may proceed with partial exposure.
- **B2 — Config scanning may be incomplete across Git versions.** M2A only tests Git 2.56.0. A different Git version or unsupported config layout is reported unavailable.
- **B3 — Non-UTF-8 paths and diff content are unsupported.** They are omitted or rejected explicitly rather than misrepresented.
- **B4 — Standard-repository layout only.** Worktrees, separate git directories, submodules as project roots, and bare repositories are unavailable in M2A.
- **B5 — Save cannot provide an atomic compare-and-swap.** The final validation/replace race is minimized and documented. The UI must not claim perfect exclusion of a hostile same-user process.
- **B6 — CodeMirror must work under the current CSP.** If it does not, the editor is blocked pending a local-stylesheet solution; CSP is not relaxed.
- **B7 — Ownership/mode preservation can fail.** If the target is not owned by the current user, or mode/ownership cannot be preserved, save is refused.
- **B8 — Offline verification is partly manual.** M1 has no browser automation. Static checks are automated; the final network-off browser check is documented and required.
- **B9 — Large diffs are refused, not truncated.** This is intentional. A user who needs a large diff must use a separate Git client; M2A does not weaken its safety-preview limits.

If safe read-only Git behavior cannot be established for a particular repository, the correct behavior is:

```json
{"available": false, "reason": "unsafe_repository_configuration"}
```

or another stable unavailable reason. Repository-level safety failures use this HTTP 200 `available: false` contract on status, log, and diff alike. A failure of the controlled runner's global safety gate is not a repository-level result: all three endpoints return `503 git_unavailable`. Never guess, never fall back to a shell, never expose a partially safe Git surface, and never claim the repository is safe because a command succeeded once.

---

## 7. Test Plan and Exact Acceptance Commands

### 7.1 `tests/test_editor.py`

#### Vendor and offline assets

- `web/vendor/MANIFEST.json` exists, is valid JSON, and records package `codemirror`, version `5.65.21`, MIT license, upstream URL, registry integrity/shasum, archive SHA-256, acquisition date, and exact files.
- Every manifest file exists with the recorded SHA-256 and size.
- The vendored set is exactly the six allowlisted upstream files plus the manifest/README; no npm artifacts, tarballs, package directories, or unexpected vendor files are present.
- `LICENSE` and `AUTHORS` are present and byte-identical to the manifest.
- Every served vendor path is in `STATIC_FILES`; unknown vendor paths return 404.
- Vendor assets return the expected content type and existing security headers.
- `index.html` references only local assets. Check `src`, `href`, `@import`, and CSS `url(...)` for external hosts. Treat documentation URLs in upstream comments separately; do not fail solely because a comment contains `https://`.
- No inline scripts, inline styles, or inline event handlers are introduced.
- Confirm there is no `package.json`, `package-lock.json`, `node_modules/`, or bundler configuration.
- A manual browser check with network disabled loads the editor, local modes, and file save without external requests.

#### File stat and read metadata

- Stat returns `size`, `mtime_ns`, `sha256`, `kind`, and `editable` for a text file.
- Stat marks NUL/binary, invalid UTF-8, and oversized files as non-editable without reading unbounded content.
- Stat rejects symlink, traversal, `.git`, non-regular, missing, and unregistered-project cases.
- `GET file` keeps existing fields and adds `sha256`, `mtime_ns`, and `editable`.
- Hash changes when bytes change; hash is stable for unchanged bytes.

#### Save behavior

- Successful save changes bytes, returns the new hash/size/mtime, and preserves supported mode and ownership.
- Save captures target identity (device/inode, regular-file kind, owner, mode) and the initial content hash with no-follow filesystem operations before deciding.
- Both normal saves and explicit overwrite saves use the same secure same-directory temporary-file path.
- Tests assert the temporary file is created with `O_CREAT | O_EXCL | O_NOFOLLOW`, an unpredictable name, and restrictive initial permissions; they also assert supported mode/ownership application, file `fsync`, atomic `os.replace`, and directory `fsync` where supported (or a documented platform skip).
- Save preserves supported permissions safely; unsupported ownership, mode, ACL/extended-attribute, or filesystem conditions are refused before replacement with `409 file_identity_changed` instead of being silently changed.
- Save does not create a new file; missing target returns 404.
- Save rejects binary/unsupported/oversized current files.
- Save rejects content that is not a string, contains NUL, exceeds `max_file_bytes`, or cannot be encoded as UTF-8.
- Unknown fields, missing/malformed `base_sha256`, invalid `resolution`, wrong body type, and invalid JSON are rejected without writes.
- Save body over 8 MiB is rejected from `Content-Length` before reading; unrelated endpoints still enforce 64 KiB.
- Stale `base_sha256` returns `409 file_conflict` with current hash/mtime/size and leaves the file byte-identical.
- Explicit `resolution: "overwrite"` succeeds after conflict detection and performs a final recheck against the hash observed at the conflict decision.
- A content change between the initial hash capture and the final recheck, including after an overwrite decision, aborts with `409 file_conflict` and leaves the current on-disk bytes untouched.
- Target substitution between checks is detected where safely testable (for example, replacing the path with a symlink, a different inode, owner/mode change, or a non-regular file) and returns `409 file_identity_changed` without writing through the substituted path.
- A simulated replacement/rename failure returns `file_write_failed`, leaves the target in place, and removes the temporary file.
- Temporary files are removed on every simulated failure path and after every successful save; no temporary file remains in the target directory.
- Post-replacement verification checks the new target identity, regular-file kind, content hash, size, mode, and ownership. A simulated mismatch in any of these returns `file_write_failed` and does not report success.
- The unavoidable race between final validation and replacement is documented; tests do not assert impossible atomicity or perfect protection against hostile same-user processes.
- UTF-8 multibyte content and newline sequences round-trip exactly.
- Traversal, symlink, `.git`, non-regular, unregistered project, and changed-root cases are rejected without writes.
- A write failure leaves no temporary file and does not replace the target.
- Save does not stage, unstage, commit, or alter the Git index.
- Save does not create hidden refs or change HEAD/branch.

### 7.2 `tests/test_git.py`

#### Repository eligibility

- Non-Git project with no `.git` entry returns `available: false`, `reason: "not_repository"` without first requiring a `.git` directory.
- Project root equal to the Git top level with a normal `.git` directory returns `available: true`.
- Project subdirectory of a Git repository returns `not_repository_root`.
- Bare repository with no `.git` directory returns `bare_repository`; bare detection happens before the `.git` layout requirement.
- Unborn repository returns valid status/log/diff states, not generic failures.
- Worktree `.git` file, `.git` symlink, separate gitdir, or submodule root returns `unsupported_repository_layout`.
- Unsafe ownership reports `unsafe_repository_ownership`.
- Missing Git executable reports `git_not_installed`.
- Unsafe or oversized/unreadable local config reports `unsafe_repository_configuration` and does not run status, log, or diff; any output-cap enforcement reaps the complete process group.
- Each repository-level safety failure returns the same stable reason from status, log, and diff.

#### Status

- Reports staged, unstaged, untracked, deleted, renamed, and unmerged entries.
- Handles spaces and newlines in paths with `-z`.
- Reports submodule/gitlink entries as opaque superproject metadata without reading, recursing into, or executing anything from submodule internals.
- Counts unrepresentable non-UTF-8 paths in `unsupported_path_count` and does not misrepresent them.
- Caps entries at `max_git_status_entries` and sets `truncated: true` explicitly.
- When `max_git_output_bytes` is reached, returns HTTP 200 with `truncated: true` after terminating and reaping the complete process group.
- Does not run fsmonitor, hooks, external diff, textconv, a pager, or submodule recursion.

#### Log

- Newest first, bounded by the requested limit and the maximum.
- Unborn repository returns empty entries with `unborn: true`.
- Invalid limits are rejected.
- When `max_git_output_bytes` is reached, returns HTTP 200 with `truncated: true` after terminating and reaping the complete process group.
- Does not run a pager or signature helper.

#### Diff

- Worktree, staged, and path-specific diffs work.
- Binary changes are identified, not rendered as raw bytes.
- Deleted and renamed files are represented correctly.
- Unborn-repository diff behavior is verified on Git 2.56.0.
- Oversized output terminates and reaps the complete process group, returns `git_output_too_large`, and never returns a silently truncated patch.
- Non-UTF-8 diff output returns `git_diff_unsupported_encoding`.
- Path-specific diff uses a literal pathspec and rejects `.git`, traversal, absolute, and NUL paths.
- External diff, textconv, pager, and custom driver markers are not created.
- Timeout and output-cap tests use a controlled fake executable, including one that spawns child and grandchild processes, so the bounded runner and complete process-group cleanup can be tested without a huge repository.

#### Safety and non-mutation

- Marker-file fixtures for clean filters, smudge filters, external diff, textconv, fsmonitor, pre-commit/pre-push hooks, pager, config include, and an initialized submodule whose config/hook would create a marker: markers must remain absent during status/log/diff.
- A repository with dangerous local config is refused before status, log, or diff runs.
- The test runner environment matches §6.2 exactly, including config, pager, optional-lock, object-directory, `HOME`/`XDG_CONFIG_HOME`, `TMPDIR`, and all listed `GIT_*`/`SSH_*` unsets and overrides.
- Source inspection/tests confirm no shell interpolation: no `shell=True`, no `os.system`, no string command construction, and every Git argument is separate.
- The bounded streaming reader is instrumented to prove it stops at `max_git_output_bytes` before unbounded buffering or parsing; the parser is not invoked on an unbounded stream.
- Timeout and output-cap tests prove the complete process group is terminated and reaped, including spawned children and grandchildren; no descendant remains after the call.
- Before/after snapshots of `git ls-files --stage -z`, refs, HEAD, branch, worktree content hashes, and worktree mtimes (ns) are identical after every Git endpoint. The snapshots also assert no temporary files remain in the project, platform data directory, or controlled `TMPDIR`.
- No `refs/ai-platform/*` refs appear.
- No files are written inside the project or `.git` by read-only Git operations, except ordinary filesystem access logs if the OS creates them (tests run as the current user and verify project contents).
- Repository safety failures return the same HTTP 200 `available: false` reason from all Git endpoints. A failed global runner safety gate returns `503 git_unavailable` from all Git endpoints; no endpoint is selectively exposed.

### 7.3 Test helpers

Add `tests/git_helpers.py` rather than expanding M1 security tests:

- `TempGitRepo` context manager with temporary project and controlled `HOME`, `XDG_CONFIG_HOME`, and `TMPDIR`.
- Controlled Git environment mirroring §6.2 exactly: allowlisted `PATH`; controlled `HOME`/`XDG_CONFIG_HOME`/`TMPDIR`; `LC_ALL=C`, `LANG=C`, `TZ=UTC`; all listed `GIT_*`/`SSH_*` variables omitted or unset; `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_SYSTEM=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`, `GIT_PAGER=cat`, `PAGER=cat`, `GIT_OPTIONAL_LOCKS=0`, `GIT_NO_REPLACE_OBJECTS=1`, `GIT_ATTR_NOSYSTEM=1`; the same global flags and per-command `-c` overrides.
- Methods to create an unborn repo, commits, staged/unstaged/untracked/deleted/renamed states, binary files, weird path names, unmerged index, initialized submodules, and unsafe config/hook/filter fixtures.
- Mechanical snapshot helper for index, refs, HEAD, branch, worktree content hashes, worktree mtimes (ns), hidden refs, and temporary-file inventories in the project, platform data directory, and controlled `TMPDIR`.
- Marker-file helper for external-program and submodule-opacity tests.
- Fake Git executable helper for timeout/output-limit tests. It can spawn child and grandchild processes and stream output past the cap. Production still resolves the real Git; injection is test-only.

Do not weaken or bypass M1 security tests to make helpers work.

### 7.4 M1 regression

Preserve all M1 security coverage. Run the full M1 suite after every stage that touches shared code. The only permitted M1 test change is the save-method adaptation in section 9.

Required regression areas:

- Host/Origin/CSRF/session rejection.
- Startup token single use and expiry.
- Path traversal and symlink escape rejection.
- `.git` internals rejection.
- Project registration/removal behavior.
- File read limits, binary handling, and directory limits.
- SSE replay, heartbeat, client limit, and session expiry.
- Database schema/version behavior.
- Request size and malformed request handling.
- Static assets and security headers.

### 7.5 Manual acceptance checks

- Start the server, log in, register a project, open a text file, edit it, save it, and confirm the dirty indicator clears.
- Change the file outside the UI, attempt a save, and confirm the conflict message appears with reload/overwrite/cancel choices. Confirm the buffer survives the conflict.
- Confirm overwrite is explicit and the resulting hash is returned.
- Simulate a target identity/ownership/mode/path change and confirm the UI shows `file_identity_changed` without offering overwrite.
- View Git branch, status, log, and worktree/staged/path diffs without changing index, HEAD, branch, or files.
- Test a non-Git project and a subdirectory-of-a-repository project. Confirm clear unavailable states.
- Test an unborn repository.
- Test a repository with an unsafe config fixture. Confirm Git is reported unavailable and no marker file is created.
- Disable the network in the browser and confirm CodeMirror loads and the editor works from local assets.
- Measure server RSS after startup plus browsing, editing, and Git views with `ps -o rss= -p <pid>`; keep it under the M1 idle target of 120 MB on the server side. Browser memory is separate.
- Confirm no checkpoint, restore, terminal, search, or agent controls are present.

### 7.6 Exact acceptance commands

Run from the repository root:

```sh
python3 -m unittest tests.test_editor tests.test_git -v
python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v
python3 -m compileall ai_platform tests
python3 -m unittest discover -s tests -v
```

Expected results:

- All new editor and Git tests pass.
- All M1 tests pass with only the section 9 adaptation.
- `compileall` exits 0.
- Discovery reports no failures/errors.

There is no project lint or type-check configuration in the baseline. Do not invent one. If one is added later, run it in addition to these commands.

Source/policy checks that should also be run and reported:

```sh
grep -R "shell=True\|os.system\|os.popen" -n ai_platform tests
grep -R "https\?://\|//cdn\|unpkg\|jsdelivr" -n web/index.html web/*.js web/styles web/vendor/MANIFEST.json
find . -maxdepth 3 \( -name package.json -o -name package-lock.json -o -name node_modules \) -print
git status --short
```

The URL scan will find documentation/license URLs in vendored comments; inspect the hits to confirm they are not runtime asset references. `git status --short` must show only the intended M2A source/test/vendor changes plus this planning document, never unrelated files.

---

## 8. Staged Implementation Sequence with Verification Gates

Each stage is a gate. Do not begin the next stage until the current gate passes. If a gate fails, fix the stage or stop and report the blocker; do not weaken tests or safety checks. Test modules are populated incrementally: an intermediate gate runs the tests for completed stages, while Stage 9 runs the complete planned modules.

### Stage 0 — Baseline record

- Record `HEAD`, `git status --short`, `git ls-files --stage -z` hash, refs, and the M1 test result.
- Confirm no `web/vendor/`, no Git service, no schema v2, and no checkpoint code.
- Gate: M1 suite passes; baseline artifacts are recorded.

### Stage 1 — Configuration, error details, limits

- Add new limits to `Config`.
- Add optional `AppError.details`.
- Add `details` serialization only when present.
- Do not change existing endpoint behavior.
- Gate:
  ```sh
  python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v
  python3 -m compileall ai_platform tests
  ```

### Stage 2 — File stat/hash and safe save primitives

- Implement stat/hash helpers and `save_text_file()` in `files.py`.
- Capture target identity and initial hash with safe no-follow operations; return `409 file_conflict` unless explicit overwrite is selected.
- Use the same secure same-directory temporary-file path for normal and explicit overwrite saves: `O_CREAT | O_EXCL | O_NOFOLLOW`, unpredictable name, restrictive initial permissions, supported mode/ownership application, file `fsync`, atomic `os.replace`, and directory `fsync` where supported.
- Immediately before replacement, revalidate target identity/kind/owner/mode and compare its current hash with the version observed at the conflict decision. Return `409 file_conflict` for content changes and `409 file_identity_changed` for identity/ownership/mode/path substitution.
- After replacement, verify the new target identity, regular-file kind, content hash, size, mode, and ownership; report `file_write_failed` honestly on verification failure.
- Refuse unsupported ownership or filesystem conditions; clean up the temporary file on every failure path.
- Document the residual race between final validation and replacement honestly; do not claim portable atomic compare-and-swap.
- Add unit tests for both save paths, temp flags/durability where testable, changes between checks, replacement failure, temporary-file cleanup, permission preservation, safely testable target substitution, post-write verification failure, and conflict/overwrite behavior.
- Gate:
  ```sh
  python3 -m unittest tests.test_editor tests.test_paths -v
  python3 -m compileall ai_platform tests
  ```

### Stage 3 — HTTP save/stat routes

- Add `GET file/stat` and `PUT file` routing.
- Add the save-only 8 MiB body cap; leave the global 64 KiB cap unchanged.
- Add the exact section 9 `test_http` adaptation.
- Gate:
  ```sh
  python3 -m unittest tests.test_editor tests.test_http tests.test_security -v
  ```

### Stage 4 — Vendor CodeMirror and static allowlist

- Acquire and verify the pinned tarball.
- Copy only the six files.
- Write manifest and README.
- Add explicit static entries and asset tests.
- Gate:
  ```sh
  python3 -m unittest tests.test_editor tests.test_http -v
  ```
- Manually verify all allowlisted assets return 200 and unknown vendor paths return 404.

### Stage 5 — Editor UI and conflict flow

- Add local CodeMirror script/style references, editor host, dirty state, save, conflict dialog, external-change polling, and read-only fallback.
- Keep the M1 file browser and SSE behavior.
- Gate:
  - `tests.test_editor` passes.
  - M1 `test_http` and `test_events` pass.
  - Manual edit/save/conflict and offline checks pass.

### Stage 6 — Git invocation helper, detection, and status

- Implement the controlled runner, ordered eligibility/classification gate, config safety scan, status parser, and stable unavailable states.
- Implement bounded streaming, complete process-group termination and reaping, status output-cap truncation, submodule opacity, matched test/production environment, and the deterministic safety-failure response contract.
- Add marker-file, bounded-streaming, process-group, mtime/temp-cleanup, and non-mutation tests before enabling UI.
- Gate:
  ```sh
  python3 -m unittest tests.test_git -v
  ```
- If marker tests fail, set the global runner safety gate to failed: all three Git endpoints return `503 git_unavailable`. Do not expose a partial Git surface or claim M2A Git acceptance.

### Stage 7 — Git log and bounded diff

- Implement log and diff parsing, unborn behavior, numeric/stat and patch bounds, binary classification, encoding errors, log output-cap truncation, and diff output-cap `413` rejection without partial patches.
- Verify log/diff share the Stage 6 process-group, streaming-bound, safety-failure, and non-mutation guarantees.
- Gate:
  ```sh
  python3 -m unittest tests.test_git -v
  python3 -m unittest tests.test_security tests.test_paths -v
  ```

### Stage 8 — Git UI and diff viewer

- Add the minimal Git panel, unavailable states, refresh behavior, and bounded diff display.
- No write controls.
- Gate:
  - `tests.test_editor` and `tests.test_git` pass.
  - Manual branch/status/log/diff checks pass.
  - No index/HEAD/branch/worktree mutation in manual checks.

### Stage 9 — Full acceptance

- Run the complete M1 and M2A suites.
- Run `compileall`.
- Run offline/manual checks.
- Measure server RSS.
- Audit the M1 test diff; confirm only the documented `PUT file` probe adaptation and no test rename.
- Audit every §11 safety requirement against an automated test or the explicitly documented manual check.
- Confirm no checkpoint/schema/terminal/agent/search additions.
- Gate:
  ```sh
  python3 -m unittest tests.test_editor tests.test_git -v
  python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v
  python3 -m compileall ai_platform tests
  python3 -m unittest discover -s tests -v
  ```

Only Stage 9 completion, with all safety gates passing, constitutes M2A acceptance.

---

## 9. M1 Regression Requirements and Precise Test Adaptations

### 9.1 Non-negotiable M1 preservation

M2A must not weaken:

- Host/Origin/CSRF/session checks.
- Loopback-only binding.
- Startup token single-use and expiry.
- Path traversal and symlink escape rejection.
- `.git` internals rejection.
- Project-root change detection.
- File read limits, binary detection, and directory limits.
- SSE replay, ordering, heartbeat, client limits, and session-expiry behavior.
- Database schema-newer rejection and persistence.
- Request size and malformed-request handling.
- Static asset security headers and allowlisting.

### 9.2 `M2-REVIEW.md` §9 applicability

`M2-REVIEW.md` §9 lists three adaptations for full M2. M2A applies only the save-endpoint adaptation because M2A explicitly forbids checkpoint schema changes.

| Review §9 item | M2A applicability | Action |
| --- | --- | --- |
| `test_db.py::test_schema_and_secure_file_modes` use `SCHEMA_VERSION` instead of `1` | Not applicable | Do not change. `SCHEMA_VERSION` remains 1 in M2A. If any M2A proposal requires a schema bump, stop; M2A is out of scope. |
| `test_db.py::test_newer_schema_is_rejected` use `SCHEMA_VERSION + 1` instead of `2` | Not applicable | Do not change. With version 1, `2` is still a meaningful newer version. |
| `test_http.py` remove the `PUT file` 405 expectation and rename the method-boundary test | Partially applicable, with an actual-repository discrepancy | Apply only the `PUT file` probe replacement below. Do not rename the test; the rename is not required by M2A. |

### 9.3 Actual-repository discrepancy

`M2-REVIEW.md` §9 says the `PUT file` expectation is in `tests/test_http.py::test_file_limits_and_read_only_routes`. In the inspected repository, that test’s method loop contains `POST file`, `DELETE file`, `POST files`, and `PUT files`, but no `PUT file` (`test_http.py:206-211`).

The actual `PUT file` 405 assertion is in `tests/test_http.py::ProjectApiTests::test_project_registration_lifecycle_and_mtime` at `test_http.py:137-143`.

The actual repository wins. The adaptation must be applied at the actual location, and the discrepancy must be called out in the completion report.

### 9.4 Exact required `test_http.py` changes

1. In `test_project_registration_lifecycle_and_mtime`, replace the `PUT file` 405 probe with an unsupported method that is still rejected, preserving the “no write occurred” assertions. For example:

   ```python
   attempt_write = harness.request(
       "PATCH",
       f"/api/projects/{project['id']}/file?path={quote('readme.txt')}",
   )
   self.assertEqual(attempt_write.status, 405)
   self.assertEqual(file_path.read_bytes(), before_bytes)
   self.assertEqual(file_path.stat().st_mtime_ns, before_mtime)
   ```

   This removes only the `PUT file` expectation, keeps method-boundary coverage, and keeps the byte/mtime non-mutation check. Save behavior is tested in `tests/test_editor.py`, not in this M1 test.

2. Do not rename `test_file_limits_and_read_only_routes` or any other M1 test method. The rename is not required by M2A and is not authorized. Do not remove the existing `POST file`, `DELETE file`, `POST files`, or `PUT files` 405 assertions. Do not add save behavior here.

3. Keep the binary 415 and oversized 413 assertions unchanged.

4. Do not alter any other M1 test. In particular, do not relax authentication, Host, Origin, CSRF, traversal, symlink, `.git`, SSE, or persistence assertions.

### 9.5 Completion-report requirement

The M2A completion report must list:

- every changed M1 test line,
- why it was necessary,
- which security assertions remain,
- the actual repository location versus the review’s stated location,
- confirmation that `test_db.py` was not weakened because no schema change occurred.

---

## 10. Why Checkpoint and Restore Remain Blocked

M2A deliberately does not implement checkpoints or restore. This is not an oversight and is not authorized by M2A approval.

`M2-SAFETY-ADDENDUM.md` §7 and `M2-IMPLEMENTATION-PLAN.md` §12 require evidence before checkpoint/restore work. M2A only demonstrates a subset of read-only Git safety; it does not produce the evidence needed for snapshot construction, hidden refs, or restore.

### 10.1 Blockers

1. **Safe external-command behavior for checkpoint operations is unproven.** Checkpoint creation would need `hash-object`, `mktree`, `commit-tree`, `update-ref`, and `cat-file` with controlled environments and marker tests. M2A does not run these commands. Success with read-only status/log/diff does not prove that synthetic tree/commit/ref operations are safe.
2. **`git add` is forbidden for snapshot construction.** Any checkpoint design must build trees from raw bytes and explicit blob IDs. This needs a complete algorithm, evidence that clean/smudge/process filters are not invoked, and tests.
3. **Checkpoint completeness semantics are unresolved.** Symlinks, gitlinks/submodules, special files, non-UTF-8 paths, ignored files, and files that change during enumeration must be reported. An incomplete snapshot must be marked incomplete and blocked from restore. M2A has no manifest or completeness model.
4. **Restore conflict rules are unresolved.** The exact comparison of base, target, index, and worktree state; staged changes; unrelated edits; untracked collisions; deletions; binary files; and unmerged indexes requires a reviewed matrix and per-path opt-in evidence.
5. **Preview-token invalidation is unresolved.** A cryptographically random, short-lived, one-time token bound to project, checkpoint, HEAD, index fingerprint, path fingerprints, selected paths, and diff hash must be designed, stored, and tested. M2A has no checkpoint or preview token storage.
6. **Index/HEAD/branch preservation for writes is unproven.** M2A can demonstrate that read-only Git and editor saves leave the index unchanged. That is not evidence that checkpoint creation or restore preserves the index, because those operations would use different commands and additional temp-index/virtual-ref logic.
7. **Restore filesystem safety is unresolved.** Atomic writes, deletion revalidation, symlink-swap rejection, partial-failure reporting, pre-restore recovery points, and post-write verification need their own tests. M2A only handles a single existing file save.
8. **No checkpoint schema is authorized.** M2A forbids schema changes. M2B would need a reviewed schema v2 migration, rollback/forward behavior, checkpoint metadata validation, and retention policy.
9. **No hidden refs are authorized.** M2A must leave `refs/ai-platform/*` absent. Creating and verifying immutable hidden refs is M2B work.
10. **Restore serialization and recovery are unresolved.** Per-project restore locking, partial failure, and recovery instructions require a separate design.

### 10.2 Evidence required before M2B

M2B must not begin until a separate plan is approved and provides:

1. **Git-safety evidence:** marker-file test logs showing that clean/smudge filters, external diff, textconv, fsmonitor, hooks, pagers, config includes, and custom drivers are not invoked by every command used in checkpoint creation and restore. Code references showing argument lists, controlled environment, config isolation, no shell interpolation, timeouts, output caps, and process-group cleanup.
2. **Snapshot-fidelity evidence:** raw-byte before/after comparisons for binary and mixed-newline files; untracked/ignored/symlink/gitlink/special/non-UTF-8 handling; unborn repositories; manifest samples with `unsupported_paths`, `skipped_ignored`, and `incomplete` flags; proof that incomplete snapshots cannot be restored.
3. **Index/refs preservation evidence:** mechanical `git ls-files --stage -z`, HEAD, branch, and ref snapshots before and after checkpoint creation and restore. The real index must remain byte-for-byte/state-for-state unchanged.
4. **Restore correctness evidence:** the full add/modify/delete/staged/unstaged/untracked/binary/deleted/unborn matrix; unrelated edits survive; per-path conflict opt-in; unmerged index blocks restore; no destructive checkout/reset; HEAD and branch never move.
5. **Preview-token evidence:** crypto randomness, expiry, one-time use, replay rejection, and invalidation on changed HEAD/index/files/selection/diff/checkpoint.
6. **Filesystem-race evidence:** final revalidation, atomic replacement, deletion revalidation, symlink-swap rejection, partial-failure reporting, and retention of the pre-restore checkpoint after failure.
7. **M1/M2A regression evidence:** all M1 tests pass with only documented adaptations; all M2A editor and read-only Git tests pass.
8. **Explicit M2B approval:** a separate plan and go/no-go decision. M2A acceptance is not M2B approval.

Until then, checkpoint and restore remain blocked. M2A must not add checkpoint routes, schema, refs, UI controls, or placeholder handlers that imply support.

---

## 11. Final Acceptance Checklist

### Scope and exclusions

- [ ] M2A contains no checkpoint creation, listing, hidden refs, restore preview, restore execution, or pre-restore checkpoint.
- [ ] No checkpoint database/schema change; `SCHEMA_VERSION` remains 1.
- [ ] No Git write commands, index mutation, branch change, commit, staging, or `.git` modification.
- [ ] No agent, adapter, task/run, approval, terminal, PTY, xterm, search, or later-milestone code.
- [ ] No framework, bundler, npm, package manifest, runtime Python dependency, or CDN.

### CodeMirror

- [ ] CodeMirror 5.65.21 vendored under `web/vendor/codemirror/`.
- [ ] Archive SHA-256, registry integrity, shasum, size, and per-file SHA-256 values verified and recorded.
- [ ] MIT license and AUTHORS present.
- [ ] Manifest records provenance, version, license, acquisition date, and exact file hashes.
- [ ] Only allowlisted static paths are served; unknown vendor paths return 404.
- [ ] Editor loads offline with no external requests.
- [ ] CSP remains strict; no `unsafe-inline` or `unsafe-eval`.
- [ ] Editor falls back to read-only display if CodeMirror fails.
- [ ] One editor instance; no autosave; dirty-state warning works.

### Safe save

- [ ] Save works only for existing supported regular files.
- [ ] SHA-256 `base_sha256` content conflicts return `409 file_conflict` and write nothing; the response includes current hash/mtime/size.
- [ ] Target identity/kind/ownership/mode/path substitution returns `409 file_identity_changed` and writes nothing.
- [ ] Explicit overwrite is deliberate and rechecks content and identity immediately before replacement.
- [ ] Both normal and overwrite saves use the same secure same-directory temporary file: `O_CREAT | O_EXCL | O_NOFOLLOW`, unpredictable name, restrictive initial permissions, supported mode/ownership preservation, file `fsync`, atomic `os.replace`, and directory `fsync` where supported.
- [ ] Post-write verification checks the new target identity, regular-file kind, content hash, size, mode, and ownership; failure returns `file_write_failed` and is reported honestly.
- [ ] Traversal, symlink, `.git`, non-regular, oversized, binary, unsupported-encoding, ownership/mode/identity failure, and root-change cases are rejected without writes.
- [ ] Save body limit is 8 MiB only for `PUT file`; global 64 KiB limit remains.
- [ ] The user’s buffer is preserved on conflict; overwrite is not offered for `file_identity_changed`; no silent overwrite.
- [ ] Save does not touch the Git index, HEAD, branch, or refs.
- [ ] Temporary files are cleaned up on every failure path and after successful saves.
- [ ] The residual same-user TOCTOU limitation is documented honestly; no portable atomic compare-and-swap is claimed.

### Read-only Git

- [ ] Git invocation uses argument lists, `shell=False`, a production/test-matched controlled environment and config, timeouts, and output caps.
- [ ] Git output is read through a bounded streaming reader; no unbounded buffering or parsing occurs before the cap is enforced.
- [ ] Timeout and output-cap paths terminate and reap the complete process group, including spawned children and grandchildren.
- [ ] No shell interpolation, no user-supplied refs/commits, and user paths are literal pathspecs after `--`.
- [ ] Repository detection order maps non-repositories to `not_repository`, subdirectories to `not_repository_root`, bare repositories to `bare_repository` before any `.git` requirement, and unsupported layouts to `unsupported_repository_layout`.
- [ ] Project root must equal the Git top level; subdirectories are unavailable.
- [ ] Standard non-symlink `.git` directory only; worktrees, `.git` files/symlinks, separate gitdirs, and submodule roots are unavailable.
- [ ] Unsafe ownership and unsafe config keys are reported unavailable.
- [ ] Status is bounded, parses `--porcelain=v2 -z`, handles spaces/newlines, treats submodules as opaque gitlinks without submodule recursion/internals, and reports output-cap truncation explicitly.
- [ ] Log is bounded, newest-first, handles unborn repositories, and reports output-cap truncation explicitly.
- [ ] Diff is bounded, supports worktree/staged/path, identifies binary changes, and refuses oversized output with `413` rather than truncating.
- [ ] Non-UTF-8 paths/content are reported unsupported, not misrepresented.
- [ ] Marker-file tests show no unexpected external-program execution, including from an initialized submodule.
- [ ] Read-only Git leaves index, HEAD, branch, refs, worktree content hashes, worktree mtimes, and temporary-file state unchanged.
- [ ] No `refs/ai-platform/*` refs appear.
- [ ] Repository safety failures return the same HTTP 200 `available: false` reason from all Git endpoints; a failed global runner safety gate returns `503 git_unavailable` from all Git endpoints.

### Tests and regression

- [ ] `tests/test_editor.py` and `tests/test_git.py` cover the required cases, including secure temp-file flags/durability where testable, both save paths, identity/content error mapping, post-write verification, bounded streaming, process-group cleanup, output-cap behavior, submodule opacity, environment isolation, and mtime/temp-cleanup non-mutation.
- [ ] `python3 -m unittest tests.test_editor tests.test_git -v` passes.
- [ ] `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v` passes.
- [ ] `python3 -m compileall ai_platform tests` passes.
- [ ] `python3 -m unittest discover -s tests -v` passes.
- [ ] Only the section 9 `test_http.py` `PUT file` probe adaptation changed among M1 tests; no M1 test was renamed.
- [ ] `test_db.py` remains unchanged; no schema version adaptation was applied.
- [ ] The completion report lists the exact M1 test change and confirms no security assertion was lost.
- [ ] Every safety requirement in this checklist is mapped to an automated test or the explicitly documented manual check; none relies only on a plan statement.
- [ ] Manual edit/save/conflict, offline asset, Git unavailable-state, and Git non-mutation checks pass.
- [ ] Server RSS after startup, browsing, editing, and Git views remains under the M1 120 MB target.
- [ ] No checkpoint/restore/terminal/agent/search UI or API placeholders remain.

### Documentation and repository hygiene

- [ ] `web/vendor/README.md` explains provenance and update procedure.
- [ ] `web/vendor/MANIFEST.json` is complete and accurate.
- [ ] No npm caches, tarballs, package directories, source maps, or generated caches are committed.
- [ ] No secrets, temporary indexes, or unrelated files are committed.
- [ ] `PLAN.md`, `M1-REVIEW.md`, `M2-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`, and `M2-IMPLEMENTATION-PLAN.md` are unchanged.
- [ ] M2A approval is not treated as M2B approval.

---

## 12. Planning Status

This plan is complete for review only. Implementation requires separate explicit approval. No application source, tests, configuration, dependencies, or existing planning documents were modified in preparing it. M2A does not authorize checkpoint or restore work.
