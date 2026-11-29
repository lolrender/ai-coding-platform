# M2A ISSUE-1 Fix Report

Date: 2026-10-31

## Status

Implemented and verified.

All 25 ISSUE-1 `fstat`/`close`/temporary-cleanup failure cases are handled in
`ai_platform/files.py`, with deterministic coverage in `tests/test_editor.py`.
No commit was created.

## Scope

Current-session implementation changes are limited to:

- `ai_platform/files.py`
- `tests/test_editor.py`
- `M2A-ISSUE1-FIX-REPORT.md`

The working tree also contains unrelated pre-existing changes from earlier work,
including `ai_platform/config.py`, `ai_platform/http_server.py`,
`ai_platform/security.py`, and planning/test artifacts. Those were not modified
for this fix.

No dependencies, routes, configuration, or unrelated features were changed.

## Implementation

`ai_platform/files.py`:

- Added `_close_quietly()` for one-attempt, non-masking cleanup closes.
- `_metadata_from_fd()` maps all metadata `fstat()` failures through
  `map_os_error()` (Cases 1-3).
- `stat_text_file()` uses quiet cleanup closes for target and parent (Cases 4-5).
- `_open_dir_tracked()`:
  - quiet cleanup for root, nested, and outer traversal closes;
  - predecessor close failure maps to `400 file_operation_failed`;
  - predecessor is never retried and the current fd gets exactly one cleanup
    close attempt (Cases 6-12, especially Case 10).
- `_inspect_save_target()` maps target `fstat()` failures to
  `409 file_identity_changed` (Cases 13-14).
- `_create_temp()` still attempts unlink after cleanup close failure; a combined
  close-and-unlink failure preserves `500 file_write_failed` (Case 15).
- `_apply_temp_metadata()` maps temp `fstat()` failures to
  `500 file_write_failed` (Cases 16-17).
- `save_text_file()` maps temp-identity `fstat()` failure to
  `500 file_write_failed` (Case 18) and relinquishes temp ownership before the
  required close, reporting failure without retry (Case 19).
- `_recheck_target()` maps recheck `fstat()` failures to
  `409 file_identity_changed` and uses a quiet cleanup close (Cases 20-22).
- `_verify_replacement()` maps verification `fstat()` failure to
  `500 file_write_failed` and uses a quiet cleanup close (Cases 23-24).
- Final save cleanup closes use `_close_quietly()`, preserving success or the
  earlier error (Case 25).
- The save docstring documents bounded revalidation, no rollback after
  replacement, and the remaining same-user race window.

Case 10 explicitly verifies the real predecessor and current fd numbers:
predecessor close attempted once, current cleanup close attempted once.

Case 15 explicitly verifies the combined failure: `fchmod()` fails, close is
attempted once and fails, unlink is attempted once and fails, the result is
`500 file_write_failed`, and the original target is unchanged. The temporary
name may remain; the test makes no cleanup-success claim and removes any
leftover during test cleanup.

## Tests

Added 14 test methods in `tests/test_editor.py`:

| Cases | Test |
|---|---|
| 1-3 | `test_stat_metadata_fstat_failures_are_mapped` |
| 4-5 | `test_stat_cleanup_close_failures_do_not_mask_result` |
| 6-9, 11-12 | `test_open_dir_cleanup_preserves_error` |
| 10 | `test_open_dir_previous_close_failure_is_operation_failure` |
| 13-14 | `test_save_inspect_fstat_failures_are_identity_changes` |
| 16-18 | `test_save_temp_fstat_failures_are_write_failed` |
| 15 close-only | `test_create_temp_cleanup_close_failure_still_unlinks` |
| 15 combined | `test_create_temp_cleanup_close_and_unlink_failure` |
| 19 | `test_temp_close_failure_is_write_failed_without_retry` |
| 20-21 | `test_save_recheck_fstat_failures_are_identity_changes` |
| 22 | `test_save_recheck_close_failure_preserves_outcome` |
| 23 | `test_save_verification_fstat_failure_reports_after_replacement` |
| 24 | `test_save_verification_close_failure_preserves_outcome` |
| 25 | `test_save_final_parent_close_failure_preserves_result` |

Both BLOCKER-1 regression tests remain unchanged and pass.

No route-level test was added because the current HTTP dispatch exposes no
`stat_text_file()` or `save_text_file()` route. Adding one would expand API scope.

## Verification

All commands completed successfully. Detailed logs are in `/tmp`.

| Command | Result | Log |
|---|---|---|
| Two BLOCKER-1 regression tests | 2 passed | `/tmp/m2a-issue1-blockers.log` |
| `python3 -m unittest tests.test_editor -v` | 51 passed | `/tmp/m2a-issue1-editor.log` |
| `python3 -m unittest tests.test_editor tests.test_paths -v` | 58 passed | `/tmp/m2a-issue1-focused.log` |
| `python3 -m unittest discover -s tests -v` | 100 passed | `/tmp/m2a-issue1-full.log` |
| `python -m compileall ai_platform tests` | passed | `/tmp/m2a-issue1-compileall.log` |
| `git diff --check` | passed | `/tmp/m2a-issue1-diff-check.log` |

Baseline was 86 full-suite tests; the 14 new tests raise the total to 100.

## Residual Behavior

- Failures before `os.replace()` leave the original target unchanged and clean up
  temporary files, except the deliberately tested Case 15 combined failure where
  the temp name may remain.
- Failures after `os.replace()` may report `500 file_write_failed` while the new
  bytes remain; no rollback is attempted.
- The documented same-user race between final revalidation and replacement or
  verification remains outside this fix's scope.
