## 1. Save consistency — ISSUE

- **§4.4 step 3** only specifies secure temp-file creation inside the `resolution: "overwrite"` branch. A normal successful save where the initial hash matches `base_sha256` still needs the same temp-file path, but that is not stated. **Correction:** make secure same-directory temp creation unconditional after the conflict decision, or add an explicit non-conflict write step.
- **§11 “Safe save”** requires `O_CREAT | O_EXCL | O_NOFOLLOW`, `fsync`, directory `fsync`, and `os.replace`; **§4.4 steps 3–5**, **§7.1**, and **§8 Stage 2** do not require `fsync`, directory `fsync`, or `O_NOFOLLOW` for the temp file. **Correction:** add these requirements consistently or remove them from §11.
- **§4.4 step 4** returns `409 file_conflict` when target identity changes, but **§4.8** defines `409 file_identity_changed` for “ownership/mode/path identity.” **Correction:** map hash changes to `file_conflict` and identity/ownership/mode/path substitution to `file_identity_changed`, or redefine the table.
- **§4.4 step 5** says to verify the “resulting” identity after replacement, while step 1 captured the old target identity. **§7.1** requires simulated identity-mismatch verification failure, but **§11** only says “post-write hash verification.” **Correction:** define verification against the temp file’s captured new identity/path plus hash, size, mode, and ownership, and align §11.

## 2. Same-user filesystem race — PASS

- **§4.4 step 8**, **§6.10 B5**, **§7.1**, and **§11** consistently state that there is no portable atomic compare-and-swap and that a hostile same-user process cannot be perfectly excluded. No section promises impossible atomic CAS behavior.

## 3. Git streaming, timeouts, and process groups — ISSUE

- **§6.2** correctly requires bounded streaming, no unbounded `communicate()`/`read()`, `start_new_session=True`, `killpg`, and reaping on timeout/output-cap. **§4.9** defines the limits.
- **§4.5** says output-limit failure returns `413 git_output_too_large`, but **§6.6** and **§6.7** say status/log output-cap conditions set `truncated: true`. **Correction:** choose one contract per endpoint—output cap is either a 413 failure or a successful truncated response—and align §4.5, §6.6, §6.7, §7.2, and §11.
- **§7.2** only says timeout/output-cap tests use a fake executable; it does not explicitly require proving that a spawned child/grandchild is killed and reaped, or that the reader stops at the cap before unbounded buffering/parsing. **Correction:** add those assertions to §7.2/§7.3.

## 4. Git isolation, eligibility, markers, and safety failures — ISSUE

- **§6.3 step 2** requires a standard `.git` directory before the bare-repository check in step 5. A bare repository normally has no `.git` directory, so it may be classified as `not_repository`/`unsupported_repository_layout` before step 5, contradicting **§4.5** and **§7.2**, which expect `bare_repository`. **Correction:** define detection order and explicit mappings for missing `.git`, bare repositories, and non-repositories.
- **§6.5** runs status with `--ignore-submodules=none`, while **§7.2** asserts submodule/gitlink entries are reported “without reading submodule internals.” **Correction:** use and document a safely bounded submodule policy, or explicitly require and validate the submodule access.
- **§7.3** lists a narrower controlled Git environment than **§6.2**; for example, it omits `GIT_CONFIG_SYSTEM=/dev/null`, pager variables, optional-lock controls, and related isolation. **Correction:** align the test helper environment with production isolation.
- **§6.9** requires mechanical mtime and temporary-file cleanup comparisons, but **§7.2** only requires worktree hashes and no temp-cleanup assertion; **§7.3** also omits mtime/temp snapshots. **Correction:** add those checks to §7.2/§7.3.
- Safety-failure behavior is broadly consistent, but **§6.10 B1**, **§8 Stage 6**, and **§11** allow “disable endpoints,” “stop exposure,” or `available: false` without one defined response. **Correction:** standardize the response when marker tests fail.

## 5. M1 preservation and exact adaptation — ISSUE

- M1 security preservation is consistent across **§2, §8 Stage 9, §9.1, and §11**.
- The adaptation bookkeeping is not: **§1.2** permits only adaptations “strictly required by the new save endpoint”; **§2.2** and **§7.4** describe “one” adaptation; **§8 Stage 3/Stage 9** and **§11** use the singular, but **§9.4** requires two edits: replacing the `PUT file` probe and renaming `test_file_limits_and_read_only_routes`. The rename is not required by the save endpoint. **Correction:** either drop the rename or consistently authorize a single two-part `test_http.py` adaptation and update §1.2, §2.2, §7.4, §8, and §11.

## 6. Scope exclusions — PASS

- **§1.3**, **§3.3**, **§6.1–6.2**, **§10**, **§11**, and **§12** consistently forbid checkpoint/restore, schema changes, Git writes, terminal execution, and AI execution. No section authorizes those features or placeholder handlers.

## 7. Acceptance commands, file map, tests, and checklist — ISSUE

- Acceptance commands themselves agree across **§7.6**, **§8 Stage 9**, and **§11**: `test_editor`, `test_git`, M1 suites, `compileall`, and discovery.
- The file map and final checklist are not fully aligned with the test plan because §11 requires mechanisms and evidence not required by tests: fsync/directory fsync/`O_NOFOLLOW` (§11 vs §7.1), complete process-group reaping (§11 vs §7.2), and mtime/temp-cleanup non-mutation evidence (§6.9 vs §7.2/§7.3). **Correction:** propagate the corrections from areas 1, 3, and 4 into the corresponding test requirements and final checklist.

No files were modified and no destructive commands were run. No impossible-atomicity or scope-authorization blocker was found, but areas 1, 3, 4, 5, and 7 require correction before this plan can be treated as internally consistent.