# M2A Plan Corrections

Status: all ISSUE areas in `M2A-AUDIT-REPORT.md` are resolved in `M2A-IMPLEMENTATION-PLAN.md`. No unresolved blockers.

This correction pass modified only `M2A-IMPLEMENTATION-PLAN.md` and created this report. No implementation files or other planning documents were changed.

## Issue 1 — Save consistency

Resolved.

- Normal and explicit-overwrite saves now both use the same secure same-directory temporary-file path.
- Temp creation requires `O_CREAT | O_EXCL | O_NOFOLLOW`, an unpredictable name, restrictive initial permissions, supported mode/ownership application, file `fsync`, atomic `os.replace`, and directory `fsync` where supported.
- Content changes map to `409 file_conflict`; identity/kind/ownership/mode/path substitution maps to `409 file_identity_changed`.
- Post-write verification is defined against the captured temporary-file identity plus regular-file kind, content hash, size, mode, and ownership.
- Sections updated: §4.4, §4.8, §5.5, §7.1, §7.5, §8 Stage 2, §11.

## Issue 2 — Same-user filesystem race

Passed. No plan change required.

- The residual same-user TOCTOU limitation and absence of portable content compare-and-swap remain documented honestly in §4.4, §6.10 B5, §7.1, and §11.

## Issue 3 — Git streaming, timeouts, and process groups

Resolved.

- Output-cap contract is explicit per endpoint: status/log return HTTP 200 with `truncated: true`; diff/non-truncatable commands return `413 git_output_too_large`; config safety-scan cap returns `200 available: false` with `unsafe_repository_configuration`.
- Timeout and output-cap handling terminates the complete process group, reaps the direct child and descendants, and fails closed with `503 git_unavailable` if complete reaping cannot be established.
- Tests must prove bounded reading stops at the cap before unbounded buffering/parsing and that spawned children/grandchildren do not survive.
- Sections updated: §4.5, §4.6, §4.7, §4.8, §4.9, §6.2, §6.6, §6.7, §6.10 B1, §7.2, §7.3, §8 Stage 6/7, §11.

## Issue 4 — Git isolation, eligibility, markers, and safety failures

Resolved.

- Repository classification now has ordered mappings for missing Git, bare repositories, non-repositories, non-root worktrees, unsupported layouts, ownership, and config.
- Status uses `--ignore-submodules=all`; submodules are opaque gitlinks and are never read, recursed into, or executed.
- Test Git environments now mirror production isolation, including config files, pager, optional locks, object-directory isolation, `HOME`/`XDG_CONFIG_HOME`, `TMPDIR`, and `GIT_*`/`SSH_*` unsets/overrides.
- Mtime and temp-cleanup snapshots are required in both non-mutation tests and helper fixtures.
- Repository-level safety failures return the same HTTP 200 `available: false` reason on status/log/diff. A failed global runner safety gate returns `503 git_unavailable` on all three endpoints.
- Sections updated: §4.5, §6.2, §6.3, §6.5, §6.6, §6.9, §6.10 B1/B4, §7.2, §7.3, §8 Stage 6/7, §11.

## Issue 5 — M1 preservation and exact adaptation

Resolved.

- The unauthorized rename of `test_file_limits_and_read_only_routes` was removed.
- M2A now applies only the `PUT file` 405 probe replacement at the actual repository location, preserving byte/mtime non-mutation assertions.
- Sections updated: §8 Stage 9, §9.2, §9.4, §11.

## Issue 6 — Scope exclusions

Passed. No plan change required.

- Checkpoint/restore, schema changes, Git writes, terminal execution, and AI execution remain forbidden.

## Issue 7 — Acceptance commands, file map, tests, and checklist

Resolved.

- Save temp-file flags/durability, both save paths, identity/content error mapping, post-write verification, bounded streaming, process-group cleanup, output-cap behavior, submodule opacity, environment isolation, and mtime/temp-cleanup evidence are now required in the test plan and final checklist.
- Intermediate gates run only tests for completed stages; Stage 9 runs the complete planned modules.
- Acceptance commands remain unchanged across §7.6, §8 Stage 9, and §11.
- Sections updated: §3.2, §7.1–§7.3, §8 introduction, §8 Stage 2/6/7/9, §11.

## Final Consistency Check

- File map, staged gates, test requirements, acceptance commands, and final checklist agree.
- No stale requirement for `--ignore-submodules=none` or the M1 test rename remains.
- No contradiction remains between save content conflicts and identity failures.
- No unresolved blockers.
