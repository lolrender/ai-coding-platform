# M2A Blocker Fix Report

## Status

Complete. `BLOCKER-1` is fixed within the approved scope. The separate `ISSUE-1` exception-mapping work was not included.

## Changes

- Added internal directory snapshots (`_DirIdentity`, `_DirSnapshot`, `_directory_snapshot`) using device/inode identity.
- Added `_open_dir_tracked()`, which records the root and every traversed directory, and kept `_open_dir()` as a compatibility wrapper.
- Updated the save path to capture the target ancestry, then re-open and compare the full ancestry immediately before `os.replace()`.
- Revalidation now returns stable errors: root changes use `403 project_root_changed` (missing/inaccessible root retains its specific error), while nested ancestry changes use `409 file_identity_changed`.
- Replacement, directory fsync, and post-replacement verification now use the revalidated parent descriptor. The original parent descriptor remains responsible for temporary-file cleanup.
- Updated the save docstring to state the remaining same-user race honestly.
- Added deterministic regression tests for:
  - replacing the root with a different real directory at the same path;
  - moving a nested parent outside the root.
- Updated the existing descriptor test to verify the replace descriptor refers to the same directory identity as the temporary file's directory, without requiring the same descriptor number.

## Files Changed

- `ai_platform/files.py`
- `tests/test_editor.py`
- `M2A-BLOCKER-FIX-REPORT.md`

No protected planning/review/audit documents were modified. No commit, dependency installation, or formatter run was performed.

## Verification

| Command | Result |
| --- | --- |
| `python3 -m unittest tests.test_editor tests.test_paths -v` | PASS, 44 tests |
| `python -m unittest discover -s tests -v` | PASS, 86 tests |
| `python -m compileall -q ai_platform tests` | PASS |
| `git diff --check` | PASS |

## Residual Limitation

The final ancestry check is not an atomic compare-and-swap. A hostile same-user process can still relocate a validated directory after revalidation and before or during replacement, or modify the target after the content recheck. The fix closes the audited stale-descriptor cases and narrows the window but does not claim complete exclusion of concurrent same-user filesystem changes.
