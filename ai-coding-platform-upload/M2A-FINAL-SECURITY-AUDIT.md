# M2A Final Security Audit

Status: **PASS WITH LIMITATIONS for the audited implemented scope**

Full M2A status: **NOT COMPLETE / NOT READY FOR FINAL M2A SIGN-OFF**

Audit date: 2026-10-31

Scope: M1 read-only foundation, Stage 1 compatibility work, Stage 2 stat/hash and safe-save primitives, BLOCKER-1, and ISSUE-1, against the current working tree, `M2A-IMPLEMENTATION-PLAN.md`, `M2A-PLAN-CORRECTIONS.md`, `M2A-STAGE2-REVIEW.md`, `M2-SAFETY-ADDENDUM.md`, `M2A-STAGE2-SECURITY-AUDIT.md`, `M2A-BLOCKER-RE-AUDIT.md`, and `M2A-ISSUE1-FIX-REPORT.md`.

Constraints observed:

- No source or test files were edited.
- No dependencies were installed and no commit was made.
- The only workspace file created by this audit is this report.
- Additional probes used temporary directories under `/tmp` and did not modify the workspace.
- Prior PASS claims were not treated as evidence; behavior was re-checked against current source and tests.

## Decision

**PASS WITH LIMITATIONS for the audited implemented scope.** No new security-relevant blocker was found in M1, Stage 1, Stage 2, BLOCKER-1, or ISSUE-1.

This is not a PASS for all of M2A. The current HTTP dispatch exposes no `stat_text_file()` or `save_text_file()` route, and the editor UI, save request-body reader, Git service, vendor assets, and other Stage 3+ work are not implemented. Route-level save authorization, CSRF, body limits, and editor behavior therefore cannot be audited yet.

Two non-blocking issues and several limitations remain:

1. `_verify_replacement()` does not independently enforce `st_nlink == 1`; a same-user hardlink race can make a save report success with the target at `nlink=2`.
2. Required automated adversarial coverage is still incomplete even though most of the behavior was manually verified during this audit.
3. Several pre-existing M1 error-mapping and filesystem-race limitations remain, documented below.

Recommendation: accept the audited M1 + Stage 1 + Stage 2 + BLOCKER-1 + ISSUE-1 security work with these limitations, keep M2A open, add the missing hardening/tests, and re-audit when Stage 3+ is implemented.

## Verification Commands

| Command | Result | Log |
|---|---|---|
| Two BLOCKER-1 regression tests | 2 passed, 0 failures, 0 errors, 0.006 s | `/tmp/m2a-final-blockers.log` |
| `python3 -m unittest tests.test_editor -v` | 51 passed, 0 failures, 0 errors, 0.114 s | `/tmp/m2a-final-editor.log` |
| `python3 -m unittest tests.test_editor tests.test_paths -v` | 58 passed, 0 failures, 0 errors, 0.125 s | `/tmp/m2a-final-focused.log` |
| `python3 -m unittest discover -s tests -v` | 100 passed, 0 failures, 0 errors, 9.416 s | `/tmp/m2a-final-full.log` |
| `python -m compileall ai_platform tests` | passed; only directory-listing output | `/tmp/m2a-final-compileall.log` |
| `git diff --check` | passed; empty output | `/tmp/m2a-final-diff-check.log` |

Current HEAD: `23f5737 Build M1 secure local foundation`.

Current source diff is limited to `ai_platform/config.py`, `ai_platform/files.py`, `ai_platform/http_server.py`, and `ai_platform/security.py`. The working tree also contains the pre-existing untracked planning/audit documents and `tests/test_editor.py` / `tests/test_stage1.py`.

Passing tests do not by themselves clear the non-blocking findings below; manual probes and source review were used for the untested cases.

## Prior Findings Status

### BLOCKER-1: CLOSED

Root replacement and nested-parent relocation during save are now rejected before replacement:

- Root replacement with a different real directory: `403 project_root_changed`.
- Nested parent relocation: `409 file_identity_changed`.

The save path revalidates the root and every containing directory against the original device/inode snapshots immediately before `os.replace()`, then uses the revalidated parent descriptor for replacement, directory fsync, and post-replacement verification. The two regression tests pass and real-filesystem probes confirmed unchanged original/moved bytes, unchanged decoys, and no temporary-file leftovers.

Residual same-user relocation after that revalidation remains a documented limitation, not a regression.

### ISSUE-1: CLOSED for the approved 25-case scope

The `fstat`, close, and temporary-cleanup failure mappings are now implemented and covered by 14 new tests. Full-suite coverage increased from 86 to 100 tests. The fix preserves success or the earlier error on cleanup-close failure, reports post-replacement verification failures as `500 file_write_failed`, and does not mask existing errors with cleanup failures.

The deliberate Case 15 combined close-and-unlink failure can still leave a temporary name; that is documented and tested.

### ISSUE-2: PARTIALLY OPEN

The original Stage 2 audit's required adversarial coverage was not fully added by the ISSUE-1 fix. Root/nested substitution tests were added, but automated coverage is still missing for several final-verification, ownership, cleanup, and hardlink-race cases listed below.

Most of those behaviors were manually verified in this audit, but they are not mechanically protected against regression.

## Security Assessment by Area

### Path containment and directory identity

**PASS with documented same-user limitations.**

- Registered roots are canonicalized, must be absolute directories, final-component symlinks are rejected, and `/`, `/proc`, `/sys`, and `/dev` are denied (`ai_platform/security.py:204-231`).
- M1 listing/reading uses descriptor-relative traversal with `O_NOFOLLOW` / `O_DIRECTORY` where available (`ai_platform/files.py:186-270`).
- Save captures root and per-parent device/inode snapshots and revalidates them before replacement (`ai_platform/files.py:193-260`, `ai_platform/files.py:661-745`).
- Root replacement, nested relocation, missing nested paths, symlink substitution, non-directory substitution, and identity changes fail closed before replacement.
- `.git` path components are blocked exactly (`ai_platform/security.py:181-201`).

Limitations:

- Revalidation is not an atomic ancestry compare-and-swap. A same-user process can relocate a directory after revalidation and before/during replacement. This is documented in the save docstring and cannot be fully prevented against a same-user writer without stronger OS locking or `openat2`-style guarantees.
- `.git` blocking is exact-case only. On a case-insensitive filesystem, a differently cased Git directory may be reachable. Linux default behavior is exact-case.
- Inode identity uses device/inode without a filesystem generation number; inode reuse within a race window is theoretically possible. This is a same-user race, not a privilege boundary.

### Stat and read primitives

**PASS for implemented behavior; pre-existing M1 error-mapping gaps remain.**

- `stat_text_file()` uses bounded reads, opens the target once per attempt, retries once if unstable, and returns `editable: false` for oversized/binary/non-text content (`ai_platform/files.py:368-438`).
- M1 `list_directory()` and `read_text_file()` remain bounded by file and directory limits and skip symlinks/special entries.
- File content is returned as data and rendered with `textContent` in the UI, not HTML.

Limitations:

- `stat_text_file()` returns the last snapshot after two unstable attempts. It is advisory and does not claim atomic path-level consistency.
- Binary detection checks NUL only in the first 8192 bytes; a NUL later in an otherwise valid UTF-8 file can be classified as text. This is a display/edit classification limitation, not an access-control bypass.
- M1 `_open_file()`, `list_directory()`, and `read_text_file()` still contain raw `os.close()`, `os.fstat()`, and `os.read()` paths. A rare close/read/fstat failure can surface as a generic `500 internal_error` instead of a stable file error. This is pre-existing, read-only, and does not cause data loss.
- `list_directory()` may scan many skipped symlink/special entries before reaching the visible-entry cap. This is a local CPU/IO cost, not a data exposure.

### Save transaction

**PASS with one hardening issue.**

- Saves require a regular file owned by the effective user, `nlink == 1`, no special mode bits, no extended attributes/ACLs, and a text/UTF-8 target within the size limit (`ai_platform/files.py:448-489`).
- Temporary files use `.ai-platform-save-` + 128-bit random names, `O_CREAT | O_EXCL | O_NOFOLLOW`, mode `0600`, same-directory replacement, file fsync, and directory fsync (`ai_platform/files.py:502-528`, `ai_platform/files.py:618-624`).
- Target mode and ownership metadata are preserved; group ownership is applied with `fchown` when needed and final metadata is rechecked (`ai_platform/files.py:530-560`).
- Content is rechecked immediately before replacement; stale content returns `409 file_conflict` with current hash/mtime/size.
- Failures before `os.replace()` leave the original target unchanged and clean temporary files, except the deliberately tested combined close-and-unlink failure. Failures after replacement may report `500 file_write_failed` while the new bytes remain; no rollback is attempted.
- Stable save errors include `403 project_root_changed`, `409 file_identity_changed`, `409 file_conflict`, `413 file_too_large`, `415 binary_file` / `unsupported_encoding`, `400 not_a_file` / `invalid_path` / `path_too_long`, and `500 file_write_failed`.

Post-replacement verification checks regular-file kind, device/inode/uid/gid/mode/link count identity, size, extended attributes, and SHA-256 (`ai_platform/files.py:626-658`). It correctly reports size, kind, uid, gid, mode, hash, and identity mismatches as `500 file_write_failed`.

The remaining hardening issue is the missing independent `st_nlink == 1` check after replacement. `_apply_temp_metadata()` checks `nlink == 1` before the temp identity is captured, but `_verify_replacement()` trusts that captured identity. A same-user process that hardlinks the temporary inode after metadata application but before identity capture makes verification accept `nlink=2`.

### Limits and local denial of service

**PASS for implemented limits; local-only caveats remain.**

- URL length 8 KiB, JSON body 64 KiB, file display/save 1 MiB, directory entries 2000, SSE clients 4, request timeout 30 s, and SSE replay limit 1000 are enforced.
- JSON bodies require exactly one `Content-Length`, reject `Transfer-Encoding`, require `application/json`, and reject non-object payloads (`ai_platform/http_server.py:270-296`).
- There is no request-rate limit. The server is loopback-only and the startup token is high entropy, so this is a local authenticated-user concern.
- The event table is not pruned. An authenticated local user can grow the database through repeated project events. This is a local disk-growth limitation, not a privilege boundary.
- `max_save_body` and the Git limits are configured but unused until Stage 3+.

### Authentication, sessions, CSRF, Host, and Origin

**PASS for implemented M1 behavior.**

- Startup token is 256-bit URL-safe, single-use, expires after 10 minutes, and is compared with `hmac.compare_digest`.
- Session IDs and CSRF tokens are 256-bit URL-safe values. Sessions have absolute and idle expiry, are capped at 8, and are stored only in server memory.
- Session cookie is `HttpOnly; SameSite=Strict; Path=/` with an absolute `Max-Age`. It does not set `Secure` because the server is HTTP loopback-only.
- State-changing requests require `Origin` validation; authenticated project mutations also require the `X-CSRF-Token` header.
- Host validation allows only `127.0.0.1` or `localhost` with the configured port, blocking DNS-rebinding style Host values.
- Origin validation allows only `http`, loopback hostnames, the configured port, and no credentials/query/fragment.
- No CORS response headers are emitted.

Origin/Host fuzzing found no raw exceptions. Malformed origins returned `403 origin_not_allowed`; malformed hosts returned stable `400`/`403` errors. Leading/trailing whitespace was stripped by URL parsing; raw newlines cannot appear in HTTP header values. Leading-zero and unusual loopback port spellings were accepted only when they resolved to the configured loopback port.

Limitations:

- No login/request rate limiting; token entropy makes remote brute force impractical, and the server is loopback-only.
- `validate_origin()` treats a missing/zero port as default port 80. This is not exploitable on the default non-80 port and does not bypass CSRF.
- Cookies are not `Secure` and no HSTS is sent because the server is HTTP loopback-only.
- SSE connections use `valid()` for expiry checks without refreshing idle time, so an otherwise active SSE stream can expire after the idle window. This is conservative, not a security weakness.

### Security headers and web UI

**PASS for inspected UI.**

- Responses include CSP, `nosniff`, `no-referrer`, `DENY` framing, Permissions Policy, COOP/CORP, and `Cache-Control: no-store` (`ai_platform/security.py:164-178`).
- CSP uses `default-src 'none'`, `script-src 'self'`, `style-src 'self'`, `connect-src 'self'`, `base-uri 'none'`, `form-action 'self'`, `frame-ancestors 'none'`, and `object-src 'none'`.
- UI rendering uses `textContent` / `createElement` for project names, paths, file names, file content, and errors. No `innerHTML`, `eval`, or `document.write` was found in the inspected `web/app.js` and `web/api.js`.
- API requests use same-origin credentials and encode path query values with `encodeURIComponent`.
- The login token input is a password field, cleared after login, and the token is not stored in local/session storage.

### Database and event stream

**PASS for implemented M1 behavior.**

- SQL is parameterized; project paths are unique; data directory is `0700`; database and lock files are `0600`; SQLite uses WAL and foreign keys.
- Event payloads are JSON-encoded, SSE frames are JSON-encoded with `ensure_ascii=True`, and SSE requires authentication.
- SSE subscriber count is capped and slow subscribers are dropped with a gap signal.

Limitations:

- Event replay/order under concurrent publishes can drop an out-of-order event for a live subscriber, but replay/gap handling is available. This is an event-delivery consistency limitation, not an access-control issue.
- `Last-Event-ID` validation uses `.isdigit()` followed by `int()` without catching `ValueError` (`ai_platform/http_server.py:374-380`). Values such as `"²"` or strings longer than Python's integer-conversion limit raise `ValueError` and produce a generic `500 internal_error`. This is pre-existing M1 behavior, requires authentication, and is not a bypass.

## Findings

### BLOCKER

None in the audited implemented scope.

### ISSUE

#### ISSUE-A: Post-replacement verification does not independently enforce `nlink == 1`

`_apply_temp_metadata()` checks the temporary file's `nlink == 1` before capture (`ai_platform/files.py:530-560`), but `_verify_replacement()` only compares the captured identity and does not re-check `info.st_nlink == 1` independently (`ai_platform/files.py:626-658`).

A same-user process can hardlink the temporary inode after `_apply_temp_metadata()` and before the temporary identity capture. The save then succeeds with both the target and the attacker link at `nlink=2`, sharing the replacement bytes. A hardlink added after replacement instead produces `500 file_write_failed` with the target at `nlink=2`.

This is same-user only and provides no privilege boundary: that user can already modify the target directly. It still violates the conservative single-link invariant and the verification contract. Recommended fix: add an independent `st_nlink == 1` check in `_verify_replacement()` and a regression test for both hardlink timing windows.

#### ISSUE-B: Required automated adversarial coverage remains incomplete

The following Stage 2 audit cases are still not automated, although most were manually verified in this audit:

- Final target becoming binary, invalid UTF-8, or oversized between checks.
- Final target gaining an ACL/xattr.
- Post-replacement verification mismatch for size, regular-file kind, uid, gid, and owner metadata.
- Actual `fchown` ownership application success and failure.
- Kind and group/owner substitution before the final recheck.
- Temporary-file xattr refusal and temporary-name collision exhaustion cleanup.
- Temporary hardlink race before/after replacement verification.
- Cleanup on every remaining failure branch.
- Real Git index/HEAD/refs snapshot rather than only files under a fake `.git` directory.

Manual probes confirmed the expected fail-closed behavior for the non-editable, ACL, kind, gid, ownership, xattr, collision, and verification-mismatch cases. The hardlink race is the exception: it demonstrates ISSUE-A rather than a passing behavior.

This is non-blocking for the current primitive because the behavior was manually verified, but it should be fixed before save is exposed over HTTP or M2A is closed.

### INFORMATIONAL

- **Same-user races remain.** Temp-name substitution, ancestry relocation after revalidation, post-replacement modification, and hardlink timing are same-user races. They can produce an honest failure or, for the hardlink case, a success with an extra link. They do not cross a user/privilege boundary.
- **Fail-closed usability limits.** Files owned by another user, hardlinked files, files with ACLs/xattrs, and files with special mode bits cannot be saved even if the current user has write permission. This is conservative and intentional.
- **M1 raw error mapping.** `_open_file()`, `list_directory()`, and `read_text_file()` still have raw close/read/fstat paths (`ai_platform/files.py:262-355`). This predates M2A and is read-only.
- **`Last-Event-ID` conversion.** The `.isdigit()`/`int()` gap described above is a stable-error issue, not an access-control issue.
- **Case-insensitive `.git` caveat.** Exact-case `.git` blocking may be insufficient on case-insensitive filesystems.
- **Directory scan cost.** Skipped entries are scanned before the visible-entry cap, allowing local CPU/IO cost.
- **No rate limiting / unbounded event log.** Local authenticated-user concerns only.
- **Cookie/HSTS.** No `Secure` cookie or HSTS because the server is HTTP loopback-only.
- **`O_CLOEXEC` gaps.** Directory fds and the lock fd are not consistently close-on-exec; this matters if a future Git subprocess is added.

## Manual Probe Evidence

All probes used temporary directories and the real `ProjectFiles` save path unless noted.

| Probe | Result |
|---|---|
| Root replaced by real directory during save | `403 project_root_changed`; original/decoy bytes unchanged; no temp |
| Nested parent relocated during save | `409 file_identity_changed`; moved bytes unchanged; original path gone; no temp |
| Initial target with ACL | `409 file_identity_changed`; bytes unchanged; no temp |
| Final target becomes binary/NUL | `415 binary_file`; external bytes remain; no temp |
| Final target becomes invalid UTF-8 | `415 unsupported_encoding`; external bytes remain; no temp |
| Final target becomes oversized | `413 file_too_large`; external bytes remain; no temp |
| Final target gains ACL/xattr | `409 file_identity_changed`; target unchanged; no temp |
| Final target becomes a directory | `409 file_identity_changed`; directory remains; no temp |
| Final target gid changes | `409 file_identity_changed`; bytes unchanged; no temp |
| Ownership preservation (target gid 963) | success; target gid preserved; no temp |
| `fchown` failure | `409 file_identity_changed`; target bytes unchanged; no temp |
| Verification size mismatch | `500 file_write_failed` |
| Verification hash mismatch | `500 file_write_failed` |
| Verification uid/gid/mode/kind mismatch | `500 file_write_failed` |
| Temp xattr refusal | `409 file_identity_changed`; target unchanged; no temp |
| Temp collision exhaustion | `500 file_write_failed`; target unchanged; pre-existing collision file remains |
| Hardlink added before temp identity capture | save succeeds; target and attacker link both `nlink=2`, same inode, replacement bytes |
| Hardlink added after replacement | `500 file_write_failed`; target and attacker link both `nlink=2`, replacement bytes |
| Origin/Host fuzzing | no raw exceptions; malformed values rejected with stable `400`/`403` |
| `Last-Event-ID` `"²"` / very long digit string | `ValueError` reaches generic handler; `500 internal_error` (pre-existing) |

## Required Follow-Up

1. Add an independent `st_nlink == 1` check in `_verify_replacement()` and regression tests for hardlinks before and after replacement.
2. Add the missing adversarial tests listed in ISSUE-B, especially final non-editable/ACL cases, verification size/kind/uid/gid mismatches, real `fchown` success/failure, and cleanup branches.
3. Fix or explicitly track the pre-existing M1 `Last-Event-ID` `ValueError` mapping and the raw close/read/fstat error paths.
4. When Stage 3+ adds an HTTP save route, enforce the session, Origin, CSRF, JSON `Content-Type`, `Content-Length`, `max_save_body`, and `max_file_bytes` controls there, then re-audit the route.
5. Keep the documented same-user race limitations visible in the save docstring and API documentation.
6. Do not close full M2A until Stage 3+ is implemented and audited.
