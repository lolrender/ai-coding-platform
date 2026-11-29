# PASS3B Part 3 Implementation Plan

Status: audit and implementation planning only. No implementation or test files have been changed by this plan.

Scope: Git porcelain v2 status parsing, submodule handling, and the adjacent diff/file-browser boundary.

## 1. Executive Summary

The current status parser is not safe to repair with small field-index changes. It assumes a NUL-delimited record layout that does not match Git porcelain v2, so every supported record type is misparsed:

- Ordinary and unmerged records read the next record instead of the path in the current record.
- Rename/copy records read the following record as the current path and discard the original path.
- Branch ahead/behind data is discarded.
- Status characters are hard-coded rather than taken from Git.
- Unknown and malformed records are silently skipped.
- Git failures are not checked, so a failed status command can appear as a clean repository.
- Submodule changes are hidden by `--ignore-submodules=all`.

A separate confirmed security issue exists in diff handling: with an untrusted root config `diff.submodule=diff`, Git can execute a diff driver configured inside the submodule. `--submodule=short` prevents that, but the current diff commands do not pin it.

The plan is to:

1. Replace the status parser with a strict, pure parser that follows the actual NUL layout.
2. Fail closed on malformed, truncated, undecodable, unsafe, or non-zero-exit status output.
3. Stop suppressing submodule changes and report submodule entries explicitly without recursing.
4. Pin diff behavior to non-recursive short submodule output and reject path-specific diffs below a gitlink.
5. Add regression tests for every status record type, path edge case, submodule state, failed command, and diff-driver case.
6. Preserve all Part 1 supervisor and Part 2 execution-safety behavior.

## 2. Audited Behavior and Evidence

### 2.1 Status command and parser

- `ai_platform/git_service.py:1897` defines `get_status()`.
- `ai_platform/git_service.py:1902` runs:

  ```text
  status --porcelain=v2 -z --branch --untracked-files=all --ignore-submodules=all --find-renames
  ```

- `ai_platform/git_service.py:1911-1912` treats output truncation as `available: true`, an empty entry list, and `truncated: true`.
- `ai_platform/git_service.py:1915` splits the entire output on NUL and then treats each NUL field as an independent record.
- `ai_platform/git_service.py:1930-1946` parses branch headers, but `ai_platform/git_service.py:1941-1943` discards `# branch.ab`.
- `ai_platform/git_service.py:1948-1990` parses `1`, `?`, `2`, and `u` records using the wrong field positions and hard-coded status values.
- `ai_platform/git_service.py:1992-1995` truncates the parsed entry list and returns the result.

Raw output observed locally with Git `2.56.0`:

```text
# branch.oid <oid>\0
# branch.head <branch>\0
1 M. N... 100644 100644 100644 <hH> <hI> ordinary.txt\0
2 R. N... 100644 100644 100644 <hH> <hI> R100 new name.txt\0old name.txt\0
u UU N... 100644 100644 100644 100644 <h1> <h2> <h3> unmerged.txt\0
? untracked space.txt\0
! ignored space.txt\0
```

The path is part of the same NUL record for `1`, `2`, `u`, `?`, and `!`; only the rename/copy original path is a separate following NUL field. Spaces, tabs, newlines, quotes, backslashes, leading spaces, and non-ASCII bytes can all occur in paths. NUL is the only delimiter.

An actual `get_status()` call against a fixture produced entries with values such as a full `2 ...` record header as `path`, an untracked path containing an embedded newline plus the next record, and an empty path. Entries were also skipped due to the incorrect `i` increments.

### 2.2 Submodules

- `GIT_SAFETY_C` is defined at `ai_platform/git_service.py:23-40`; `submodule.recurse=false` is set only for Git execution recursion at line 39.
- `ai_platform/git_service.py:1902` passes `--ignore-submodules=all`, which hides dirty, missing, and symlinked submodule working trees.
- With `--ignore-submodules=none`, a dirty submodule is reported as:

  ```text
  1 .M S.M. 160000 160000 160000 <hH> <hI> sub\0
  ```

- A missing submodule working tree is reported as:

  ```text
  1 .D S... 160000 160000 000000 <hH> <hI> sub\0
  ```

- A symlinked submodule makes status fail with an error like `expected submodule path 'sub' not to be a symbolic link`; `--ignore-submodules=all` suppresses that error and reports a clean state.
- `--ignore-submodules=dirty` does not fail on the symlink, but reports a type change instead of the submodule state. It is not a fail-closed policy.
- A deinitialized empty submodule may not appear as an entry. A removed working tree is reported as deleted.
- Top-level status does not recurse into nested submodules. Nested dirty state is invisible. An untracked nested repository is reported as an untracked directory such as `nested/`.
- `ai_platform/git_service.py:2054` defines `get_diff()`.
- `ai_platform/git_service.py:2065-2069` and `2101-2105` run numstat and full diff without pinning `--submodule=short` and without overriding submodule ignoring.
- An untrusted root config `diff.submodule=diff` plus a diff driver configured inside the submodule caused the diff driver to execute during an unpinned full diff. Adding `--submodule=short`, or the global safety config `-c diff.submodule=short`, prevented execution and emitted only submodule commit lines.
- Status porcelain v2 with `status.submoduleSummary=true` did not execute the submodule diff driver in the local experiment, but it remains appropriate to harden the global diff configuration.

### 2.3 File browser and repository boundary

- `ProjectFiles` starts at `ai_platform/files.py:160`.
- `_open_dir_tracked()` at `ai_platform/files.py:193` opens directories from the registered root with `O_DIRECTORY | O_NOFOLLOW`, rejects symlinks at `ai_platform/files.py:223-232`, and tracks directory snapshots.
- `list_directory()` at `ai_platform/files.py:272` skips the `.git` entry at `ai_platform/files.py:280`.
- `relative_parts()` at `ai_platform/security.py:181` rejects absolute paths, `.`/`..` segments, NUL, and any `.git` path component at `ai_platform/security.py:199-200`.
- A submodule or untracked nested repository is inside the registered project root, so ordinary files below it can be browsed. This does not escape the project root and does not invoke Git. Its `.git` file/directory is blocked by the existing `.git` component rule, and symlinks are rejected.
- Chosen policy: keep ordinary file browsing inside submodule worktrees because the content is still inside the registered root; do not add a new file-browser restriction. Git operations must not treat those paths as ordinary Git paths.

### 2.4 HTTP and UI

- The Git handler is `ai_platform/http_server.py:468`.
- Status is called at `ai_platform/http_server.py:482`; log at `499`; diff at `518`.
- Status returns HTTP 200 for semantic unavailable states and 503/504 for execution-level failures.
- No Git status consumer was found in `web/app.js` or `web/index.html`. This plan does not require UI changes.

### 2.5 Existing tests

- `tests/test_git.py:2240` contains `TestGitParsers`, but status assertions only check `available` at `tests/test_git.py:2249-2250`; there is no direct parser regression test.
- `tests/test_http.py:423` checks only that status returns HTTP 200, `available: true`, and an entry list.
- Existing tests do not cover record layout, exact path decoding, status characters, rename original paths, ahead/behind, non-zero status exit, symlinked submodules, removed submodules, or diff-driver execution.

## 3. Confirmed Defects and Risks

### 3.1 Confirmed defects

| ID | Location | Defect | Impact |
| --- | --- | --- | --- |
| D1 | `ai_platform/git_service.py:1915`, `1948-1990` | Status records are treated as separate NUL fields, but record paths are in the same NUL record. | Wrong or empty paths; records skipped; following records consumed. |
| D2 | `ai_platform/git_service.py:1971-1975` | Rename/copy parsing reads the wrong field and always sets `orig_path` to `None`. | Rename/copy history and path identity are lost. |
| D3 | `ai_platform/git_service.py:1954`, `1964`, `1974`, `1984` | Index/worktree statuses are hard-coded instead of parsed from `XY`. | Added, deleted, modified, copied, type-changed, and unmerged states are misreported. |
| D4 | `ai_platform/git_service.py:1941-1943` | `# branch.ab +N -M` is discarded. | `ahead` and `behind` are always zero. |
| D5 | `ai_platform/git_service.py:1991` | Unknown record types are silently skipped. | Future format changes or malformed output are hidden. |
| D6 | `ai_platform/git_service.py:1934`, `1953`, `1963`, `1973`, `1983`, `2094` | Path decoding uses UTF-8 replacement. | A different path can be returned without an error. |
| D7 | `ai_platform/git_service.py:1902` | `--ignore-submodules=all` suppresses real changes and errors. | Dirty, missing, and unsymlinked submodule state is reported as clean. |
| D8 | `ai_platform/git_service.py:1901-1910` | `get_status()` does not check the command return code. | A non-zero status command can produce empty paths and still appear available. |
| D9 | `ai_platform/git_service.py:1911-1912`, `1992-1994` | Truncated output and entry overflow are represented as successful partial results. | Callers can mistake a partial view for complete status. |
| D10 | `ai_platform/git_service.py:2054-2118` | Diff commands do not pin non-recursive short submodule output and do not check return codes. | Untrusted config can execute a submodule diff driver; failed diff can appear available. |
| D11 | `ai_platform/git_service.py:1954`, `1964`, `1974`, `1984` | `submodule` is always `False`. | Submodule entries are not identifiable even when reported. |
| D12 | `ai_platform/git_service.py:1897-1995` | No path safety, duplicate, record-shape, branch-value, or submodule-field validation exists. | Ambiguous, unsafe, or inconsistent records are accepted or silently dropped. |

### 3.2 Possible risks and recommendations

- R1: Future Git versions may add headers or record fields. The parser should reject unknown shapes rather than silently ignore them; this trades compatibility for fail-closed behavior.
- R2: Submodule recursion is not implemented. The response must explicitly signal that only the superproject view is provided.
- R3: Non-UTF-8 paths will make the whole status unavailable under the strict policy. This is intentional; retaining replacement characters would violate path fidelity.
- R4: `git ls-files --stage -z` adds one bounded index read per status/diff request. It is needed to detect clean or deinitialized gitlinks, which status alone does not report.
- R5: The current diff numstat parser has separate rename/tab issues. This plan only adds return-code checks and submodule pinning; a general diff parser rewrite is out of scope.
- R6: If the index changes between the gitlink audit and the diff command, path rejection is advisory under concurrent mutation. The first-tab audit plus `--submodule=short` still prevents child content execution.

## 4. Proposed Status Parser Contract

### 4.1 Status command

Change `ai_platform/git_service.py:1902` to use:

```text
status --porcelain=v2 -z --branch --untracked-files=all
       --ignore-submodules=none --find-renames
```

Requirements:

- Keep `runner.run()`; no direct subprocess.
- Check `res.returncode == 0` before parsing.
- Treat `res.truncated` or output at the configured maximum as a fail-closed truncated response.
- Do not parse partial output.
- Never include raw stderr in the API response.
- Preserve `classify_repo()` and its `unborn` value.

### 4.2 Record rules

Create a pure helper, for example `_parse_porcelain_v2_status(out: bytes, max_entries: int) -> dict`, with a private parse exception. The helper must not call Git.

| Record | NUL layout | Required parsing rule |
| --- | --- | --- |
| `# branch.oid <oid>` | One header record | Accept a 40- or 64-character lowercase hex OID or `(initial)`. Reject other values. |
| `# branch.head <name>` | One header record | Accept `(detached)` as detached, otherwise a non-empty strict-UTF-8 branch name. |
| `# branch.upstream <name>` | One header record | Accept a non-empty strict-UTF-8 upstream name. |
| `# branch.ab +<n> -<m>` | One header record | Parse both decimal integers into `ahead` and `behind`; reject malformed values. |
| `1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>` | One record | `split(b" ", 8)`; path is element 8 in the same record. |
| `2 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <Xscore> <path>` | Two NUL fields | `split(b" ", 9)` for the current record; current path is element 9; the next NUL field is `orig_path`. |
| `u <XY> <sub> <m1> <m2> <m3> <mW> <h1> <h2> <h3> <path>` | One record | `split(b" ", 10)`; path is element 10 in the same record. |
| `? <path>` | One record | Remove the exact `? ` prefix; path is the remainder in the same record. |
| `! <path>` | One record | Remove the exact `! ` prefix; path is the remainder in the same record; set `ignored: true`. |

Header and record order remains Git's order. Preserve the first empty element after a trailing final NUL only; any other empty record is malformed.

### 4.3 Entry fields and statuses

Keep existing fields and add additive fields:

```json
{
  "path": "string",
  "orig_path": "string or null",
  "index_status": "single character",
  "worktree_status": "single character",
  "untracked": false,
  "ignored": false,
  "unmerged": false,
  "submodule": false,
  "submodule_state": "S.M. or null"
}
```

Rules:

- `index_status` is `XY[0]`; `worktree_status` is `XY[1]` for `1`, `2`, and `u`.
- `?` sets both statuses to `?` and `untracked: true`.
- `!` sets both statuses to `!` and `ignored: true`.
- `u` sets `unmerged: true`.
- `2` sets `orig_path` from the following NUL field. The record score must start with `R` or `C` and match the `X` status.
- `submodule` is true when the `sub` field starts with `S` or any of `mH`, `mI`, or `mW` is mode `160000`.
- If the `sub` field starts with `S` but no mode is `160000`, fail closed as inconsistent.
- `submodule_state` preserves the four-character `sub` field for records that contain it; otherwise `null`.
- Branch header values and entry paths are decoded with strict UTF-8.
- Paths are preserved byte-for-byte otherwise: no trimming, case folding, quote removal, backslash conversion, or Unicode normalization.
- A path must be non-empty, must not be absolute, and must not contain `.` or `..` segments. A single trailing slash is allowed only for `?` and `!` directory paths.
- Duplicate paths in one status response are malformed; status paths identify entries.

### 4.4 Bounds

- Parse all complete records within the configured output maximum before enforcing `max_git_status_entries`.
- If the output is truncated, output equals the maximum, or parsed entries exceed the configured maximum, return a fail-closed unavailable result. Do not return a partial entry list.
- The old `unsupported_path_count` field remains for compatibility, but a successful response always reports `0`; no path is silently skipped.
- `truncated` remains `false` on successful responses. Failed-closed truncation uses the stable reason below rather than partial data.

### 4.5 Failure behavior

Return HTTP 200 with `available: false` for semantic failures, matching the existing status contract. Use these stable reasons:

| Condition | Reason |
| --- | --- |
| Status command exit code is non-zero | `git_status_failed` |
| Output or entry count exceeds limits | `git_status_truncated` |
| Path or branch text is not valid strict UTF-8 | `unsupported_path_encoding` |
| Unknown, malformed, inconsistent, duplicate, or unsafe record/path | `malformed_git_status` |
| Gitlink audit command fails or is truncated | `submodule_check_failed` |

Do not return any branch values, paths, stderr, or partial entries for these failures. Preserve existing 503/504 handling for execution failures and timeouts.

## 5. Submodule Safety Policy

### 5.1 Chosen policy

Use top-level opaque reporting with no recursion. Never initialize, update, clone, or recursively inspect submodules. Report enough information for clients to avoid treating a submodule as unsupported content.

### 5.2 Status

- Use `--ignore-submodules=none` so dirty, missing, and type-changed submodules are reported or produce a Git error.
- After a successful status command, run a bounded `ls-files --stage -z` audit through `runner.run()`.
- Parse the audit by splitting each NUL record on the first tab only. The path may contain tabs.
- A mode of `160000` identifies a gitlink. Decode gitlink paths strictly.
- Set top-level `has_submodules: true` when any gitlink exists, including clean, deinitialized, and removed submodules that status may not list.
- Set top-level `submodule_recursion_supported: false` always.
- Submodule entries from status carry `submodule: true` and the preserved `submodule_state`.
- A symlinked submodule that makes Git fail must return `available: false`, `reason: "git_status_failed"`, never a clean result.
- Nested submodules remain unsupported. The top-level `has_submodules` signal and `submodule_recursion_supported: false` prohibit claiming a fully recursive clean state.

### 5.3 Diff

- Add `--ignore-submodules=none` and `--submodule=short` to both the numstat and full-diff commands in `get_diff()`.
- Also add `-c diff.submodule=short` to `GIT_SAFETY_C` as defense in depth so a future diff call cannot inherit `diff.submodule=diff` from untrusted config.
- Keep `--no-ext-diff`, `--no-textconv`, and `--no-color`.
- Run the gitlink audit before path-specific diff execution.
- If the requested path equals a gitlink path, allow the top-level submodule diff summary.
- If the requested path is below a gitlink path, reject with `AppError(400, "submodule_unsupported", ...)` before running Git.
- Mark numstat and text entries whose path is a gitlink with `submodule: true`.
- Check both diff return codes. A non-zero exit returns `available: false`, `reason: "git_diff_failed"`, with no partial files or text.
- Do not recurse into submodules for diff, even when the root config requests it.
- Do not attempt to validate submodule configuration; the chosen flags make it irrelevant to this operation.

### 5.4 File browser

- No file-browser API change is required.
- Ordinary files below a submodule are inside the registered root and remain browsable.
- Existing `.git` component blocking and `O_NOFOLLOW` symlink rejection remain mandatory.
- File browsing must not invoke Git or inspect submodule configuration.
- Add regression coverage confirming that `sub/.git/...` remains blocked and that a symlinked submodule path is rejected or treated as a non-directory by existing rules.

### 5.5 Alternatives considered

- Keep `--ignore-submodules=all`: rejected because it hides real changes and suppresses the symlinked-submodule error.
- Use `--ignore-submodules=dirty`: rejected because it still suppresses dirty and untracked submodule state and reports symlinks as type changes.
- Report clean submodules using status output alone: rejected because clean and deinitialized gitlinks may not appear.
- Recursively report submodules: rejected as out of scope and unsafe because nested repositories and submodule config would expand the trust boundary.
- Reject every repository containing a submodule: safest but unnecessarily unavailable; opaque top-level reporting provides useful information without recursion.

## 6. Implementation Changes

| File/function | Planned change |
| --- | --- |
| `ai_platform/git_service.py:23-40` | Add `diff.submodule=short` to `GIT_SAFETY_C`; optionally add `status.submoduleSummary=false` defense in depth. |
| `ai_platform/git_service.py:1897-1995` | Replace inline parser with a call to a pure strict parser; add return-code, truncation, path, and failure handling; use `--ignore-submodules=none`. |
| New private helpers near `get_status()` | Add `_parse_porcelain_v2_status()`, strict path decoding/validation, status-field validation, and a private parse exception. |
| New private gitlink helper | Add bounded `_list_gitlink_paths(runner, project_root, config)` using `ls-files --stage -z`, first-tab split, strict gitlink path decoding, and return-code/truncation checks. |
| `ai_platform/git_service.py:2054-2120` | Pin diff submodule flags, reuse gitlink audit, reject paths below gitlinks, mark submodule files, and check both return codes. |
| `ai_platform/files.py:193-232`, `272-318` | No behavior change; verify existing `.git` and symlink protections continue to hold. |
| `tests/test_git.py` | Add synthetic parser tests, real Git status tests, submodule tests, diff-driver tests, and command-flag assertions. |
| `tests/test_http.py` | Add exact status response and submodule path rejection coverage. |
| `web/app.js`, `web/index.html` | No changes; no Git status consumer found. |

Implementation must not introduce direct subprocess calls outside the supervised Git runner, must not add recursion, and must not alter the Part 1 supervisor or Part 2 identity/config gate behavior.

## 7. Regression Test Plan

### 7.1 Synthetic parser tests

Add a unit-test class that calls the pure parser with byte strings and no Git process. Cover:

- Clean branch headers with SHA-1 and SHA-256 OIDs.
- Unborn `(initial)` and detached `(detached)` heads.
- Branch ahead/behind values, including zero and large values.
- Ordinary `1` records for `.M`, `M.`, `MM`, `A.`, `D.`, and type changes.
- Ordinary path with spaces, tabs, newlines, quotes, backslashes, leading/trailing spaces, `?` prefix, `!` prefix, `1 ` prefix, and non-ASCII UTF-8.
- Unmerged `u` records, including `UU`, `AA`, `DU`, `UD`, and all three object IDs.
- Untracked `?` and ignored `!` records, including paths that begin with a space.
- Rename `2` records: current path in the same record and original path in the next NUL field.
- Copy `2 C` records with scores, preserving both paths.
- Consecutive records proving the parser does not consume the next record.
- Unknown record type, unknown branch header, duplicate branch header, missing field, missing rename original path, empty path, duplicate path, and trailing record without NUL.
- Invalid UTF-8 branch/path, absolute path, `.`/`..` component, and path with NUL inside (constructed malformed output).
- Submodule mode/sub-field consistency and `submodule_state` preservation.
- Entry-count overflow and output-truncation failures return no entries.
- `unsupported_path_count` remains `0` on success.

### 7.2 Real Git status integration tests

Use `TempGitRepo` and local Git only; no network.

- Clean repository returns branch/head data and no entries.
- Ordinary modified, staged, untracked, and deleted files return exact paths and `XY` values.
- Untracked path containing spaces, tabs, newline, and Unicode round-trips exactly.
- Rename returns `orig_path` and current path correctly.
- Unmerged conflict returns `unmerged: true` and exact statuses.
- Branch ahead/behind is parsed when an upstream is configured locally.
- Non-zero status exit is surfaced as `git_status_failed`, not an empty clean status.
- Status output over the limit returns `git_status_truncated`, not a partial list.
- Any non-UTF-8 status path returns `unsupported_path_encoding`, not replacement text.

### 7.3 Submodule security tests

Set up local child repositories with `protocol.file.allow=always` only during fixture creation.

- Clean initialized submodule yields `has_submodules: true`, `submodule_recursion_supported: false`, and no false clean claim for nested state.
- Dirty submodule yields an entry with `submodule: true`, correct `XY`, and `submodule_state`.
- Removed submodule working tree yields a deleted gitlink entry with mode `000000`.
- Deinitialized/empty submodule still sets `has_submodules: true`.
- Symlinked submodule with `--ignore-submodules=none` returns `available: false` rather than clean; on Git versions that report instead of fail, require an explicit submodule/type-change entry.
- Nested submodule dirty state is not reported as a nested entry; the top-level response still signals submodules are present and recursion is unsupported.
- Diff of a dirty submodule does not execute a child `diff.external` driver, even when root config has `diff.submodule=diff`; assert the marker file is absent.
- Diff output for a submodule contains only short submodule commit lines and no child file content.
- Path-specific diff below a gitlink is rejected with `submodule_unsupported` before Git runs.
- Exact gitlink path diff remains allowed and is marked as a submodule.
- Failed diff commands return `git_diff_failed`, not an empty successful diff.

### 7.4 File and HTTP tests

- `sub/.git/config` remains blocked with `git_internals_blocked`.
- A symlink inside a submodule path remains rejected.
- Ordinary `sub/file.txt` remains readable under the chosen file-browser policy.
- HTTP status returns exact entries for an ordinary modified and untracked file.
- HTTP status for a dirty submodule includes `has_submodules`, `submodule_recursion_supported: false`, and the submodule entry.
- HTTP diff under a gitlink returns HTTP 400 with `submodule_unsupported`.
- Existing 200/503/504 status behavior remains unchanged for semantic and execution failures.

### 7.5 Command-flag tests

Use a recording runner or an existing command-capture pattern to assert:

- Status includes `--ignore-submodules=none` and does not include `--ignore-submodules=all`.
- Diff includes `--submodule=short` and `--ignore-submodules=none` on both invocations.
- Global safety arguments include `-c diff.submodule=short`.
- No new unsupervised Git command path is introduced.

## 8. Compatibility and Migration

- Status remains HTTP 200 with `available: false` for semantic unavailable states.
- New status fields are additive: `ignored`, `submodule_state`, `has_submodules`, and `submodule_recursion_supported`.
- `unsupported_path_count` remains present but is always `0` on success because the parser no longer skips paths.
- Successful status no longer returns partial entries on output truncation or entry overflow. Consumers must treat `available: false` as authoritative and must not expect `entries`.
- Status now reports submodule changes that were previously hidden. A repository with a dirty, missing, or symlinked submodule may become unavailable or gain entries.
- Non-UTF-8 status paths now fail closed instead of returning replacement text. This is a deliberate compatibility tradeoff.
- Diff for submodules now uses short commit summaries instead of possibly recursive child content. Diff command failures now return `available: false` instead of a potentially empty successful diff.
- Ordinary file browsing remains compatible. `.git` internals and symlinks remain blocked.
- No UI migration is required because no current UI consumes Git status/diff.

## 9. Non-Goals

- Recursive submodule status, diff, log, initialization, update, clone, or checkout.
- Reporting nested submodule state inside child repositories.
- A general rewrite of the diff numstat parser or rename parsing.
- Changing file versions, editor behavior, project registration, Part 1 supervisor behavior, or Part 2 executable/config identity validation.
- Adding UI for Git status or submodules.
- Supporting non-UTF-8 paths with lossy replacement.
- Changing Git executable discovery, environment construction, timeout, output caps, or supervision.
- Changing copy/rename detection flags beyond strict parsing of `2` records.

## 10. Residual Risks

- Nested submodule state is not inspected. The API explicitly reports `submodule_recursion_supported: false`, but clients must honor it.
- Status and diff are snapshots. A same-user process can mutate the index or replace a submodule between audit and operation. The flags still prevent recursive content execution, but path rejection is not an atomic security boundary.
- Symlinked-submodule behavior is Git-version dependent; the policy is to fail closed whenever Git exits non-zero, and to report a type change if Git succeeds.
- Strict UTF-8 may reject repositories that Git itself can handle. The plan chooses path fidelity over availability.
- `git ls-files --stage -z` adds latency and output volume. It must reuse the configured output cap and fail closed rather than return partial gitlink data.
- The global `-c diff.submodule=short` hardens all current and future diff calls, but other unexamined Git subcommands could still consult untrusted submodule configuration. This plan does not claim total submodule sandboxing.
- Existing `.git/config` validation remains the approved Part 2 boundary. This plan does not add validation of submodule config because recursive operations are disabled.
- The file browser intentionally allows ordinary content inside registered-root subdirectories. It does not provide a repository-level isolation boundary beyond the existing `.git` and symlink protections.

## 11. Verification

Run after implementation:

```bash
python -m unittest tests.test_git -v
python -m unittest tests.test_http -v
python -m unittest discover -s tests -t . -v
python -m compileall -q ai_platform tests
git diff --check
```

Expected results:

- All focused status/submodule tests pass.
- All previously existing Git and HTTP tests pass without weakened assertions.
- The full test suite passes with no failures; total test count increases because new parser and submodule cases are added.
- `compileall` exits 0.
- `git diff --check` reports no whitespace errors.
- A manual local submodule fixture with an executable child `diff.external` produces no marker file during status or diff.

The audit itself did not run the repository test suite; these commands are required before implementation sign-off.

## 12. Requirements Not Weakened

- All Git commands continue through `GitRunner.run()` and the existing supervised execution path.
- Part 1 supervisor reaping, timeout, output limits, and cleanup behavior remain unchanged.
- Part 2 executable identity, parent-directory identity, config rejection, and fallback elimination remain unchanged.
- No direct `subprocess`, shell, or environment escape is introduced.
- `--no-ext-diff`, `--no-textconv`, `--no-color`, `submodule.recurse=false`, and all existing safety config remain in effect.
- Output limits, timeout handling, strict JSON responses, and stable error reasons remain enforced.
- The parser fails closed instead of silently omitting or altering paths.
- Submodule operations remain non-recursive, and diff cannot execute child diff drivers.
- File browsing retains root containment, `.git` blocking, `O_NOFOLLOW`, and directory snapshot checks.
- Existing tests are not weakened, skipped, or rewritten to accept incorrect behavior.
