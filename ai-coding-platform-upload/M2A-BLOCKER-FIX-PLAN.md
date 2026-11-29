# M2A BLOCKER-1 Fix Plan

Status: proposed; not implemented

Scope: `BLOCKER-1` from `M2A-STAGE2-SECURITY-AUDIT.md` only. No source or test files were edited for this plan. No formatters, dependency installs, or commits were performed.

## Finding Confirmation

The audit finding is valid. `ProjectFiles.save_text_file()` retains a `parent_fd` opened through `_open_dir()` and later uses that same fd for `os.replace()` and verification. `_check_root()` only resolves the root path and compares its string; neither the root directory's device/inode nor the identities of the traversed parent directories are retained or revalidated.

As a result, if the root is renamed and a different real directory is created at the same path, or if a nested parent is moved outside the root, the final checks still pass. The stale fd continues to refer to the moved directory, and the save can report success after replacing a target outside the intended path.

This is distinct from the documented final content compare-and-swap race. It is a missing path-ancestry binding and can be fixed within the existing API shape.

## Minimal Design

No public API, HTTP route, configuration, M1 read path, or unrelated Stage 2 behavior needs to change. The fix adds internal directory snapshots and a final ancestry revalidation in the save path.

### 1. Add directory identity snapshots

Add internal frozen data structures, for example:

```python
@dataclass(frozen=True, slots=True)
class _DirIdentity:
    device: int
    inode: int

@dataclass(frozen=True, slots=True)
class _DirSnapshot:
    relative_parts: tuple[str, ...]
    identity: _DirIdentity
```

`_DirIdentity` is derived from `os.fstat(fd).st_dev` and `st_ino`. Do not use directory mode, uid/gid, link count, mtime, or ctime for identity: creating and removing the temporary file legitimately changes directory metadata, while device/inode remain the identity of the opened directory.

`_DirSnapshot.relative_parts` records the root-relative location of the directory: `()` for the root, `("a",)` for `a`, `("a", "b")` for `a/b`, and so on.

### 2. Track the traversal

Refactor the current `_open_dir()` traversal into an internal tracked form, for example:

```python
def _open_dir_tracked(
    self,
    parts: tuple[str, ...],
    *,
    expected: tuple[_DirSnapshot, ...] | None = None,
) -> tuple[int, tuple[_DirSnapshot, ...]]:
    ...
```

Keep `_open_dir()` as a small wrapper that calls `_open_dir_tracked(parts)` and returns only the fd, so existing M1 callers retain their behavior.

`_open_dir_tracked()` must:

1. Call `_check_root()` as today to retain the canonical root-path check.
2. Open the root with the existing no-follow, directory flags.
3. `fstat()` that root fd and record the first snapshot with `relative_parts == ()`.
4. For every component, stat it with `dir_fd` and `follow_symlinks=False`, reject symlinks/non-directories as today, open the next directory with the same no-follow flags, then `fstat()` the opened fd and record a snapshot for that prefix.
5. Close each superseded fd and every fd on failure in `finally` blocks, as `_open_dir()` does now.
6. When `expected` is supplied, compare each new snapshot's device/inode and root-relative location with the expected snapshot at the same position. A mismatch is a failed revalidation.

Record identity from the opened directory fd, not from a path stat. That ensures the snapshot describes the directory actually reached by the traversal.

### 3. Capture the save-start ancestry

In `save_text_file()`, replace:

```python
parent_fd = self._open_dir(parts[:-1])
```

with:

```python
parent_fd, ancestry = self._open_dir_tracked(parts[:-1])
```

The first snapshot is the registered root identity for this save transaction; the remaining snapshots are every containing directory opened while reaching the target's parent. The snapshots are local to the save operation, so M1 `ProjectFiles` construction and stat/list behavior are unchanged.

### 4. Revalidate immediately before replacement

After `_recheck_target()` and immediately before `os.replace()`, re-open the full parent ancestry using the expected snapshots:

```python
revalidated_parent_fd, _ = self._open_dir_tracked(
    parts[:-1],
    expected=ancestry,
)
```

This must happen after temporary-file write/fsync/close and after the target content recheck, and immediately before replacement. It re-establishes:

- the root path still resolves canonically to the root;
- the root fd still has the original device/inode;
- every nested directory still exists at the same root-relative location and still has the same device/inode;
- the reached parent directory is the same directory originally traversed.

Then use `revalidated_parent_fd` for `os.replace()`, `_fsync_directory()`, and `_verify_replacement()`. This avoids validating one directory and then replacing through a different stale fd. `temp_name` was created in the original parent fd; after successful ancestry revalidation the original and revalidated fds refer to the same directory, so the temporary name is still the correct one.

Keep the original `parent_fd` alive for temporary-file cleanup. If revalidation fails, the temporary file is removed through the original parent fd, which is exactly where it was created, even if that directory has been moved outside the root.

### 5. Error mapping

Use existing stable errors; do not introduce a new code.

| Condition | Error |
| --- | --- |
| Root path missing during revalidation | `404 project_root_not_found` |
| Root path no longer canonical, is a symlink/non-directory, or root fd device/inode differs | `403 project_root_changed` |
| Root path inaccessible | `403 project_root_denied` |
| Nested directory missing, replaced with another real directory, replaced with a symlink/non-directory, or its device/inode differs | `409 file_identity_changed` |

The final revalidation must run before `os.replace()`, so all of these failures leave the target unreplaced and then clean up the temporary file. Root identity mismatch is reported as `project_root_changed`; nested ancestry mismatch is a target-path substitution and is reported as `file_identity_changed`.

During the final revalidation, nested lookup failures that mean the known ancestry no longer resolves (for example `ENOENT`, `ENOTDIR`, `ELOOP`, or a changed directory identity) must map to `file_identity_changed`, not to a generic `not_found`, `symlink_rejected`, `invalid_path`, or `internal_error`. Root-specific failures retain the existing root errors. Initial traversal without `expected` preserves the current M1 error behavior.

### 6. Descriptor, temporary-file, and verification behavior

- Keep using `O_NOFOLLOW`, `O_DIRECTORY`, fd-relative `os.open()`/`os.stat()`, and same-directory temporary creation.
- Keep the existing temp-file flags, random name, restrictive mode, metadata application, and file fsync.
- Keep temp cleanup in `finally` through the original parent fd.
- Close `revalidated_parent_fd` in a `finally` block; if revalidation fails, close it inside the helper before raising.
- Perform directory fsync and post-replacement verification through `revalidated_parent_fd`.
- Do not add rollback after replacement; post-replacement verification failures remain honestly reported as `file_write_failed`.
- Do not change `_verify_replacement()`'s identity/hash/size/mode/uid/gid checks.

## Tests

Add two deterministic tests to `tests/test_editor.py`. Both should inject the race by wrapping `ai_platform.files._write_all()` so the wrapper first calls the real writer, then performs real filesystem operations. No mocked return value should substitute for the revalidation.

### Test A: Root replaced by a different real directory at the same path

1. Save `text.txt` with a known base hash.
2. During `_write_all()`:
   - rename the project root to a path outside the root, such as `self.base / "moved-root"`;
   - create a new real directory at the original root path;
   - create a decoy `text.txt` in the new root with different bytes.
3. Assert save raises `403 project_root_changed`.
4. Assert the moved original root still has its original bytes and the decoy root is unchanged.
5. Assert no `.ai-platform-save-*` temporary file remains in either the moved root or the new root.

Do not use a symlink at the original root path for this test; the point is a different real directory with the same path string.

### Test B: Nested parent moved outside the root

1. Use the existing `subdir/inner.txt` target, or create a dedicated nested fixture.
2. Save with a known base hash.
3. During `_write_all()`, rename the nested parent directory to a path outside the root, for example `self.root / "subdir"` to `self.base / "moved-subdir"`.
4. Assert save raises `409 file_identity_changed`.
5. Assert the target in the moved directory still has its original bytes.
6. Assert no `.ai-platform-save-*` temporary file remains in the moved parent or under the root.

This test must exercise relocation, not merely replacement with a symlink or a missing initial target.

### Test expectations

The tests should prove:

- the save does not report success;
- the target is not replaced in either location;
- the new root/decoy is not modified;
- no temporary file is left behind;
- the stable error is `project_root_changed` for root replacement and `file_identity_changed` for nested relocation.

If desired, an additional nested case can recreate a different real directory at the original nested path to exercise identity mismatch after a successful open, rather than the missing-path branch. It is useful but not required to reproduce the audit case.

After implementation, rerun:

```sh
python3 -m unittest tests.test_editor tests.test_paths -v
python -m unittest discover -s tests -v
```

## Residual Same-User Race

This fix closes the audit cases and narrows the stale-descriptor window by validating the complete ancestry immediately before replacement and using the newly validated parent fd. It does not provide complete protection against a hostile same-user process.

A same-user process can still rename the root or a containing directory after the final revalidation and before/during `os.replace()`, or modify the target after the content recheck. The new fd can then refer to the moved directory. Portable POSIX APIs used by this project do not provide an atomic path-ancestry compare-and-swap or atomic content compare-and-swap. The save docstring and Stage 2 documentation must continue to state this limitation honestly. The fix must not claim perfect exclusion of concurrent same-user filesystem changes.

## Out of Scope

- No changes to public file APIs or HTTP endpoints.
- No changes to M1 list/read/stat semantics.
- No new dependencies or platform-specific `openat2`/mount guarantees.
- No change to the documented post-replacement no-rollback policy.
- The separate audit `ISSUE-1` exception-mapping work is not included in this blocker fix unless needed to keep the new revalidation from producing a generic error.
