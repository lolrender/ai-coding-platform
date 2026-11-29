# M2A Hardlink Verification Fix Report

Date: 2026-10-31

## Status

Implemented and verified. No commit was created.

## Scope

This fix addresses ISSUE-A from `M2A-FINAL-SECURITY-AUDIT.md`: `_verify_replacement()` did not independently enforce a single hard link on the replacement.

Source and test changes are limited to:

- `ai_platform/files.py`
- `tests/test_editor.py`

The new report file is `M2A-HARDLINK-FIX-REPORT.md`. No planning, audit, or existing report documents were modified.

## Implementation

`ProjectFiles._verify_replacement()` now checks the replacement target's link count immediately after `fstat()` and before the identity/size/hash checks:

```python
if info.st_nlink != 1:
    raise _write_failed()
```

This raises the existing `500 file_write_failed` error when the replacement has multiple hard links. The check is independent of the captured temporary identity, so it still fails when a hardlink was added before the temporary identity was captured and that identity recorded `links=2`.

The save path still performs no rollback after `os.replace()`. If the condition is detected after replacement, the target remains replaced and any attacker-created link remains; the caller receives `500 file_write_failed`.

## Regression Test

Added `test_save_rejects_hardlink_added_to_temp_before_verification` in `tests/test_editor.py:466`.

The test deterministically:

1. Wraps `_create_temp()` to record the temporary name.
2. Wraps `_apply_temp_metadata()` so it applies the real metadata and then creates a hardlink to the temporary file before the temporary identity is captured.
3. Runs the real save path.
4. Asserts `500 file_write_failed`.
5. Asserts the target and attacker link contain the replacement bytes, share the same inode, and both have `nlink=2`.
6. Asserts no `.ai-platform-save-` temporary file remains.

Before this fix, the same sequence completed successfully because verification trusted the captured temporary identity with `links=2`.

## Verification

Detailed output is saved in `/tmp`.

| Command | Result | Log |
|---|---|---|
| Four focused hardlink/verification tests | 4 passed, 0 failures, 0 errors, 0.009 s | `/tmp/m2a-hardlink-focused.log` |
| Two BLOCKER-1 regression tests | 2 passed, 0 failures, 0 errors, 0.006 s | `/tmp/m2a-hardlink-blockers.log` |
| `python3 -m unittest tests.test_editor -v` | 52 passed, 0 failures, 0 errors, 0.116 s | `/tmp/m2a-hardlink-editor.log` |
| `python3 -m unittest discover -s tests -v` | 101 passed, 0 failures, 0 errors, 9.467 s | `/tmp/m2a-hardlink-full.log` |
| `python -m compileall ai_platform tests` | passed; only directory-listing output | `/tmp/m2a-hardlink-compileall.log` |
| `git diff --check` | passed; empty output | `/tmp/m2a-hardlink-diff-check.log` |

The full suite increased from 100 to 101 tests. Existing save behavior, BLOCKER-1, and ISSUE-1 regression tests all pass.

## Files Changed

- `ai_platform/files.py`: added the independent `st_nlink == 1` check in `_verify_replacement()`.
- `tests/test_editor.py`: added the deterministic hardlink regression test.
- `M2A-HARDLINK-FIX-REPORT.md`: this report.

The working tree still contains unrelated pre-existing modified files (`ai_platform/config.py`, `ai_platform/http_server.py`, `ai_platform/security.py`) and pre-existing untracked planning/audit/test files. They were not modified by this fix.

## Limitations

- The fix detects the hardlink condition; it does not prevent a same-user process from creating a hardlink to the temporary inode.
- Detection after replacement cannot roll back the replacement. The target and attacker link remain, both containing the replacement bytes, while the caller receives `500 file_write_failed`.
- The same-user hardlink race remains outside any privilege boundary because that user can already modify the target directly.
- The current HTTP dispatch still exposes no stat/save route, so route-level save behavior remains out of scope until Stage 3+.
- Pre-existing M1 error-mapping and broader ISSUE-2 coverage gaps are unchanged.
