# M2A Stage 2 Implementation Report

Status: **PASS**

Stage 2 only was implemented. No HTTP routes, save-body reader, editor UI, vendor assets, Git service, checkpoints, terminal or AI execution, dependency, or schema changes were added. Protected planning and review documents were not edited. Nothing was committed.

## Files Changed

- `ai_platform/files.py` — added bounded text stat/hash support and the safe save transaction:
  - `stat_text_file(relative_path)` and `save_text_file(relative_path, content, base_sha256, resolution=None)`.
  - Descriptor-based classification/hash helpers with bounded reads.
  - Target identity snapshots covering device/inode, kind, uid/gid, mode, link count, size, and mtime.
  - Retained parent-directory descriptors and no-follow target opens.
  - Secure same-directory temporary files, metadata application, fsync, atomic replacement, final recheck, post-write verification, and cleanup.
- `tests/test_editor.py` — added 35 focused stat/save and adversarial failure tests.

## Implemented Behavior

### Stat

- Returns `path`, `size`, `mtime_ns`, `sha256`, `kind`, and `editable`.
- Text files are valid UTF-8, within `max_file_bytes`, and have no NUL in the inspected prefix.
- Binary and oversized files have `sha256: null` and `editable: false`.
- Oversized files are classified from `fstat()` without reading their content.
- Hashes come from the opened descriptor, not a path-based re-open.
- A bounded two-attempt retry is used when file metadata changes during the read.

### Save

- Rejects malformed paths, content, base hashes, and resolution values without writes.
- Rejects missing, symlink, `.git`, non-regular, foreign-owned, hardlinked, special-mode, xattr/ACL-bearing, binary, invalid-UTF-8, and oversized targets.
- Returns `409 file_conflict` with `current_sha256`, `current_mtime_ns`, and `current_size` for stale bases.
- Explicit `resolution="overwrite"` authorizes only the version observed at the initial check.
- Both normal and overwrite saves use the same secure temporary-file path:
  - unpredictable same-directory name with `.ai-platform-save-` prefix and 128-bit random token;
  - `O_CREAT | O_EXCL | O_NOFOLLOW`, with `O_CLOEXEC` when available;
  - initial mode `0600`, then target ownership and ordinary permission bits;
  - file `fsync`, atomic `os.replace` through directory descriptors, and directory `fsync` where supported.
- The final recheck maps content changes to `409 file_conflict` and identity/kind/owner/mode/link/path substitution to `409 file_identity_changed`.
- Post-replacement verification checks the temporary file identity, regular-file kind, content hash, size, mode, uid, and gid. Any mismatch returns `500 file_write_failed`.
- Temporary files and descriptors are cleaned up on success and all tested failure paths.
- Hardlinks, special mode bits, xattrs/ACLs, and foreign ownership are conservatively refused with `409 file_identity_changed` rather than silently dropped.

## Compatibility and Safety Notes

- The existing `read_text_file()` response shape is unchanged.
- Save does not create files or touch Git metadata.
- The residual final-check-to-replacement race is documented in the `save_text_file()` docstring. No portable atomic compare-and-swap is claimed.
- A post-replacement verification failure is reported honestly without an unsafe rollback attempt.
- Directory-fsync `EINVAL`, `ENOSYS`, `ENOTSUP`, and `EOPNOTSUPP` results are treated as unsupported-platform skips; other directory fsync failures are `file_write_failed`.

## Test Results

- Stage 2 gate:
  `python3 -m unittest tests.test_editor tests.test_paths -v`
  Result: **42 tests passed**, 0 failures, 0 errors (35 editor tests plus 7 existing path tests).
- Compile:
  `python3 -m compileall ai_platform tests`
  Result: **exit 0**.
- Full discovery:
  `python -m unittest discover -s tests -v`
  Result: **84 tests passed**, 0 failures, 0 errors in 9.552 seconds (49 prior tests plus 35 Stage 2 tests).
- Diff check:
  `git diff --check`
  Result: **exit 0**, no output.

## Unresolved Issues

None blocking. The documented same-user TOCTOU residual risk remains inherent and is explicitly not claimed as eliminated.
