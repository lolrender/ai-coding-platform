## 12. Mandatory Pre-Implementation Resolutions

This section must be satisfied before any M2 code changes begin. Each resolution below is concrete, testable, and enforced by gate conditions.

### 12.1 Git external execution: controlled environment and safe invocation policy

**Objective:** Prevent unintended execution of external programs (clean/smudge filters, diff/textconv drivers, hooks, fsmonitor, pagers, signing helpers, external config, etc.) from repository configuration or global/user Git config.

**Controlled environment (apply to all Git subprocesses):**
- **Invocation:** Use `subprocess.run([...args], shell=False, cwd=project_root_or_controlled)` with argument lists only; no string concatenation/interpolation.
- **Env:** Set `LC_ALL=C`, `GIT_TERMINAL_PROMPT=0`, `GIT_PAGER=cat` (or `core.pager=cat`), `GIT_OPTIONAL_LOCKS=0`. Prefer `env` to override over inheriting: unset or neutralize variables that influence hooks/exec where possible (`GIT_DIR`, `GIT_WORK_TREE` only when explicitly set to controlled temp paths). 
- **Config isolation:** Use `-c core.hooksPath=/dev/null` and `-c core.fsmonitor=false` where supported; set `-c diff.external=` / `-c diff.noprefix=false` not sufficient alone - explicitly block drivers. Prefer `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null` (or pass `-c` overrides for every relevant key). Treat inherited user/system/global config as hostile.
- **Hooks/refs:** Never rely on `git add` for snapshot construction (see 12.2). If any ref update is ever used, do it with controlled env and no hook execution (hooks disabled). Never call `git commit` in a way that runs commit-msg/pre-commit etc. - use `git commit-tree` with synthetic author/committer from env-only values.
- **Locking/side effects:** `GIT_OPTIONAL_LOCKS=0` to avoid index refreshes where possible; operations must not mutate index/HEAD/branch/ordinary refs.

**Per-command policy (definitive):**
| Command | Purpose in plan | Safety requirements | Marker-file test required? |
| --- | --- | --- | --- |
| `git rev-parse` | root/detection | read-only, no shell, controlled env/config | no external exec test if flags fixed; still use controlled env |
| `git ls-files -z` | verification/index fingerprint | read-only, disable external diff/textconv if any path shows diff; use controlled env | verify no filters run (marker test via fixture) |
| `git hash-object -w --stdin` | blob creation (raw bytes) | read raw bytes ourselves (no clean/smudge), controlled env, no staging/index mutation | **Yes** - with clean/smudge filters installed, marker must not be created |
| `git mktree` | tree construction | explicit input, controlled env | **Yes** - ensure no drivers invoked |
| `git commit-tree` | commit creation | synthetic env identity, hooks disabled via env/config, controlled env | **Yes** - pre/post-commit hooks configured must not run |
| `git update-ref` | hidden ref update only | controlled env, never update HEAD/ordinary branches; hidden refs only (`refs/ai-platform/checkpoints/...`) | **Yes** - update-ref must not trigger hooks |
| `git cat-file -p`/`-s` | read blob for restore | read-only, controlled env, disable external behavior | **Yes** - ensure no diff drivers run |
| `git status` (porcelain v2 `-z`) | UI status | read-only but can be influenced by config; must disable external diff/textconv/fsmonitor; use bounded output | **Yes** - external diff driver must not produce marker files |
| `git log` (`--format` fixed) | bounded history | read-only, controlled env | No special marker test beyond controlled env; bounded |
| `git diff` | bounded unified diff | read-only; **must** disable external diff drivers/textconv (`-c diff.external= -c diff.textconv= --no-ext-diff` where applicable) or equivalent; enforce byte/file limits | **Yes** - external diff driver must not run |

**Rule:** *No command is declared safe without (a) a written defensible reason (raw bytes + explicit tree construction + env/config isolation), (b) enforcement in code (arg list, env, timeouts, limits), and (c) passing the corresponding marker-file test listed above.* 

**If this cannot be established for a given environment/repo config:** Checkpoint creation and any Git operations that could trigger external execution must be **blocked** for that repo/config, and the implementation must fall back to the reduced scope in §12.5. Do **not** rely on `git add` as a safety net.

### 12.2 Enumeration and fidelity: ignored paths, symlinks/special files, revalidation

**Ignored path determination (safe):**
- Determine ignored paths via filesystem rules and explicit `.gitignore` semantics only when verifiably safe and not triggering external helpers. **Do not** rely on `git check-ignore` if it can be influenced by config/drivers in unsafe ways without controls; prefer internal ignore logic that matches the needed semantics or use `git check-ignore` only with fully controlled env/config and bounded behavior. The source of truth must be explicit and tested.
- Always disclose `skipped_ignored` in checkpoint manifest and UI.

**Symlinks and special files:**
- `os.path.islink()` / `os.lstat()` must be used (no following). Symlinks are **unsupported** - record in `unsupported_paths[]` with reason, do not dereference.
- Reject gitlinks/submodules (mode `160000`), device files, sockets, FIFOs, and any non-regular/non-regular-file cases. 
- Paths with encoding issues (cannot be represented/validated safely) -> unsupported.
- Never create/restore through symlinks. Path validation must use `realpath` only within project root checks but must detect and reject symlink components where traversal could occur.

**Revalidation during enumeration/snapshotting:**
- Before reading each file for hashing/blob creation: re-stat (or verify) type/size; if changed between enumeration and read -> treat as **unstable**. 
- If enumeration discovers files that disappear/change in ways that make snapshot inconsistent, the checkpoint **must not** be marked complete. Mark as `incomplete`, list reasons in manifest (`unsupported_paths[]`, `skipped_ignored[]`, instability notes), and **block restore** of incomplete checkpoints.
- **Never label an incomplete checkpoint complete.** UI must show "INCOMPLETE" with explicit disclosure.

### 12.3 Restore conflicts: exact base/index/worktree comparisons and refusal policy

**Comparisons (per delta path):**
For each path in restore delta (target differs from base), compare:
1. `base_state` (from checkpoint: blob/mode or absent)
2. `target_state` (from checkpoint target tree/blob/mode or absent for delete)
3. `index_state` (current index entry at path: sha/mode/stage or absent). Fingerprint index.
4. `worktree_state` (current working tree: exists, islink/special, sha256 of raw bytes or absent)

**Classification rules:**
| Case | Result | Action |
| --- | --- | --- |
| Clean vs base and index matches base and worktree matches target/base as appropriate | **Clean** | Apply if approved |
| Index differs from base (staged changes exist) | **Conflict (staged)** | Index **preserved**; must show consequence in preview/result. Requires explicit per-path `overwrite_conflicts` opt-in. |
| Worktree differs from target and differs from base (unstaged modification not matching checkpoint) | **Conflict (unstaged)** | Requires explicit per-path opt-in. |
| Target is create/add but untracked file exists at path | **Conflict (untracked collision)** | Explicit per-path opt-in required. |
| Target deletes path but worktree/index modified/replaced from base state | **Conflict (deletion)** | Revalidate expected hash before deletion; explicit per-path opt-in required. |
| Path is symlink/gitlink/special/unsupported | **Not restorable** | Exclude, report in preview/result; never restore. |
| Unmerged index entries exist anywhere | **Block entire restore** | Refuse until resolved. |
| Binary changes | **Listed** | Treat as conflict unless explicitly opted in (no free raw diff assumed). |
| Path outside project root / traversal / symlink swap detected | **Refuse** | Block that operation. |

**Policy:** General "restore all" cannot authorize conflicts. **Restore must refuse rather than guess** if classification is ambiguous or cannot be verified safely. The index is **never** touched.

### 12.4 Approval and partial failures: revalidation, reporting, recovery

**Revalidation points:**
- **Before preview execution:** Compute fresh index fingerprint, HEAD, affected paths.
- **Before each path operation during restore:** Immediately revalidate path identity (type, not symlink), expected content hash matches preview expectation, and target location safe. For deletions, revalidate expected hash before unlink.
- **Immediately before restore begins (execution):** Recompute HEAD/index/affected hashes/selected set/preview diff hash/checkpoint validity; reject if changed -> require new preview+approval.
- **After each write/delete:** Verify resulting content/hash and report outcome.

**Preview token (binding/enforcement):**
- Crypto-secure random (>= 128 bits). 
- Bound to: `project_id`, `checkpoint_id`, `head_sha`, `index_fingerprint` (e.g. hash of `git ls-files --stage -z` output), `affected_path_fingerprints[]` (per path expected state), `selected_paths[]` (sorted), `preview_diff_hash` (hash of serialized preview), expiry timestamp.
- `restore_preview_ttl_seconds = 300`, one-time use, stored server-side with invalidation on use/expiry/state change.
- Any binding mismatch -> `restore_preview_stale`/`restore_preview_expired`; require new preview.

**Partial failures & recovery:**
1. **Pre-restore checkpoint FIRST:** Create pre-restore checkpoint of current supported working-tree bytes before any writes. If creation fails -> **refuse restore before writes**. (Does not recover index/staged distinction - must be disclosed.)
2. **Serialization:** Per-project serialization of restore operations.
3. **Per-path outcomes:** Track `applied|skipped_conflict|failed|unsupported` with reasons and hashes.
4. **On partial failure:** Stop or continue only as per approved plan but **always retain pre-restore checkpoint**. Return `restore_partial_failure` with detailed per-path report including recovery instructions (pre-restore checkpoint id/ref).
5. **No silent corruption:** On verification failure after write/delete -> treat as failure, report, retain recovery point.

### 12.5 Tests for each resolved behavior + gate

**Tests (required):**
- **Git external exec:** marker files for clean/smudge filters, external diff driver/textconv, fsmonitor, pre-commit/pre-push hooks - all must remain absent during checkpoint/status/diff operations with controlled env/config.
- **Enumeration/fidelity:** raw bytes identical before/after (binary + mixed newlines), ignored excluded/disclosed, symlink/gitlink/special reported unsupported, unborn repo, incomplete checkpoint marked and restore blocked.
- **Restore conflicts:** full matrix (add/mod/del/staged/unstaged/untracked/binary), unrelated files survive, index unchanged, unmerged index blocks, conflicts need per-path opt-in, general "restore all" cannot authorize conflicts.
- **Approval/revalidation/partial:** token expiry/replay/state change invalidation, revalidation before each path and before start, pre-restore created before writes, partial failure reports with pre-restore retained, oversized diff refused (not truncated).
- **M1 preservation:** all M1 tests pass with only the three narrowly documented adaptations in §8.1.

**Gate (explicit):**
**May proceed (only if all above satisfied):**
- Vendoring CodeMirror 5.65.21 with verified hashes/manifest/offline-only
- Safe file save/stat with atomic write/hash/conflict (no index mutation)
- Bounded Git status/log/diff with safe invocation, root policy, marker tests passing
- Raw-byte checkpoint creation (blob+tree, no `git add` to real index) with completeness tracking and marker tests passing
- Delta-only restore with preview token, per-path conflicts, revalidation, pre-restore checkpoint, partial failure handling

**Remain blocked (until evidence provided):**
- Any use of `git add` for snapshot construction
- Trusting inherited Git config without isolation/controls
- Treating incomplete checkpoints as complete/restorable
- Silent diff truncation during preview/restore approval
- Restoring through symlinks or touching index/HEAD/ordinary refs
- Claims of "safe" external execution without passing marker-file tests

**Exact evidence required to unblock:**
1. **Git safety evidence:** Test logs showing marker files not created for clean/smudge/diff/fsmonitor/hooks across representative repo configs; code references showing arg lists, controlled env, hook/config isolation, no shell interpolation.
2. **Fidelity evidence:** Checkpoint manifest samples showing `unsupported_paths[]`, `skipped_ignored[]`, `incomplete` flag behavior; test proving incomplete checkpoints are blocked from restore.
3. **Restore safety evidence:** Preview token binding tests (replay/expiry/state change), execution-time revalidation logs, index fingerprints unchanged (`git ls-files --stage -z` before/after), per-path conflict matrix passing.
4. **Filesystem safety evidence:** TOCTOU revalidation tests, atomic write verification, symlink/traversal rejection tests, partial failure retaining pre-restore checkpoint.
5. **Regression evidence:** M1 test suite passing with only documented adaptations.

**No implementation may begin until §12 is reviewed and all gate conditions are satisfiable with the above evidence.** If evidence cannot be produced, use the reduced scope: drop checkpoints/restore entirely (or read-only listing only), keep only editor + safe save + read-only bounded Git status/log/diff with no snapshot/restore. Never promise guarantees not testable.
