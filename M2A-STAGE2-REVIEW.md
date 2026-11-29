# M2A Stage 2 Review

Status: **PASS**

Read-only planning and implementation-readiness inspection completed. Only this report was created. No application source, test, configuration, dependency, vendor, or protected planning/review document was edited.

## Files Inspected

- `M2A-IMPLEMENTATION-PLAN.md` sections 3, 4.3, 4.4, 4.8, 6.10, 7.1, 8 Stage 2/3, and 11.
- `M2A-PLAN-CORRECTIONS.md`.
- `M2A-STAGE1-REVIEW.md` and `M2A-STAGE1-FINAL-AUDIT.md`.
- Stage 1 changes in `ai_platform/config.py`, `ai_platform/security.py`, `ai_platform/http_server.py`, and `tests/test_stage1.py`.
- `ai_platform/files.py`, `ai_platform/security.py`, `ai_platform/projects.py`, and the current file-route wiring in `ai_platform/http_server.py`.
- `tests/test_paths.py`, `tests/test_http.py`, and `tests/__init__.py`.
- Current Git status and diffs.

## Exact Stage 2 Scope

Stage 2 modifies only `ai_platform/files.py` and starts `tests/test_editor.py` with primitive tests.

Required work:

- Add bounded text stat/hash helpers and `save_text_file()` using the existing fd-relative, no-follow `ProjectFiles` model.
- Capture the target identity (device/inode, regular-file kind, owner, mode), size, mtime, and initial SHA-256 before the conflict decision.
- Use the same secure same-directory temporary-file path for normal and explicit-overwrite saves.
- Revalidate target identity/kind/owner/mode and content immediately before replacement.
- Atomically replace via same-directory `os.replace`, fsync the file and directory where supported, then verify the replacement.
- Clean up temporary files and descriptors on every failure path.
- Add unit tests for stat/hash, both save paths, conflicts, overwrite rechecks, temporary-file mechanics, permissions/ownership, substitution, replacement failure, cleanup, and verification failure.

Stage 2 must not add HTTP routes, the 8 MiB request-body reader, M1 `PUT file` test adaptation, editor UI, vendor assets, Git service, checkpoints, terminal execution, AI execution, dependencies, or schema changes. Those belong to later stages. The global 64 KiB JSON limit must remain untouched.

Stage 2 gate from the plan:

```sh
python3 -m unittest tests.test_editor tests.test_paths -v
python3 -m compileall ai_platform tests
```

## Interfaces to Reuse

- `ProjectFiles.root`, `max_file_bytes`, `max_dir_entries`, and `max_path_length`.
- `_check_root()`, `_dir_flags()`, and `_open_dir()` for unchanged-root and fd-relative no-follow traversal.
- `_open_file()` as a pattern only; it closes the directory descriptor and must not be reused as the save primitive.
- `relative_parts()` for every project-relative path, including `.git`/traversal rejection.
- `map_os_error()`, `AppError`, and the Stage 1 `AppError.details` support.
- Existing `read_text_file()` behavior must remain unchanged in Stage 2; the Stage 3 route will add `sha256`, `mtime_ns`, and `editable` to the response.

## New Stage 2 Interfaces

- Public `stat_text_file(relative_path)` returning the section 4.3 metadata shape.
- Public `save_text_file(relative_path, content, base_sha256, resolution=None)` returning the section 4.4 success shape.
- Private helpers for bounded open-file hash/classification, target identity capture, retained parent-directory descriptor, secure temporary creation/write/fsync, final revalidation, atomic replacement, post-write verification, and safe cleanup.

Exact Python signatures may be chosen during implementation, but they must preserve these contracts and reject malformed `base_sha256`/`resolution` safely. Stage 3 owns request-body parsing, unknown-field rejection, and the Content-Length/save-body cap.

## Required Metadata and Hash Behavior

- Resolve paths only through `relative_parts()`; reject empty file paths, traversal, absolute paths, NUL, `.git`, symlinks, non-regular entries, missing files, and changed roots using existing behavior.
- Open the target with `O_NOFOLLOW` and derive metadata from the same opened descriptor used for the bounded read.
- Capture `size` and `mtime_ns` from `fstat()`. `mtime_ns` must be an integer from `st_mtime_ns`.
- Determine `oversized` from `fstat().st_size > max_file_bytes` before reading; do not read or hash an oversized file.
- For non-oversized files, read at most `max_file_bytes + 1` bytes. If the read exceeds the limit, return `oversized`.
- Check NUL in the bounded inspected prefix used by M1 (8 KiB) and require full-file valid UTF-8 for `kind: "text"`.
- `kind: "text"` requires `sha256` of the full file, `editable: true`, and no unbounded read.
- `kind: "binary"` covers NUL or invalid UTF-8; `sha256` may be `null` and `editable` is false.
- `kind: "oversized"` requires `sha256: null` and `editable: false`.
- Hash only the bytes read from the opened descriptor; do not re-open by path to hash. This avoids hashing a different inode.
- Stat is advisory under concurrent modification. Capture `fstat()` before and after the bounded read; a bounded retry is acceptable, but the implementation must not claim an impossible atomic path snapshot. Save performs the authoritative final recheck.
- Close every file and directory descriptor in `finally` blocks.

## Required Save Behavior

1. Open the existing target through a retained parent-directory fd with no-follow semantics. Capture device/inode, regular-file kind, uid/gid, mode, size, mtime, and bounded initial hash.
2. Reject a target that is not a current-user-owned, supported text regular file. Missing target remains 404. Oversized current content is 413; binary/unsupported encoding is 415.
3. If the initial hash differs from `base_sha256` and `resolution` is absent, return `409 file_conflict` with `current_sha256`, `current_mtime_ns`, and `current_size` in `details`; write nothing.
4. Explicit `resolution: "overwrite"` authorizes overwriting only the version observed in step 1. It does not authorize an intervening content or identity change.
5. Create an unpredictable same-directory temporary file with `O_CREAT | O_EXCL | O_NOFOLLOW`, restrictive initial mode `0600`, and close-on-exec if available.
6. Write all encoded content, apply supported ownership and mode, and fsync the temporary file. Apply ownership before mode so chown cannot clear the restored mode.
7. Preserve only conditions that can be applied and verified exactly. If uid/gid, mode, ACL/xattr, link, or filesystem semantics cannot be preserved, refuse with `409 file_identity_changed` before replacement rather than silently dropping them.
8. Immediately before replacement, re-open/revalidate the target path through the retained parent fd. A changed device/inode/uid/gid/mode/kind means `409 file_identity_changed`. A changed content hash means `409 file_conflict`.
9. If the final target is no longer bounded text (now oversized, binary, or invalid UTF-8), reject it as no longer editable/oversized before hashing unbounded data or replacing; do not emit a conflict whose required current hash cannot be produced safely.
10. Capture the temporary file identity, call same-directory `os.replace`, then fsync the directory where supported. Directory-fsync unsupported errors may be skipped; actual I/O failures are `500 file_write_failed`.
11. Verify through the parent fd that the path resolves to the temporary file identity, is a regular file, and has the expected hash, size, mode, uid, and gid. Any mismatch is `500 file_write_failed`; never report success.
12. Remove the temporary name on every failure path where safe, including replacement/hash/fsync/verification failures. Post-replacement verification failure must not attempt an unsafe rollback.
13. Check the registered root before opening and immediately before replacement; reject a changed root without writing.
14. Document the residual final-validation-to-replacement race. Do not claim portable atomic content compare-and-swap.

## Implementation Decisions Required by Unspecified Details

These are resolved conservatively within the plan's allowed “refuse unsupported conditions” behavior:

- **Mode:** preserve ordinary permission bits and ownership; treat setuid/setgid/sticky and any mode that cannot be restored exactly as unsupported unless a reviewed exact-preservation path exists. Refuse before replacement.
- **ACL/xattrs:** either copy and verify them exactly, or refuse with `file_identity_changed`. Never silently drop them by replacing the target; the conservative default is refusal.
- **Hardlinks:** the plan does not define hardlink semantics. Atomic replacement breaks hardlinks, so treat `st_nlink != 1` as unsupported and refuse, or explicitly document and test another safe policy before implementation.
- **Non-text at final recheck:** reject as `file_too_large`/`file_not_editable` rather than attempting an unbounded hash for conflict details.
- **Stat concurrency:** return a bounded descriptor snapshot or bounded retry; do not promise path-level atomicity. Save remains authoritative.

These details do not require a protected-plan change because the plan explicitly permits refusing unsafe/unsupported ownership, mode, ACL/xattr, or filesystem conditions, and requires rejecting non-editable targets.

## Required Tests

Stat/hash tests:

- Text file metadata and stable/change-sensitive SHA-256.
- Binary/NUL, invalid UTF-8, and oversized classification without unbounded reads.
- Symlink, traversal, `.git`, non-regular, missing, and changed-root rejection.
- Descriptor cleanup and no path-based re-open for hashing.

Save tests:

- Successful normal and explicit-overwrite saves; returned hash/size/mtime; exact UTF-8 and newline round-trip.
- Target identity and initial hash captured before the conflict decision.
- Both paths use the same secure temp path and flags; unpredictable name; `0600` initial mode; ownership/mode application; file fsync; `os.replace`; directory fsync or documented skip.
- Stale base hash returns `409 file_conflict` with current hash/mtime/size and leaves bytes unchanged.
- Overwrite succeeds after conflict and rechecks the conflict-observed hash.
- Content change between checks, including after overwrite, aborts without replacing.
- Symlink/inode/owner/mode/kind/path substitution returns `409 file_identity_changed` without writing through the substitute.
- Replacement/rename and post-replacement verification failures return `file_write_failed`, retain the original or report honestly, and remove the temporary file.
- Temporary-file cleanup on success and every failure path.
- Missing, oversized, binary, unsupported-encoding, traversal, symlink, `.git`, non-regular, and changed-root targets reject without writes.
- NUL, oversized content, non-string content, and unencodable text reject without writes.
- Permission preservation and unsupported mode/ownership/ACL/xattr/link refusal.
- Failure injection proves no partial replacement and no stray temporary file.
- Save does not alter `.git`, the index, HEAD, branches, or refs.

## Risks

- DLL/OS-specific fsync and ACL/xattr behavior varies; tests must skip only documented unsupported platform operations, never core security checks.
- Mocking `os.open`/`os.replace`/`os.fsync` can be brittle. Prefer wrappers that observe real calls or narrowly patch the module under test while still exercising cleanup.
- A post-replacement failure means the target may already contain new bytes; the implementation must report `file_write_failed` honestly and must not claim rollback.
- Concurrent stat is inherently advisory; save's final recheck remains the security boundary.
- Hardlink, special-mode, and xattr behavior is not fully specified by the plan; the conservative refusal policy above must be documented in the implementation.

## Test Results

Current full suite:

```sh
python -m unittest discover -s tests -v
```

Result: **49 tests passed**, 0 failures, 0 errors, 0 skipped.

The Stage 2 gate cannot run until `tests/test_editor.py` exists; the current suite is the Stage 1 baseline and remains green.

## Decision

**PASS for beginning Stage 2 implementation**, using the conservative resolutions above. No plan contradiction or blocking missing requirement was found. No application source or test changes are needed before Stage 2 begins.
