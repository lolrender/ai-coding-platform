# M2A ISSUE-1 Investigation

Status: investigation complete; no fixes applied

Scope: `ISSUE-1` from `M2A-STAGE2-SECURITY-AUDIT.md` only. This investigation covers `fstat`, `close`, and temporary-file cleanup operations in the current stat/save paths that can bypass the intended stable error mapping.

Constraints observed:

- No source or test files were edited.
- No dependencies were installed and no commit was made.
- The only workspace file created by this investigation is this report.

## Summary

I found **25 distinct failure cases**:

- 11 direct `fstat()` cases.
- 14 `close()`/descriptor-cleanup cases.

A raw `OSError` from any escaping case reaches the generic exception handler at `ai_platform/http_server.py:136-141` and is exposed as `500 internal_error`, not the intended stable error. Some cleanup failures instead mask an already-correct `AppError`.

No investigated failure changes the target before replacement. The post-replacement cases matter because the replacement has already happened and the response must not imply otherwise.

## Shared Mapping Rule

The smallest safe correction is:

1. Wrap each direct `fstat()` with the mapping appropriate to its context.
2. Use a best-effort `_close_quietly(fd)` helper for cleanup closes after a result or exception is already established, so cleanup cannot mask that result/error.
3. For the main temporary-file close before replacement, convert failure to `500 file_write_failed`; do not silently continue.
4. For the normal traversal close of a superseded directory fd, convert failure through `map_os_error()` (`400 file_operation_failed` for ordinary I/O errors) before replacement.
5. Preserve the successful result or prior `AppError` when a post-result cleanup close fails.
6. Do not attempt rollback after replacement.

A genuine `close()` failure may leave a descriptor open; portable APIs provide no guaranteed recovery. The response should still be accurate, and the limitation should not be hidden by an unrelated `internal_error`.

## Stat Path

### Case 1: `_metadata_from_fd()` initial `fstat()`

- **Location:** `ai_platform/files.py:359`.
- **Trigger:** `os.fstat(fd)` fails before the target kind/size is known.
- **Current external result:** raw `OSError` escapes `_metadata_from_fd()`, `stat_text_file()`, and the route; HTTP becomes `500 internal_error`.
- **Stable result:** `map_os_error(exc)`; normally `400 file_operation_failed` for an I/O failure.
- **Replacement state:** no write path; no replacement.
- **Data outcome:** original file unchanged; stat metadata is unavailable.
- **Minimal fix:** catch `OSError` and `raise map_os_error(exc) from exc`.
- **Test:** patch `os.fstat` to fail only on the first metadata call; assert `400 file_operation_failed`, unchanged bytes, and successful descriptor cleanup.

### Case 2: `_metadata_from_fd()` pre-read oversized `fstat()`

- **Location:** `ai_platform/files.py:364`.
- **Trigger:** the initial stat showed an oversized file, then the second `fstat()` fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `map_os_error(exc)`; normally `400 file_operation_failed`.
- **Replacement state:** no write path; no replacement.
- **Data outcome:** original file unchanged; oversized metadata is unavailable.
- **Minimal fix:** map the second `fstat()` the same way as Case 1.
- **Test:** patch only the second metadata `fstat()` for `large.txt`; assert the mapped status/code.

### Case 3: `_metadata_from_fd()` post-read `fstat()`

- **Location:** `ai_platform/files.py:376`.
- **Trigger:** the bounded read succeeds, then the stability `fstat()` fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `map_os_error(exc)`; normally `400 file_operation_failed`.
- **Replacement state:** no write path; no replacement.
- **Data outcome:** original file unchanged; no metadata response is produced.
- **Minimal fix:** map the post-read `fstat()`.
- **Test:** read a normal text file, fail the third metadata `fstat()`, and assert the mapped error.

### Case 4: `stat_text_file()` target `close()`

- **Location:** `ai_platform/files.py:413`.
- **Trigger:** closing the opened target fd fails, either after successful metadata extraction or while another `AppError` is propagating.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`. If metadata extraction already raised, the close failure masks that error.
- **Stable result:** preserve the already-determined result: successful metadata (HTTP 200 at the route) or the pending `AppError`. Do not replace it with `internal_error`.
- **Replacement state:** no write path; no replacement.
- **Data outcome:** original file unchanged; metadata may already be available but is discarded by the current failure.
- **Minimal fix:** use best-effort close in this `finally` block; preserve any active exception.
- **Test:** inject target-close failure after successful metadata and assert metadata still returns; inject a metadata `AppError` plus close failure and assert the original code is preserved.

### Case 5: `stat_text_file()` parent `close()`

- **Location:** `ai_platform/files.py:420`.
- **Trigger:** closing the retained parent directory fd fails after the metadata result or an `AppError` is ready.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`; an already-successful stat or mapped error is lost.
- **Stable result:** preserve the successful metadata response or the pending `AppError`.
- **Replacement state:** no write path; no replacement.
- **Data outcome:** original file unchanged.
- **Minimal fix:** best-effort close in the outer `finally`; preserve the active exception/result.
- **Test:** fail only the parent close and assert the successful stat response; combine with a metadata failure and assert preservation of the original error.

## Directory Traversal Cleanup

These cases affect `_open_dir_tracked()`, which is used by both stat and save.

### Case 6: root fd `close()` after root `fstat()` failure

- **Location:** `ai_platform/files.py:200-205` (close at `202`).
- **Trigger:** the root `fstat()` fails and the subsequent cleanup `close(fd)` also fails.
- **Current external result:** the close `OSError` escapes the helper because this block is outside its later `try`; HTTP `500 internal_error`, masking the original root mapping.
- **Stable result:** preserve the original root error: `map_os_error()` for stat/initial traversal, or `project_root_changed`/`project_root_not_found`/`project_root_denied` for revalidation.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged.
- **Minimal fix:** best-effort close on this error path, then raise the originally mapped root error.
- **Test:** fail root `fstat()` and that cleanup close; assert the original root code, not `internal_error`.

### Case 7: root fd `close()` after root identity mismatch

- **Location:** `ai_platform/files.py:206-212` (close at `207`).
- **Trigger:** revalidation root identity differs, and closing the newly opened root fd fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`, masking the intended `403 project_root_changed`.
- **Stable result:** `403 project_root_changed`.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged; temporary cleanup still occurs in save.
- **Minimal fix:** best-effort close before raising the identity error.
- **Test:** combine root replacement with root-close failure; assert `403 project_root_changed` and no write/temp.

### Case 8: next fd `close()` after nested snapshot `fstat()` failure

- **Location:** `ai_platform/files.py:226-231` (close at `230`).
- **Trigger:** the nested directory `fstat()` fails, then closing the newly opened nested fd fails.
- **Current external result:** the close failure usually replaces the original error and is then remapped by the outer handler (`409 file_identity_changed` for revalidation, `map_os_error` for stat). If the outer cleanup close also fails, raw `OSError` becomes `500 internal_error`. The original failure is always masked.
- **Stable result:** preserve the nested mapping: `409 file_identity_changed` during save revalidation, or the original `map_os_error` result for initial traversal/stat.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged; save temporary cleanup continues.
- **Minimal fix:** best-effort close in the inner exception path before re-raising.
- **Test:** fail nested `fstat()` and that nested close; assert the nested identity/stat code survives.

### Case 9: next fd `close()` after nested identity mismatch

- **Location:** `ai_platform/files.py:232-235` (close at `234`).
- **Trigger:** a nested snapshot differs from the expected snapshot, and closing the mismatched fd fails.
- **Current external result:** close failure is normally caught by the outer handler and still becomes `409 file_identity_changed` for save revalidation, but it masks the actual identity mismatch; if the outer close fails too, it becomes `500 internal_error`.
- **Stable result:** `409 file_identity_changed` for save revalidation; preserve the original mapped stat error for stat traversal.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged.
- **Minimal fix:** best-effort close, then raise the intended identity error.
- **Test:** replace a nested directory with a different real directory and fail the cleanup close; assert `409` and unchanged bytes/temp cleanup.

### Case 10: previous fd `close()` on successful traversal advance

- **Location:** `ai_platform/files.py:236-239` (close at `238`).
- **Trigger:** the next directory opens successfully, but closing the superseded directory fd fails.
- **Current external result:** the outer handler catches the close `OSError`, closes the current fd, and maps it (`409 file_identity_changed` in save revalidation or a mapped stat error). If that second close fails, raw `OSError` becomes `500 internal_error`. A valid traversal is aborted.
- **Stable result:** `map_os_error(exc)` (`400 file_operation_failed` for a normal I/O failure); this is a file-operation failure, not a target identity change.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged.
- **Minimal fix:** catch the superseded-close failure explicitly, best-effort close the current fd, and raise `map_os_error()` rather than letting it be mistaken for an identity change.
- **Test:** fail the first superseded-directory close; assert `400 file_operation_failed` before replacement and cleanup of any other descriptors.

### Case 11: outer fd `close()` while handling an `OSError`

- **Location:** `ai_platform/files.py:243-247` (close at `244`).
- **Trigger:** traversal raises an `OSError`, then cleanup `close(fd)` fails.
- **Current external result:** raw cleanup `OSError` escapes; HTTP `500 internal_error`, masking the original mapped error.
- **Stable result:** preserve the original `map_os_error()` or root/nested revalidation error.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged.
- **Minimal fix:** best-effort close inside the handler, then raise the original mapped error.
- **Test:** fail nested `os.stat()`/`os.open()` plus cleanup close; assert the original mapped code survives.

### Case 12: outer fd `close()` while handling an `AppError`

- **Location:** `ai_platform/files.py:248-250` (close at `249`).
- **Trigger:** traversal raises `AppError` (`symlink_rejected`, `invalid_path`, or `file_identity_changed`), then cleanup close fails.
- **Current external result:** raw `OSError` replaces the intended `AppError`; HTTP `500 internal_error`.
- **Stable result:** preserve the original `AppError` and status.
- **Replacement state:** before replacement; target unchanged.
- **Data outcome:** no write; original file unchanged.
- **Minimal fix:** best-effort close in the `except AppError` handler, then re-raise unchanged.
- **Test:** trigger a symlink/non-directory revalidation failure plus cleanup close failure; assert the intended stable code.

## Save Path Before Replacement

### Case 13: `_inspect_save_target()` initial `fstat()`

- **Location:** `ai_platform/files.py:430`.
- **Trigger:** `fstat()` fails on the initially opened target.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `409 file_identity_changed` because target identity/kind/ownership/mode cannot be safely established.
- **Replacement state:** before temporary creation and replacement.
- **Data outcome:** original file unchanged; no temporary file exists yet.
- **Minimal fix:** catch `OSError` and raise `_identity_changed()`.
- **Test:** fail the first target `fstat()`; assert `409`, unchanged bytes, and no temporary file.

### Case 14: `_inspect_save_target()` post-read `fstat()`

- **Location:** `ai_platform/files.py:455`.
- **Trigger:** the bounded initial read succeeds, then the stability `fstat()` fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `409 file_identity_changed`.
- **Replacement state:** before temporary creation and replacement.
- **Data outcome:** original file unchanged; no temporary file exists.
- **Minimal fix:** map this `fstat()` to `_identity_changed()`.
- **Test:** fail only the post-read inspection `fstat()`; assert `409`, unchanged bytes, and no temp.

### Case 15: `_create_temp()` cleanup `close()` after `fchmod()` failure

- **Location:** `ai_platform/files.py:493-501` (close at `496`).
- **Trigger:** the restrictive `fchmod()` fails, then closing the new temporary fd fails.
- **Current external result:** raw close `OSError`; HTTP `500 internal_error`, masking the intended `500 file_write_failed`. Because the unlink is after the close, a close failure also skips temporary-name cleanup.
- **Stable result:** `500 file_write_failed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; a temporary file may remain if close prevents the unlink attempt.
- **Minimal fix:** best-effort close, always attempt `unlink(name, dir_fd=parent_fd)`, then raise `_write_failed()` preserving the original chmod error.
- **Test:** fail temp `fchmod()` and its cleanup close; assert `file_write_failed`, target unchanged, and no leftover `_TEMP_PREFIX` file.

### Case 16: `_apply_temp_metadata()` initial `fstat()`

- **Location:** `ai_platform/files.py:506`.
- **Trigger:** `fstat()` fails on the temporary fd before metadata application.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `500 file_write_failed` (temporary-file write/metadata stage failed).
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temporary file exists and is cleaned through the outer `finally`.
- **Minimal fix:** catch `OSError` and raise `_write_failed()`.
- **Test:** fail the first temp metadata `fstat()`; assert `500 file_write_failed`, original unchanged, and no temp.

### Case 17: `_apply_temp_metadata()` final `fstat()`

- **Location:** `ai_platform/files.py:522`.
- **Trigger:** ownership/mode application succeeds, then the final verification `fstat()` fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `500 file_write_failed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temp is cleaned.
- **Minimal fix:** map to `_write_failed()`.
- **Test:** fail the final temp metadata `fstat()`; assert `file_write_failed`, unchanged target, no temp.

### Case 18: temporary identity `fstat()` before replacement

- **Location:** `ai_platform/files.py:679`.
- **Trigger:** after temp write, metadata application, and file fsync, `fstat(temp_fd)` fails while capturing the identity needed for post-replacement verification.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `500 file_write_failed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temp is closed best-effort and unlinked by the outer `finally`.
- **Minimal fix:** catch `OSError` and raise `_write_failed()`.
- **Test:** fail this specific `fstat()`; assert `500`, unchanged target, and no temp.

### Case 19: main temporary-file `close()` before replacement

- **Location:** `ai_platform/files.py:680`.
- **Trigger:** the temp fd close after fsync/identity capture fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `500 file_write_failed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; `temp_fd` remains non-`None`, so the outer `finally` retries a best-effort close and unlinks the temporary name.
- **Minimal fix:** wrap this close in `try/except OSError` and raise `_write_failed()`; only assign `temp_fd = None` after a successful close.
- **Test:** fail only the main temp close; assert `file_write_failed`, original bytes unchanged, and no temp file remains.

### Case 20: `_recheck_target()` initial `fstat()`

- **Location:** `ai_platform/files.py:539`.
- **Trigger:** `fstat()` fails on the target fd reopened for the final recheck.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `409 file_identity_changed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temp is cleaned by the save `finally`.
- **Minimal fix:** catch `OSError` and raise `_identity_changed()`.
- **Test:** fail the first recheck `fstat()`; assert `409`, unchanged bytes, no temp.

### Case 21: `_recheck_target()` post-read `fstat()`

- **Location:** `ai_platform/files.py:556`.
- **Trigger:** the recheck read succeeds, then its stability `fstat()` fails.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `409 file_identity_changed`.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temp is cleaned.
- **Minimal fix:** map to `_identity_changed()`.
- **Test:** fail only the second recheck `fstat()`; assert `409`, unchanged bytes, no temp.

### Case 22: `_recheck_target()` target `close()`

- **Location:** `ai_platform/files.py:578-579`.
- **Trigger:** closing the reopened target fd fails after a successful recheck or while a recheck error is propagating.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`. If the recheck already produced `file_identity_changed`, `file_conflict`, `file_too_large`, or `binary_file`, the close failure masks it.
- **Stable result:** preserve the recheck result/error; a cleanup close failure must not replace a stable pre-replacement error.
- **Replacement state:** before replacement.
- **Data outcome:** original file unchanged; temp is cleaned by the save `finally`.
- **Minimal fix:** best-effort close in `finally`; preserve any active exception.
- **Test:** combine a recheck identity error with close failure and assert `409 file_identity_changed`; separately fail close after a successful recheck and verify the save still proceeds or fails only with an explicitly chosen documented code.

## Save Path After Replacement

### Case 23: `_verify_replacement()` `fstat()`

- **Location:** `ai_platform/files.py:602`.
- **Trigger:** `fstat()` fails on the newly replaced target.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`.
- **Stable result:** `500 file_write_failed`.
- **Replacement state:** after replacement; the new content is already installed.
- **Data outcome:** replacement occurred; correctness is uncertain because post-replacement verification could not run. The response must not imply that the original file is still in place.
- **Minimal fix:** catch `OSError` and raise `_write_failed()`.
- **Test:** fail the verification `fstat()`; assert `500 file_write_failed`, new bytes present, and no temp.

### Case 24: `_verify_replacement()` target `close()`

- **Location:** `ai_platform/files.py:618-619`.
- **Trigger:** closing the verification fd fails after successful verification or while `file_write_failed` is propagating.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`. On success it reports failure after a successful replacement; on verification failure it masks the intended `file_write_failed`.
- **Stable result:** preserve the verification result: success (`mtime_ns` and HTTP 200) when verification passed, or `500 file_write_failed` when verification failed.
- **Replacement state:** after replacement.
- **Data outcome:** replacement already occurred. If verification passed, the new file was verified; if verification failed, the replacement remains unverified/incorrect.
- **Minimal fix:** capture the verification result/error, best-effort close, and preserve the result/error rather than letting cleanup raise.
- **Test:** fail only the verification close after a valid replace and assert success with new bytes; combine a verification failure with close failure and assert `file_write_failed` survives.

### Case 25: `save_text_file()` final parent-directory `close()`

- **Location:** `ai_platform/files.py:744-745`.
- **Trigger:** the final `close(parent_fd)` fails, either after a successful replacement/verification or while an earlier `AppError` is propagating.
- **Current external result:** raw `OSError`; HTTP `500 internal_error`. After a successful save this reports failure even though replacement and verification completed. On failure paths it masks the original error.
- **Stable result:** preserve the save result: success with the replaced/verified file, or the pending `AppError`. Do not report `internal_error` after replacement.
- **Replacement state:** after replacement when the save otherwise succeeded; before/no replacement when an earlier error is active.
- **Data outcome:** if the save otherwise succeeded, replacement occurred and verification passed; the client currently receives a false failure. If an earlier error is active, the original file state follows that error.
- **Minimal fix:** best-effort close in the outer `finally`, preserving the return value or active exception. A true close failure may leave a descriptor open; that limitation should be documented rather than converted into a false `internal_error`.
- **Test:** fail only the final parent close after a successful save; assert success, new bytes, and no temp. Combine with an early `file_write_failed`/identity error plus parent-close failure and assert the original code survives.

## Reviewed but Not Counted

These operations are already mapped or explicitly suppressed and do not independently escape the stable mapping:

- `_write_all()` maps write failures to `500 file_write_failed` (`ai_platform/files.py:125-134`).
- Temporary open, initial chmod, ownership/mode application, temp fsync, replacement, and directory fsync are mapped to `file_write_failed` or `file_identity_changed` (`ai_platform/files.py:477-520`, `676-678`, `691-702`).
- `_create_temp()` temporary unlink failure is intentionally suppressed (`ai_platform/files.py:497-500`).
- Save temporary cleanup preserves an existing error, or maps a cleanup-only unlink failure to `file_write_failed` when no prior error exists (`ai_platform/files.py:735-743`).
- Save `finally` closes for `temp_fd`, `target_fd`, and `revalidated_parent_fd` already suppress `OSError` (`ai_platform/files.py:719-734`); they do not mask the original exception, though a genuinely failing close may leak a descriptor.
- `_directory_snapshot()` `fstat()` failures are mapped by its callers when the cleanup close succeeds (`ai_platform/files.py:62-67`, `199-205`, `226-247`).

## Tests Needed

Use deterministic wrappers rather than mocked return values:

- Count/target specific `os.fstat()` calls so only the intended call fails.
- Patch `os.close()` only for the specific fd/path under test, and still close other fds normally.
- For masking cases, force both the original failure and the cleanup-close failure, then assert the original stable `AppError` survives.
- For post-replacement cases, assert the new bytes are present and the response is `500 file_write_failed` (or success for a post-success cleanup close), never `internal_error` and never a claim that the original file is unchanged.
- Assert `_TEMP_PREFIX` cleanup on every pre-replacement failure case.
- Add one route-level test for at least one raw-`fstat` case and one post-replacement parent-close case to prove the HTTP envelope no longer becomes `internal_error`.
