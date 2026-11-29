# M2A BLOCKER-1 Re-Audit

Status: **PASS**

Audit date: 2026-10-26

Scope: Post-fix verification of `BLOCKER-1` from `M2A-STAGE2-SECURITY-AUDIT.md`, against `M2A-BLOCKER-FIX-PLAN.md`, `M2A-BLOCKER-FIX-REPORT.md`, the current `ai_platform/files.py`, and the relevant tests in `tests/test_editor.py`.

Constraints observed:

- No source or test files were edited.
- No dependencies were installed and no commit was made.
- The only workspace file created by this re-audit is this report.
- Additional probes used temporary directories under `/tmp`, which were removed afterward.

## Decision

**PASS for `BLOCKER-1`.** Both originally reproduced attacks are now rejected before replacement, with the intended stable errors, unchanged target bytes, and temporary-file cleanup.

Final decision: **PASS**.

This decision is limited to the path-ancestry blocker. The separate, pre-existing exception-mapping issue remains outside this fix's approved scope.

## Verification Commands

```sh
python3 -m unittest tests.test_editor.EditorTests.test_root_replacement_with_real_directory_is_rejected_before_replacement tests.test_editor.EditorTests.test_nested_parent_relocation_is_rejected_before_replacement -v
```

Result: 2 tests, 0 failures, 0 errors. Both regression tests passed.

```sh
python -m unittest discover -s tests -v
```

Result: 86 tests, 0 failures, 0 errors, 0 skipped, 9.588 s.

Additional read-only probes confirmed:

- Root replacement: `403 project_root_changed`; original root bytes unchanged; replacement root decoy unchanged; no temporary files; descriptor count unchanged.
- Nested relocation plus same-path replacement: `409 file_identity_changed`; moved target unchanged; decoy unchanged; no temporary files; descriptor count unchanged.
- Successful save: the descriptor passed to `os.replace()` was the descriptor returned by the final `_open_dir_tracked(..., expected=ancestry)` call.

## Attack 1: Root Replaced by a Different Real Directory

The initial save traversal records the root identity from `fstat()` of the opened root fd (`files.py:186-214`). The save retains that snapshot in `ancestry` (`files.py:660`).

Immediately before replacement, `_open_dir_tracked(parts[:-1], expected=ancestry)` re-opens the root path and compares the new snapshot, including device/inode and root-relative location, with the original root snapshot (`files.py:206-212`, `files.py:687-690`). A different real directory at the same path has a different device/inode, so revalidation closes the new fd and raises `403 project_root_changed`.

The temporary file was created in the original root. On revalidation failure, cleanup runs through the original parent fd (`files.py:735-745`), removing the temporary file from the moved original root rather than the replacement root.

Result: **CLOSED.** The regression test performs real renames/mkdir/write operations and asserts the stable error, unchanged original and decoy contents, and no temporary files in either directory (`tests/test_editor.py:622-646`).

## Attack 2: Nested Parent Moved Outside the Root

The initial traversal records every containing directory, not just the root (`files.py:214-242`). Revalidation traverses from the root again and compares each reached directory against the snapshot at the same root-relative position (`files.py:232-235`).

If the nested parent is missing, `os.stat()` fails and the nested-path mapping converts the failure to `409 file_identity_changed` (`files.py:243-247`). If a different real directory is created at the same path, its device/inode does not match the expected snapshot and the same `409 file_identity_changed` is raised. A symlink or non-directory at that position is also mapped to `409 file_identity_changed` during revalidation (`files.py:217-225`).

The temporary file is cleaned through the original parent fd, which still refers to the moved directory where the temporary file was created.

Result: **CLOSED.** The regression test performs a real nested-directory rename and asserts the stable error, unchanged moved target, absence of the original nested path, and no temporary files (`tests/test_editor.py:648-670`).

## Checklist Findings

- **Root and every parent compared by device/inode:** PASS. `_DirIdentity` stores only `st_dev` and `st_ino`; `_DirSnapshot` also stores the root-relative location (`files.py:50-67`). Root and each traversed parent are compared during revalidation (`files.py:206-235`).
- **Root-specific and nested errors distinguished:** PASS. Missing root is `404 project_root_not_found`; inaccessible root is `403 project_root_denied`; canonical/root-identity changes are `403 project_root_changed`; nested missing, replaced, symlinked, non-directory, or identity-changed paths are `409 file_identity_changed` (`files.py:137-142`, `files.py:167-177`, `files.py:217-247`).
- **Replacement uses the revalidated fd:** PASS. `os.replace()`, directory fsync, and post-replacement verification all use `revalidated_parent_fd` (`files.py:687-709`). Source inspection and the successful-save probe both confirmed this.
- **Regression tests use real filesystem operations:** PASS. Both tests call the real writer first, then perform real renames, directory creation, and writes; they assert unchanged contents and cleanup rather than mocked replacement outcomes (`tests/test_editor.py:622-670`).
- **No new descriptor leaks:** PASS for the audited paths. The tracked traversal closes superseded and failed fds (`files.py:199-250`), the save closes the revalidated fd in `finally` (`files.py:730-734`), and temporary cleanup retains the original parent fd until cleanup completes (`files.py:735-745`). The descriptor-count probes for both attacks showed no increase.
- **No cleanup regression:** PASS for the audited paths. Temporary files are still removed through the original parent fd, including after root replacement or nested relocation (`files.py:735-745`). Existing failure-path cleanup tests continue to pass.
- **No unintended M1 behavior change:** PASS in normal semantics. `_open_dir()` remains a wrapper returning only the fd (`files.py:182-184`), and list/read/stat callers are unchanged. The full suite, including `tests.test_paths`, passes.

## Findings

### BLOCKER

None. Both reproduced attacks are closed.

### ISSUE

None newly introduced by this fix within the `BLOCKER-1` scope.

### NOTES

- **NOTE-1: Residual same-user race.** Revalidation is not an atomic path-ancestry compare-and-swap. A hostile same-user process can still rename the root or a containing directory after revalidation and before or during `os.replace()`, or modify the target after the content recheck. The save docstring states this limitation honestly (`files.py:628-635`). This matches the approved plan and is not a regression.
- **NOTE-2: Pre-existing `ISSUE-1` remains out of scope.** Raw `fstat()`/`close()` failure mapping in some save/stat paths was reported in the original audit and was explicitly excluded from this blocker fix. It does not affect the two path-ancestry attacks. This re-audit does not clear that separate issue.
- **NOTE-3: M1 paths now perform additional `fstat()` calls.** `_open_dir()` now uses the tracked traversal, which snapshots each opened directory. Successful behavior is unchanged and all M1 tests pass, but M1 operations now perform additional descriptor metadata reads. No functional regression was found.
- **NOTE-4: Descriptor-provenance test is identity-based.** The existing descriptor test checks that replacement uses the same directory identity as the temporary file's directory, not the exact fd number (`tests/test_editor.py:378-466`). This is appropriate for the public behavior under test; direct code inspection and the successful-save probe confirmed that the exact fd returned by final revalidation is used.
- **NOTE-5: Original coverage issues remain outside scope.** The original audit's broader coverage gaps for unrelated failure branches are not addressed by this blocker fix and do not affect the two required regression cases.
