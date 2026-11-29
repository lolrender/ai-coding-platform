# M2A ISSUE-1 Fix Plan

Status: planning only; no source or test changes applied.

Sources of truth:

- `M2A-ISSUE1-INVESTIGATION.md`: 25 distinct cases and their required outcomes.
- `M2A-STAGE2-SECURITY-AUDIT.md`: original `ISSUE-1` finding and stable error requirements.
- `M2A-IMPLEMENTATION-PLAN.md` sections 4.4 and 4.8: save/verification semantics and stable error codes.
- Current `ai_platform/files.py` and `tests/test_editor.py`.

## Objective

Resolve `ISSUE-1` without changing the API contract, configuration, dependencies, database, M1 security behavior, or replacement semantics.

The implementation must:

- Map every listed `fstat()` failure according to its context.
- Prevent cleanup `close()` failures from masking an established `AppError` or turning a completed, verified save into a false failure.
- Report the required temporary-file `close()` failure before replacement as `500 file_write_failed`.
- Ensure `_create_temp()` always attempts to unlink the temporary name, even if closing its descriptor fails.
- Never retry a failed `close()` on a descriptor whose ownership is uncertain.
- Never roll back after `os.replace()`.

## Baseline and Contract

Current relevant baseline:

- 86 tests pass under full discovery.
- The focused editor/path suite currently has 44 tests.
- The two blocker regression tests must remain unchanged and passing:
  - `test_root_replacement_with_real_directory_is_rejected_before_replacement`
  - `test_nested_parent_relocation_is_rejected_before_replacement`
- All 25 `ISSUE-1` cases are in `ai_platform/files.py`.
- Raw `OSError` escapes the HTTP generic handler at `ai_platform/http_server.py:136-141` as `500 internal_error`.

Existing stable outcomes used by this plan:

| Outcome | Status | Use |
| --- | --- | --- |
| `file_operation_failed` | 400 | Metadata/read-side filesystem operation failed. |
| `file_identity_changed` | 409 | Save target identity, kind, metadata, or ancestry changed, or could not be established safely. |
| `file_write_failed` | 500 | Temporary write/metadata/close, replacement, directory sync, or post-replacement verification failed. |
| `project_root_changed` | 403 | Revalidated registered root no longer matches. |
| `project_root_not_found` | 404 | Revalidated root disappeared. |
| `project_root_denied` | 403 | Revalidated root is inaccessible. |
| `symlink_rejected` | 403 | Path component is a symlink in initial traversal. |
| `invalid_path` | 400 | Path component is not a directory. |

No new error code or status is introduced.

## Design Decisions

### D1: One best-effort close helper for established outcomes

Add a module-level helper near the other filesystem helpers:

```python
def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass
```

Use it only when the operation result or active exception is already established:

- Successful metadata extraction.
- A mapped root/path/target error already propagating.
- A successful target recheck.
- A successful or failed replacement verification.
- Save cleanup after replacement or after another error.
- `_create_temp()` cleanup after another error.

Do not use it for the required main temporary-file close before replacement.

`_close_quietly()` attempts exactly one close. It never retries.

### D2: Context-specific `fstat()` mapping

Do not add one generic `fstat()` wrapper. The correct mapping depends on context:

- Stat/read metadata: `map_os_error(exc)`.
- Save target identity or recheck: `_identity_changed()`.
- Temporary file or post-replacement verification: `_write_failed()`.

Wrap each direct call locally so the error mapping remains obvious and no higher-level `except` can reinterpret it.

### D3: No retries after failed closes

A failed `close()` does not reliably tell the caller whether the descriptor was released. Retrying can close a reused descriptor. Therefore:

- Every close target is attempted at most once.
- For the main temporary fd, ownership is relinquished before the close attempt so the save `finally` cannot retry it.
- A failed predecessor-directory close is not retried.
- A failed `_create_temp()` cleanup close is not retried.
- Best-effort cleanup may leave a descriptor open. Tests must assert attempt count, not assume the descriptor was released.

### D4: Replacement-state rule

- Cases 1-22 occur before `os.replace()` and leave the original target unchanged, except Case 22's successful recheck continues toward replacement.
- Cases 23-25 occur after `os.replace()` when the save otherwise completed. The new bytes remain. No rollback is attempted.
- Case 25 can also occur before replacement when an earlier error is already propagating; in that case it preserves that earlier error.
- A post-replacement verification failure is `500 file_write_failed` and means the replacement happened but is unverified. It must never imply the original file is still present.

### D5: Temporary close is required, not best-effort

The main temporary-fd close before recheck/replacement is a required step. If it fails:

- Report `500 file_write_failed`.
- Do not continue with replacement.
- Do not retry the close.
- Still attempt to unlink the temporary name in the outer cleanup.

### D6: Predecessor-close mapping

Case 10 is a close of a superseded directory fd, not a target identity check. Its failure maps through `map_os_error()`, normally `400 file_operation_failed`, for both stat and save traversal. It must not be reported as `file_identity_changed`.

### D7: Recheck cleanup success policy

For Case 22, if the target recheck already succeeded and only its cleanup close fails, preserve the successful recheck and continue. If the recheck itself failed, preserve that `AppError`. This avoids a false failure caused solely by cleanup.

## Case Assignment Matrix

Every case is assigned to exactly one fix group.

| Case | Context | Group | Planned stable outcome |
| --- | --- | --- | --- |
| 1 | `_metadata_from_fd()` initial `fstat()` | G1 | `map_os_error()`; normally `400 file_operation_failed` |
| 2 | `_metadata_from_fd()` oversized pre-read `fstat()` | G1 | `map_os_error()`; normally `400 file_operation_failed` |
| 3 | `_metadata_from_fd()` post-read `fstat()` | G1 | `map_os_error()`; normally `400 file_operation_failed` |
| 4 | `stat_text_file()` target cleanup `close()` | G2 | Preserve metadata success or pending `AppError` |
| 5 | `stat_text_file()` parent cleanup `close()` | G2 | Preserve metadata success or pending `AppError` |
| 6 | Root fd close after root snapshot `fstat()` failure | G3 | Preserve original root mapping |
| 7 | Root fd close after root identity mismatch | G3 | `403 project_root_changed` |
| 8 | Nested fd close after nested snapshot `fstat()` failure | G3 | Preserve nested `409 file_identity_changed` or original mapped stat error |
| 9 | Nested fd close after nested identity mismatch | G3 | Preserve `409 file_identity_changed` or original mapped stat error |
| 10 | Previous directory fd close on successful advance | G4 | `map_os_error()`; normally `400 file_operation_failed` |
| 11 | Outer fd close while handling `OSError` | G3 | Preserve original mapped error |
| 12 | Outer fd close while handling `AppError` | G3 | Preserve original `AppError` |
| 13 | `_inspect_save_target()` initial `fstat()` | G5 | `409 file_identity_changed` |
| 14 | `_inspect_save_target()` post-read `fstat()` | G5 | `409 file_identity_changed` |
| 15 | `_create_temp()` cleanup close after `fchmod()` failure | G8 | `500 file_write_failed`; always attempt unlink |
| 16 | `_apply_temp_metadata()` initial `fstat()` | G6 | `500 file_write_failed` |
| 17 | `_apply_temp_metadata()` final `fstat()` | G6 | `500 file_write_failed` |
| 18 | Temporary identity `fstat()` before replacement | G6 | `500 file_write_failed` |
| 19 | Main temporary-file `close()` before replacement | G9 | `500 file_write_failed`; no retry |
| 20 | `_recheck_target()` initial `fstat()` | G5 | `409 file_identity_changed` |
| 21 | `_recheck_target()` post-read `fstat()` | G5 | `409 file_identity_changed` |
| 22 | `_recheck_target()` target cleanup `close()` | G10 | Preserve successful recheck or pending recheck `AppError` |
| 23 | `_verify_replacement()` `fstat()` | G7 | `500 file_write_failed`; replacement already occurred |
| 24 | `_verify_replacement()` target cleanup `close()` | G11 | Preserve verification success or `500 file_write_failed`; replacement already occurred |
| 25 | `save_text_file()` final parent cleanup `close()` | G12 | Preserve save success or pending `AppError` |

## Grouped Implementation

### G1: Stat/read metadata `fstat()` mapping

**Cases:** 1, 2, 3.

**Location:** `_metadata_from_fd()`, `ai_platform/files.py:359,364,376`.

Wrap each `os.fstat(fd)` call separately:

```python
try:
    info = os.fstat(fd)
except OSError as exc:
    raise map_os_error(exc) from exc
```

Apply this to:

- Initial metadata `fstat()`.
- Oversized pre-read `fstat()`.
- Post-read stability `fstat()`.

**Result:** no raw `OSError`; ordinary I/O failure becomes `400 file_operation_failed`. No write path is involved.

**Note for tests:** for a non-oversized file, `_metadata_from_fd()` makes only two `fstat()` calls; Case 3 is the second, post-read call. There is no third metadata call for a normal file.

### G2: Stat cleanup closes

**Cases:** 4, 5.

**Locations:** `stat_text_file()`, `ai_platform/files.py:413,420`.

Replace both cleanup closes with `_close_quietly()`:

- Target `fd` in the inner `finally`.
- `parent_fd` in the outer `finally`.

This preserves:

- A successful metadata response.
- Any active `AppError` from `_open_target()` or `_metadata_from_fd()`.

Do not retry either close. A genuine failure may leak a descriptor; that limitation is accepted rather than converting it into a false failure.

### G3: Directory traversal cleanup that must preserve the primary error

**Cases:** 6, 7, 8, 9, 11, 12.

**Location:** `_open_dir_tracked()`, `ai_platform/files.py:200-250`.

Changes:

| Current line | Change |
| --- | --- |
| `202` | `_close_quietly(fd)` before raising the mapped root error. |
| `207` | `_close_quietly(fd)` before raising `project_root_changed`. |
| `230` | `_close_quietly(next_fd)` in `except BaseException`, then bare `raise` the original error. |
| `234` | `_close_quietly(next_fd)` before raising `_identity_changed()`. |
| `244` | `_close_quietly(fd)` in `except OSError`, then re-raise the mapped original error. |
| `249` | `_close_quietly(fd)` in `except AppError`, then bare `raise`. |

Exception precedence:

- The inner `except BaseException` must preserve the original exception with bare `raise`.
- The outer `except OSError` maps the original traversal error.
- The outer `except AppError` re-raises the original stable error unchanged.
- Cleanup failures are never allowed to replace those outcomes.

No mapping decision moves into `_directory_snapshot()`; its callers remain responsible for context-specific mapping.

### G4: Previous-directory close on traversal advance

**Case:** 10.

**Location:** `_open_dir_tracked()`, `ai_platform/files.py:236-239`.

After `fd = next_fd`, wrap the predecessor close:

```python
try:
    os.close(previous_fd)
except OSError as exc:
    raise map_os_error(exc) from exc
```

Do not close `next_fd` in this handler. The resulting `AppError` reaches the outer `except AppError`, which best-effort closes the current `fd` (`next_fd`) once and re-raises the `400 file_operation_failed` error.

This avoids:

- Reclassifying a close failure as target identity change.
- Double-closing the current descriptor.
- Retrying the failed predecessor close.

The Case 10 test must record the actual real predecessor fd and the actual real current `next_fd` returned by `os.open`. It must assert exact close-attempt counts against those recorded descriptor numbers:

- Predecessor fd: exactly one close attempt, with no retry.
- Current fd: exactly one cleanup-close attempt, with no double close.
- The failed predecessor close may leave that descriptor open; that is the accepted consequence of not retrying.

### G5: Save target identity/recheck `fstat()` mapping

**Cases:** 13, 14, 20, 21.

**Locations:**

- `_inspect_save_target()`: `ai_platform/files.py:430,455`.
- `_recheck_target()`: `ai_platform/files.py:539,556`.

Wrap each affected `fstat()`:

```python
try:
    info = os.fstat(fd)
except OSError as exc:
    raise _identity_changed() from exc
```

**Result:** `409 file_identity_changed` before replacement. Original file unchanged; no temporary file remains for save cases.

### G6: Temporary-file `fstat()` mapping

**Cases:** 16, 17, 18.

**Locations:**

- `_apply_temp_metadata()`: `ai_platform/files.py:506,522`.
- `save_text_file()` temporary identity capture: `ai_platform/files.py:679`.

Wrap each affected `fstat()`:

```python
try:
    info = os.fstat(fd)
except OSError as exc:
    raise _write_failed() from exc
```

**Result:** `500 file_write_failed` before replacement. Original file unchanged. The save `finally` closes the temp fd best-effort and unlinks the temporary name.

### G7: Post-replacement verification `fstat()`

**Case:** 23.

**Location:** `_verify_replacement()`, `ai_platform/files.py:602`.

Wrap:

```python
try:
    info = os.fstat(fd)
except OSError as exc:
    raise _write_failed() from exc
```

**Result:** `500 file_write_failed` after replacement. The new bytes remain. No rollback is attempted.

### G8: `_create_temp()` cleanup close and unlink

**Case:** 15.

**Location:** `_create_temp()`, `ai_platform/files.py:493-501`.

Required behavior:

1. `fchmod()` failure remains the primary `file_write_failed` error.
2. Attempt the temporary close best-effort with `_close_quietly(fd)`.
3. Attempt `os.unlink(name, dir_fd=parent_fd)` even if the close failed.
4. Suppress only unlink failure when the primary `fchmod()` error is preserved.
5. If the close and unlink both fail, still return `500 file_write_failed`; do not claim cleanup succeeded, and explicitly acknowledge that the temporary filename may remain.

Implementation shape:

```python
except OSError as exc:
    _close_quietly(fd)
    try:
        os.unlink(name, dir_fd=parent_fd)
    except OSError:
        pass
    raise _write_failed() from exc
```

Do not retry the close. When unlink succeeds, no stray temp name remains. When unlink itself fails, the temporary filename may remain; the result is still the primary `500 file_write_failed`, and the plan must not claim that cleanup succeeded. The original target remains unchanged in both scenarios.

### G9: Required main temporary close before replacement

**Case:** 19.

**Location:** `save_text_file()`, `ai_platform/files.py:679-681`.

Current sequence captures temp identity, closes `temp_fd`, then sets `temp_fd = None`. Change it so ownership is relinquished before the close attempt:

```python
temp_identity = _identity(os.fstat(temp_fd))
closing_fd = temp_fd
temp_fd = None
try:
    os.close(closing_fd)
except OSError as exc:
    raise _write_failed() from exc
```

**Result:**

- Close failure is `500 file_write_failed`.
- The `finally` block cannot retry the close.
- `temp_name` remains set, so the `finally` still unlinks the temporary name.
- Replacement is not attempted.
- Original target bytes remain unchanged.

### G10: `_recheck_target()` cleanup close

**Case:** 22.

**Location:** `_recheck_target()`, `ai_platform/files.py:578-579`.

Replace the close in `finally` with `_close_quietly(fd)`.

Behavior:

- Successful recheck: return the snapshot and continue, even if cleanup close fails.
- Recheck `AppError` (`file_identity_changed`, `file_conflict`, `file_too_large`, `binary_file`): preserve it unchanged.
- No retry; a failed close may leak a descriptor.

### G11: `_verify_replacement()` cleanup close

**Case:** 24.

**Location:** `_verify_replacement()`, `ai_platform/files.py:618-619`.

Replace the close in `finally` with `_close_quietly(fd)`.

Behavior:

- Successful verification: return `mtime_ns` and report save success even if cleanup close fails.
- Verification `AppError`: preserve `500 file_write_failed`.
- Replacement already occurred; no rollback and no claim that the original file remains.

### G12: Save final cleanup and parent close

**Case:** 25.

**Location:** `save_text_file()`, `ai_platform/files.py:719-745`.

Changes:

- Replace the existing manual try/except closes for `temp_fd`, `target_fd`, and `revalidated_parent_fd` with `_close_quietly()` for consistency.
- Replace `os.close(parent_fd)` in the last `finally` with `_close_quietly(parent_fd)`.
- Preserve the unlink-error logic:
  - If another error is active, a temp unlink failure does not replace it.
  - If no other error is active and unlink fails, raise `_write_failed()`.
- The parent close happens after the unlink attempt and must not override either success or a pending error.
- Do not retry any close.

Behavior:

- Successful replacement and verification: return success even if the final parent close fails.
- Earlier `AppError`: preserve it.
- Earlier cleanup `file_write_failed`: preserve it.
- A genuine parent-close failure may leak a descriptor; that is documented rather than converted into `internal_error`.

### Documentation adjustment

Extend the `save_text_file()` docstring with a concise statement that:

- Failures before `os.replace()` leave the target unreplaced.
- Failures after `os.replace()` report `file_write_failed` or preserve verified success, and never imply rollback.

Do not change the API contract or response shape.

## Descriptor Ownership and No-Retry Rules

| Descriptor | Owner | Close policy |
| --- | --- | --- |
| `parent_fd` in `stat_text_file()` | Stat operation | One best-effort close in outer `finally`. |
| `fd` in `_open_dir_tracked()` | Traversal helper | One close of each fd; outer current fd is closed by the outer handlers; predecessor is closed once on advance. |
| `next_fd` in `_open_dir_tracked()` | Traversal helper | Closed once on snapshot/mismatch failure; transferred on success. |
| `target_fd` in save | Save operation | One best-effort close in save `finally`. |
| `temp_fd` in save before line 680 | Save operation | Relinquished before the required close; one attempted close, never retried. |
| temp fd in `_create_temp()` | `_create_temp()` | One best-effort close on fchmod failure; no retry. |
| `fd` in `_recheck_target()` | Recheck helper | One best-effort close in `finally`. |
| `fd` in `_verify_replacement()` | Verification helper | One best-effort close in `finally`. |
| `revalidated_parent_fd` in save | Save operation | One best-effort close in save `finally`. |
| `parent_fd` in save | Save operation | One best-effort close after temp unlink. |

Required invariants:

- No descriptor is closed twice.
- No failed close is retried.
- A best-effort close happens after the result/error is established.
- The one required temp close happens before replacement and fails closed.
- The save `finally` cannot close a temp fd whose close was already attempted.

## Exception-Precedence Rules

- `_open_dir_tracked()` inner `except BaseException` re-raises the original exception unchanged.
- Outer `except OSError` maps the original traversal error, not the cleanup close failure.
- Outer `except AppError` re-raises unchanged.
- `_create_temp()` preserves the original `fchmod()` failure.
- `_recheck_target()` and `_verify_replacement()` preserve their computed result or `AppError`.
- Save `finally` unlink failure may raise `_write_failed()` only when no earlier error exists.
- Cleanup close failures never raise from `finally`.
- Post-replacement failures do not attempt rollback.

## Pre-Replacement and Post-Replacement Behavior

| Cases | Replacement state | Required data outcome |
| --- | --- | --- |
| 1-3 | Before any write | Original unchanged. |
| 4-5 | Stat only | Original unchanged. |
| 6-12 | Before replacement | Original unchanged. |
| 13-14 | Before replacement | Original unchanged; no temp. |
| 15 | Before replacement | Original unchanged; temp unlink attempted. The temp name may remain if unlink itself fails; this is reported as `file_write_failed`, not cleanup success. |
| 16-19 | Before replacement | Original unchanged; temp cleaned. |
| 20-22 | Before replacement | Original unchanged; temp cleaned. Case 22 success may continue. |
| 23 | After replacement | New bytes remain; verification failed/unavailable. |
| 24 | After replacement | New bytes remain; success preserved or verification failure preserved. |
| 25 | Normally after replacement; may be pre-replacement on an earlier error | Preserve success with new bytes, or preserve the earlier error/state. |

## Test Plan

All new tests belong in `tests/test_editor.py`. No new test file is needed.

### Test helpers

Add focused helpers to `EditorTests`, using `unittest.mock` already imported:

- `_fail_fstat_once(predicate, errno=errno.EIO)`:
  - Wraps `ai_platform.files.os.fstat`.
  - Passes through to the real `os.fstat` except for the selected call/fd.
  - Returns the recorded call count.
- `_fail_close_once(fd)`:
  - Wraps `ai_platform.files.os.close`.
  - Fails only the first matching fd.
  - Passes through all other closes.
  - Records attempts per fd so tests can prove no retry/double close.
- `_fail_unlink_once(predicate)`:
  - Wraps `ai_platform.files.os.unlink`.
  - Fails only the selected temporary name and records the unlink attempt.
  - Passes through all other unlinks.
  - Used only for the Case 15 combined cleanup failure.
- `_record_open_target()`:
  - Wraps `ProjectFiles._open_target`.
  - Records returned target fds and calls the real method.
- `_record_temp_fd()`:
  - Wraps `ProjectFiles._create_temp` or `os.open` for `_TEMP_PREFIX`.
  - Records the real temp fd/name while still executing the real open.
- `_record_first_parent_fd()`:
  - Wraps `ProjectFiles._open_dir_tracked`.
  - Records the first returned directory fd for the save parent.

All wrappers must execute the real operation for non-injected calls. Do not mock successful filesystem results or use fake descriptors where a real fd is needed.

Do not assert zero descriptor leakage after a deliberately failed close. Assert exactly one close attempt instead.

### Case-to-test matrix

| Cases | Planned test | Failure injection | Required assertions |
| --- | --- | --- | --- |
| 1 | `test_stat_metadata_fstat_failures_are_mapped` / initial | Fail first metadata `fstat()` | `400 file_operation_failed`; bytes unchanged. |
| 2 | Same test / oversized-second | Fail the second `fstat()` on `large.txt` | `400 file_operation_failed`; bytes unchanged. |
| 3 | Same test / post-read | Fail the post-read (second) `fstat()` on `text.txt` | `400 file_operation_failed`; bytes unchanged. |
| 4 | `test_stat_cleanup_close_failures_do_not_mask_result` / target-success and target-error | Close target fd fails | Success returns metadata, or original metadata `AppError` survives. |
| 5 | Same test / parent-success and parent-error | Close parent fd fails | Success returns metadata, or original `_open_target`/metadata `AppError` survives. |
| 6 | `test_open_dir_cleanup_preserves_error` / root-fstat | Root snapshot `fstat()` fails; root close fails | Initial traversal preserves `map_os_error`; expected traversal preserves root revalidation code. |
| 7 | Same test / root-mismatch | Wrong expected root snapshot; root close fails | `403 project_root_changed`. |
| 8 | Same test / nested-fstat | Nested snapshot `fstat()` fails; nested close fails | Initial traversal preserves mapped stat error; revalidation preserves `409 file_identity_changed`. |
| 9 | Same test / nested-mismatch | Wrong expected nested snapshot; nested close fails | `409 file_identity_changed`; original mapped stat error survives for stat context. |
| 10 | `test_open_dir_previous_close_failure_is_operation_failure` | Predecessor directory close fails | `400 file_operation_failed`; record both real fd numbers; predecessor attempted exactly once; current fd cleanup-closed exactly once; no retry or double close. |
| 11 | `test_open_dir_cleanup_preserves_error` / oserror | Nested `os.stat()` raises; cleanup close fails | Original mapped error survives, not `internal_error`. |
| 12 | Same test / apperror | Symlink path component raises; cleanup close fails | Original `403 symlink_rejected` survives. |
| 13 | `test_save_inspect_fstat_failures_are_identity_changes` / initial | Fail first target `fstat()` | `409 file_identity_changed`; original bytes; no temp. |
| 14 | Same test / post-read | Fail post-read target `fstat()` | `409 file_identity_changed`; original bytes; no temp. |
| 15 | `test_create_temp_cleanup_close_failure_still_unlinks` and `test_create_temp_cleanup_close_and_unlink_failure` | Fail temp `fchmod(0o600)`; fail temp close; in the combined test also fail temp unlink | Close-only: `500 file_write_failed`; unlink succeeds; original bytes; no temp; one close attempt. Combined: `500 file_write_failed`; unlink attempted once but fails; original bytes; temp name may remain; no cleanup-success claim. |
| 16 | `test_save_temp_fstat_failures_are_write_failed` / metadata-first | Fail first temp-fd `fstat()` | `500 file_write_failed`; original bytes; no temp. |
| 17 | Same test / metadata-final | Fail second temp-fd `fstat()` | `500 file_write_failed`; original bytes; no temp. |
| 18 | Same test / temp-identity | Fail third temp-fd `fstat()` | `500 file_write_failed`; original bytes; no temp. |
| 19 | `test_temp_close_failure_is_write_failed_without_retry` | Fail required temp close | `500 file_write_failed`; original bytes; no temp; exactly one close attempt; `os.replace` not called. |
| 20 | `test_save_recheck_fstat_failures_are_identity_changes` / initial | Fail first recheck-fd `fstat()` | `409 file_identity_changed`; original bytes; no temp. |
| 21 | Same test / post-read | Fail second recheck-fd `fstat()` | `409 file_identity_changed`; original bytes; no temp. |
| 22 | `test_save_recheck_close_failure_preserves_outcome` / success and error | Recheck close fails | Success case saves new bytes; combined recheck error preserves its code; one close attempt. |
| 23 | `test_save_verification_fstat_failure_reports_after_replacement` | Fail verification-fd `fstat()` | `500 file_write_failed`; new bytes remain; no temp; no original bytes. |
| 24 | `test_save_verification_close_failure_preserves_outcome` / success and failure | Verification close fails | Success case saves new bytes; failure case preserves `500 file_write_failed`; new bytes remain; one close attempt. |
| 25 | `test_save_final_parent_close_failure_preserves_result` / success and error | Final parent close fails | Success case returns success with new bytes; error case preserves earlier code and original bytes; one close attempt. |

### Additional coverage

- Keep `test_descriptors_are_cleaned_up` unchanged for normal successful/failed paths where close is not deliberately failed.
- Combine at least one primary `AppError` with a cleanup close failure for Cases 4, 5, 6, 8, 9, 11, 12, 22, 24, and 25.
- For every pre-replacement save failure, assert:
  - Original target bytes are unchanged.
  - `_assert_no_temp()` passes, except for the deliberate Case 15 combined close-and-unlink failure where the temp name may remain.
  - The expected `AppError` status/code is returned.
- For every post-replacement failure, assert:
  - New bytes are present.
  - No temporary file remains.
  - The result is `file_write_failed`, never `internal_error`.
  - No rollback occurred.
- For Case 15 close-only failure, assert unlink was attempted and succeeded even though close failed, and `_assert_no_temp()` passes.
- For Case 15 combined failure, assert `fchmod()` failed, close was attempted once and failed, unlink was attempted once and failed, the result is `500 file_write_failed`, and the original target bytes are unchanged. Assert that the temporary name may remain; do not assert cleanup success or `_assert_no_temp()`. Remove any leftover temp during test cleanup after making the assertions.
- For Case 19, assert the temp fd was closed exactly once and replacement was not called.

### Route-level test decision

No route-level test is planned.

`ai_platform/http_server.py` currently exposes directory listing and file reading, but not `stat_text_file()` or `save_text_file()`. Adding a save/stat route would change the API surface and is outside this fix's scope. The unit tests assert the stable `AppError` status/code at the primitive boundary, which is what the generic HTTP handler serializes. Do not modify `tests/test_http.py` for this plan.

## Verification Commands

Run from the repository root, after implementation:

```sh
python3 -m unittest \
  tests.test_editor.EditorTests.test_root_replacement_with_real_directory_is_rejected_before_replacement \
  tests.test_editor.EditorTests.test_nested_parent_relocation_is_rejected_before_replacement -v
```

```sh
python3 -m unittest tests.test_editor -v
```

```sh
python3 -m unittest tests.test_editor tests.test_paths -v
```

```sh
python -m unittest discover -s tests -v
```

```sh
python -m compileall ai_platform tests
```

```sh
git diff --check
```

Expected results:

- The two blocker regression tests pass unchanged.
- All pre-existing 86 tests pass.
- New focused tests pass.
- Full discovery has 0 failures and 0 errors.
- Compile check passes.
- `git diff --check` reports no whitespace errors.

## Risk Review

### Exception precedence

- Cleanup closes must never raise over an active exception.
- `_open_dir_tracked()` must map the original traversal error, not the close error.
- Case 10 must raise `map_os_error()` after the predecessor close fails; the outer `except AppError` must close the current fd without remapping. Tests must use the recorded real predecessor/current fd numbers and assert one attempt for each.
- `_create_temp()` must preserve the original `fchmod()` failure even when close and unlink also fail. If unlink fails, the temp name may remain and the plan must not claim cleanup succeeded.
- Save unlink cleanup may raise only when no earlier error exists.
- `_verify_replacement()` must preserve its success or `file_write_failed` outcome through its `finally`.

### Descriptor ownership

- The main temp fd is relinquished before its required close, preventing an unsafe retry.
- A predecessor close failure is not retried, and the current fd still receives exactly one cleanup-close attempt.
- Case 10 tests record both actual fd numbers from the real `os.open` calls and assert the predecessor and current attempt counts against those identities.
- Failed best-effort closes may leak descriptors. This is preferable to closing a reused descriptor or misreporting the operation.
- No new double-close path is introduced.
- Tests verify close attempt counts for every injected close failure.

### Replacement state

- Cases 1-22 do not modify the target.
- Cases 23-24 are explicitly post-replacement and preserve the new bytes.
- Case 25 normally preserves a completed verified save; on an earlier error it preserves that error and state.
- No rollback is attempted after `os.replace()`.
- Verification failure is `file_write_failed`, not a claim that the original file remains.

### M1 compatibility

- `_open_dir_tracked()` is shared by stat/save and M1 list/read traversal. The changes only affect rare cleanup-close and traversal-fstat failure precedence; successful traversal and refusal semantics remain unchanged.
- `read_text_file()`, `list_directory()`, `_open_file()`, and their response shapes are not modified.
- No new error codes or HTTP behavior are introduced beyond replacing raw `internal_error` with the intended stable `AppError`.
- Full test discovery includes M1 path/security tests and must remain green.

### Test determinism

- Failure wrappers pass through real operations and fail only a selected fd/call.
- Temp/recheck/verification fds are identified by recording real `_open_target()`/`_create_temp()` results, not by guessing descriptor numbers.
- Case 10 records the actual predecessor and current directory fds from the real opens and asserts their exact close-attempt counts.
- No test assumes that a failed close released the descriptor.
- `/proc/self/fd` assertions remain limited to tests that do not deliberately fail a close.

### Compatibility and scope

- No changes to API routes, request/response shapes, configuration, dependencies, database, Git behavior, or M1 security rules.
- Only `ai_platform/files.py` and focused `tests/test_editor.py` tests change.
- The existing save error contract remains authoritative.

## Acceptance Criteria

1. All 25 cases are mapped to the planned handling in this document.
2. Every direct `fstat()` listed in Cases 1-3, 13-14, 16-18, 20-21, and 23 returns an `AppError` with the specified stable code/status.
3. No listed raw `OSError` can reach the HTTP generic handler as `internal_error`.
4. Stat cleanup close failures preserve metadata success or the pending `AppError`.
5. Directory traversal cleanup close failures preserve the original root/path/identity/`AppError` outcome.
6. Case 10 predecessor close failure returns `400 file_operation_failed`; the recorded real predecessor fd is attempted exactly once with no retry, and the recorded real current fd is cleanup-closed exactly once with no double close.
7. Case 15 always attempts to unlink the temp name even when close fails, and preserves `500 file_write_failed`. If unlink succeeds, no temp remains. If unlink also fails, the original target remains unchanged, the temp name may remain, the result remains `500 file_write_failed`, and no cleanup-success claim is made.
8. Case 19 temp close failure returns `500 file_write_failed`, does not retry, does not replace, leaves the original bytes, and removes the temp name.
9. Case 22 preserves a successful recheck or its original `AppError`.
10. Case 23 verification `fstat()` failure returns `500 file_write_failed` with new bytes still present.
11. Case 24 preserves verification success or `500 file_write_failed`, with new bytes still present.
12. Case 25 preserves completed save success or the earlier error, never a false `internal_error`.
13. No post-replacement path attempts rollback or claims the original file is still present.
14. No failed close is retried; each close target is attempted at most once.
15. All pre-replacement failure tests assert unchanged original bytes and the expected stable code. They assert no temporary file remains except in the deliberate Case 15 combined close-and-unlink failure, where the temp name may remain and must not be reported as cleaned up.
16. All post-replacement failure tests assert new bytes remain and no temporary file remains.
17. All 86 pre-existing tests still pass.
18. The two blocker regression tests remain unchanged and pass.
19. New deterministic tests cover every handling group and every distinct case in the case-to-test matrix.
20. `python -m unittest discover -s tests -v` passes with 0 failures and 0 errors.
21. `python -m compileall ai_platform tests` passes.
22. `git diff --check` passes.
23. No route, API contract, configuration, dependency, database, Git, or M1 security behavior changes.
24. Only the permitted files below are changed.

## Files Permitted to Change

Implementation and test changes:

- `ai_platform/files.py`
- `tests/test_editor.py`

Planning deliverable already created:

- `M2A-ISSUE1-FIX-PLAN.md`

No other files may be changed. In particular, do not modify `ai_platform/http_server.py`, `tests/test_http.py`, configuration, security modules, protected audit/planning documents, or M1 read/list behavior.
