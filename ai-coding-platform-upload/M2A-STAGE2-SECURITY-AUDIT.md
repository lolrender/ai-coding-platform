# M2A Stage 2 Security Audit

Status: **BLOCKED**

Audit date: 2026-10-26

Scope: `ai_platform/files.py` Stage 2 stat/hash and safe-save primitives, `tests/test_editor.py`, and the Stage 2 requirements in `M2A-IMPLEMENTATION-PLAN.md`, `M2A-PLAN-CORRECTIONS.md`, `M2A-STAGE2-REVIEW.md`, and `M2-SAFETY-ADDENDUM.md`.

Constraints observed:

- No source or test files were edited.
- No dependencies were installed and no commit was made.
- The only workspace file created by this audit is this report.
- Reproduction experiments were run only in newly created temporary directories under `/tmp` and removed afterward.
- Protected planning/review documents were treated as read-only.

## Decision

**BLOCKED.** One reproducible path-confinement defect lets a save report success after the registered root or a containing directory has been replaced/relocated, with the new bytes written outside the intended project path. The save path does not bind its retained parent-directory descriptor to the root/path ancestry it validated.

Two non-blocking issues remain:

1. Several filesystem failures are not mapped to the required stable save/stat error codes.
2. Required adversarial tests are missing for the path-confinement defect and several explicit final-verification and cleanup cases.

## Verification Commands

The required audit commands passed on the current tree:

```sh
python3 -m unittest tests.test_editor tests.test_paths -v
```

Result: 42 tests, 0 failures, 0 errors, 0 skipped, 0.230 s.

```sh
python -m unittest discover -s tests -v
```

Result: 84 tests, 0 failures, 0 errors, 0 skipped, 9.475 s.

Passing tests do not clear the blocker below because the required root/parent-identity substitution case is not tested.

## Blocker

### BLOCKER-1: Save does not bind the retained parent fd to the validated root/path ancestry

**Affected code**

- `ProjectFiles._check_root()` at `ai_platform/files.py:139-152`
- `ProjectFiles._open_dir()` at `ai_platform/files.py:154-178`
- `ProjectFiles.save_text_file()` at `ai_platform/files.py:583-627`
- `ProjectFiles._recheck_target()` at `ai_platform/files.py:457-505`
- `ProjectFiles._verify_replacement()` at `ai_platform/files.py:515-545`

**What happens**

`save_text_file()` opens the target through a retained `parent_fd` (`files.py:583`). `_check_root()` only resolves the root path and compares its string spelling (`files.py:139-152`); it does not capture or compare the root directory's device/inode identity. `_recheck_target()` validates the final component through the retained `parent_fd`, not the ancestry from the root path to that fd. The pre-replacement check at `files.py:609-611` therefore passes even when:

- the registered root directory has been renamed and a different directory recreated at the same path; or
- a containing directory has been moved outside the root and replaced/removed at its original path.

`os.replace()` at `files.py:611-617` then writes through the stale retained fd. `_verify_replacement()` opens the final component through the same stale `parent_fd`, so it also verifies the moved/outside file and returns success. `_check_root()` sees an unchanged root path string and does not detect the substitution.

This violates the explicit Stage 2 requirements that the target "must remain inside the unchanged project root" (`M2A-IMPLEMENTATION-PLAN.md` §4.4), that a changed path/substitution return `409 file_identity_changed` (`M2A-STAGE2-REVIEW.md` steps 8 and 13), and that a changed registered root be rejected without writing.

**Reproduction evidence**

Two temporary `/tmp` experiments injected the race from `_write_all()`, which is the same interval in which a concurrent same-user process can act:

1. Root swap with a real replacement directory:
   - Rename the registered root to `outside/root-old`.
   - Recreate a directory at the original root path containing a decoy `note.txt`.
   - Save succeeds.
   - The recreated root still contains the decoy, while `outside/root-old/note.txt` contains the new saved bytes.
   - The returned result claims `path: "note.txt"` succeeded.

2. Nested parent relocation:
   - Rename `root/sub` to `outside/sub` during the save.
   - Save succeeds for `sub/note.txt`.
   - `root/sub/note.txt` does not exist, while `outside/sub/note.txt` contains the new saved bytes.

The defect is not the unavoidable content compare-and-swap race documented in B5. It is a missing binding between the path ancestry that was validated and the directory fd used for replacement and verification. It is fixable by revalidating the root and every retained directory path identity immediately before replacement, and by rejecting the operation if the path no longer resolves to the same directory/target ancestry. A residual race after that revalidation still needs the documented same-user limitation.

**Test gap**

`test_changed_root_is_rejected_before_save` (`tests/test_editor.py:556-575`) and `test_changed_root_during_save_aborts_before_replacement` (`tests/test_editor.py:577-598`) move the root and leave a symlink at the old path. They do not recreate a real directory at the same path, do not test a nested containing-directory relocation, and therefore do not exercise this blocker. A test must assert no success, no outside write, and no stray temp file for both root-inode substitution and nested-parent relocation.

## Issues

### ISSUE-1: Incomplete exception mapping for fstat/close failures

**Affected code**

- `ProjectFiles._metadata_from_fd()`: `files.py:285,290,302`
- `ProjectFiles._inspect_save_target()`: `files.py:356,381`
- `ProjectFiles._apply_temp_metadata()`: `files.py:432,448`
- `ProjectFiles._recheck_target()`: `files.py:465,482`
- `ProjectFiles._verify_replacement()`: `files.py:528`
- `save_text_file()` temp close and parent close: `files.py:601-602,659`
- HTTP fallback: `ai_platform/http_server.py:132-141`

Most filesystem calls are mapped, but these `os.fstat()` calls and the main temp-file `os.close()` are outside the relevant `try/except` mappings. A raw `OSError` propagates to the generic `except Exception` in `_dispatch()` and becomes `500 internal_error`, rather than the documented save/stat code:

- A post-write verification `fstat()` failure should be reported as `500 file_write_failed` under the post-write verification contract, but currently becomes `internal_error`.
- A target/recheck `fstat()` failure becomes `internal_error` rather than `file_identity_changed` or a documented file error.
- A temp-file close failure becomes `internal_error` rather than `file_write_failed`.
- If the final `os.close(parent_fd)` at `files.py:659` fails after a successful replacement and verification, the already-successful save becomes a generic `500 internal_error`. That is an inaccurate response and an untested path.

The target is still not silently reported as successfully saved by these paths, so this is not the blocker. However, it violates the stable error mapping and the requirement to report post-replacement verification failures as `file_write_failed` honestly. Add mappings/tests for `fstat`, temp close, and parent close failures. Rare close-after-error paths that can mask an existing mapped error should also be reviewed.

### ISSUE-2: Required adversarial coverage is incomplete

The tests are substantially genuine: they use real temporary trees, real substitutions, real filesystem operations, and wrappers that still execute real calls. They are not merely asserting mocked return values. However, explicit Stage 2 cases remain untested:

- Root-inode substitution and nested containing-directory relocation (the blocker).
- Final target becoming binary, invalid UTF-8, or oversized between checks, which must return `file_too_large`/`file_not_editable` and clean the temp file (`M2A-STAGE2-REVIEW.md` step 9). Existing non-editable tests at `tests/test_editor.py:265-287` cover only the initial target.
- Post-replacement verification mismatch for size, regular-file kind, uid, and gid. `test_post_replace_verification_failure_is_reported` (`tests/test_editor.py:718-753`) covers hash only; `test_verification_detects_identity_mismatch` (`tests/test_editor.py:755-773`) covers mode only.
- Actual ownership application via `fchown` (success/failure). `test_save_rejects_foreign_ownership` (`tests/test_editor.py:364-376`) mocks `geteuid`; it does not exercise a real foreign-owned file or `fchown`.
- Kind/owner substitution before final recheck. Symlink, inode, and mode are covered; kind and owner are not.
- Temp cleanup on every failure branch: `_create_temp` failure/collision exhaustion, temp fchmod/fchown failure, temp xattr refusal, final binary/oversized rejection, unmapped `fstat` failure, close failure, and path/root substitution.
- The "Save does not alter `.git` index, HEAD, branches, or refs" test (`tests/test_editor.py:775-791`) checks only files under the fake `.git` directory. It does not snapshot refs or actual Git index/HEAD/worktree state. Stage 2 save does not invoke Git, so this is a coverage note rather than evidence of a mutation bug.

These gaps matter because the audit requirement is not just that the happy path works, but that the promised refusal, cleanup, and verification behavior is mechanically proven.

## Notes

- **Bounded reads and descriptor hashing pass.** `_read_bounded()` reads at most `limit + 1` bytes (`files.py:61-73`); stat avoids reading oversized files (`files.py:285-300`); all content hashes are derived from bytes read through the opened descriptor. `test_stat_binary_invalid_and_oversized` (`tests/test_editor.py:88-108`) proves oversized stat does not call the reader, and `test_stat_opens_stable_target_once` (`tests/test_editor.py:137-147`) proves a stable stat opens the target once. The M1 read path remains bounded (`files.py:236-270`).
- **M1 read behavior is unchanged.** The uncommitted diff shows no removed lines from `read_text_file()`, and its response remains `{"path", "content", "size"}`. `tests/test_paths.py:58-100` and `tests/test_http.py:191` pass, and `test_save_updates_content_and_preserves_metadata` checks the read response shape.
- **Temp workflow largely passes.** `_create_temp()` uses the same `.ai-platform-save-` + 128-bit random token path for normal and overwrite saves, `O_CREAT | O_EXCL | O_NOFOLLOW`, mode `0600`, and close-on-exec where available (`files.py:403-429`). `test_save_uses_secure_unique_temp_and_dir_fds` (`tests/test_editor.py:378-444`) observes real calls and checks flags, mode, uniqueness, same-directory replacement, file fsync, and directory fsync.
- **Conflict and recheck behavior passes for tested cases.** Stale-base conflicts, overwrite resolution, post-overwrite content rechecks, symlink/inode/mode substitutions, and changed-root-missing cases return the expected codes and leave bytes/temps as asserted (`tests/test_editor.py:194-231,446-554,577-598`).
- **fsync and no-rollback behavior passes for tested cases.** File fsync, directory fsync failure after replacement, unsupported directory fsync, replacement failure, verification failure, and descriptor cleanup are covered (`tests/test_editor.py:642-753,793-824`). Post-replacement failure is reported without claiming rollback.
- **Unsupported-condition refusal passes for the tested initial target.** Hardlinks, special mode bits, foreign ownership predicate, and extended attributes are refused with `file_identity_changed`; binary, invalid UTF-8, and oversized targets are refused before writing (`tests/test_editor.py:265-376`). ACLs are conservatively covered through the xattr refusal path; xattr unavailability is explicitly skipped.
- **Stat concurrency remains advisory.** `_metadata_from_fd()` retries twice and returns the last bounded snapshot if the file is unstable both times. That is allowed by the review's bounded-retry guidance and does not claim path-level atomicity. Save remains the authoritative path.
- **Remaining same-user races beyond the blocker should be documented.** Temp-name substitution before replacement, a hardlink added to the temp inode after metadata application, and changes after replacement verification are same-user races that can produce an honest `file_write_failed` but cannot provide rollback. The current docstring covers final-validation/replacement and post-replacement modification, but not these adjacent cases. They are not separate blockers because a same-user writer already has direct filesystem access, but the documentation should be precise.

## Required Follow-Up Before Re-Audit

1. Bind the validated ancestry to the directory fds used for replacement: capture root identity, revalidate the root and containing-directory path identity immediately before replacement, and reject substitution with the correct project/identity error before any write.
2. Map all save/stat `fstat` and temp/parent `close` failures to the documented stable error codes; do not let an already-successful save turn into `internal_error`.
3. Add tests for root-inode replacement, nested-parent relocation outside the root, final binary/oversized/invalid targets, size/kind/uid/gid verification mismatches, ownership application/failure, and cleanup on each remaining failure branch.
4. Rerun the two required audit commands and re-audit the changed save path.
