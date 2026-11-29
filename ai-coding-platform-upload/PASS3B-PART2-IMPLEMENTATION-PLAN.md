# Pass 3B Part 2 Implementation Plan: Git Execution Safety

Status: planning only. No source, test, configuration, or existing documentation changes are authorized by this plan.
Date: 2026-11-05
Target: `/home/jaden/Projects/ai-coding-platform`

## 1. Findings and security impact

### 1.1 Unscanned worktree configuration

`classify_repo()` scans only `.git/config`. Git can load a second repository-local configuration file, `.git/config.worktree`, when `extensions.worktreeConfig` is truthy. The current scan command:

```text
git config --file .git/config --no-includes --null --list
```

does not list keys from `.git/config.worktree`, and `is_prohibited_config_key()` does not reject `extensions.worktreeConfig`.

Observed behavior on Git 2.56.0:

- With `extensions.worktreeConfig=true`, a key such as `filter.inj.clean` placed in `.git/config.worktree` is returned by `git config filter.inj.clean`.
- Disabling the extension makes that value disappear.
- `.git/config` alone continues to appear clean to the existing scanner.

Security impact: a repository can place prohibited keys in `.git/config.worktree` even though `.git/config` passes the scan. The command-line `GIT_SAFETY_C` overrides cover some settings but not every repository-local setting. This is a configuration-integrity bypass, not only a parser omission.

### 1.2 Config file identity and ownership

`classify_repo()` currently uses `config_file.is_file()`, which follows symlinks. Git also accepts a symlinked or hardlinked `.git/config`.

Observed behavior:

- A `.git/config` symlink to a file outside `.git` is followed and accepted by Git.
- A hardlink to `.git/config` is accepted by Git.
- The existing check does not reject symlinks, hardlinks, non-regular files, foreign ownership, or group/other-writable config files.

Security impact: the scanned config path may not be the single, ordinary repository-local file expected by the safety model. A different user could replace or redirect the config; a same-user process can also race the path or content.

Descriptor validation and pathname validation are not the same. An `O_NOFOLLOW` descriptor can prove what the validator opened at one instant, but the config scan asks Git to reopen the pathname. Git may therefore read a different file if the pathname is replaced after descriptor validation. A post-scan `lstat` can detect some substitutions but cannot prove Git read the validated descriptor, and it cannot close the race after the final check.

There is no standard `GIT_CONFIG_LOCAL` environment override for this path. A complete fix would require descriptor inheritance or an equivalent execution binding that the existing supervisor architecture does not provide. This plan therefore uses implementable pathname/descriptor checks plus explicit residual-race documentation and fail-closed handling when a change is observed. It must not claim atomic identity protection, weaken the approved supervisor, or invent a new production configuration path.

### 1.3 Nested repositories and parent configuration

When the project root has no `.git` entry, Git probes discover the nearest parent repository and load that repository's local configuration. The current classification order therefore runs candidate Git probes before validating the parent configuration. A registered project directory nested inside another repository can reach Git commands with an unscanned parent config.

Parent discovery should use a no-follow filesystem walk of the canonical project root's ancestors rather than a Git probe. The nearest `.git` marker identifies the candidate repository to validate before any Git command runs from that project. For a normal nested project, validation succeeds and the existing top-level comparison still returns `not_repository_root` because the project root is not the repository root.

The existing architecture cannot safely validate `.git` files, `.git` symlinks, separate gitdirs, linked worktrees, or submodule gitdir links. If the nearest ancestor marker is not an ordinary `.git` directory, the plan returns `not_repository_root` for the nested project without running candidate Git probes. A non-ordinary `.git` entry at the project root remains `unsupported_repository_layout`.

Unavoidable bootstrap limitations:

- Pure filesystem discovery is not identical to Git's repository discovery. It does not support `.git` files or symlinks, separate gitdirs, `GIT_DIR`, `GIT_COMMON_DIR`, alternates, or other environment-driven discovery.
- The application clears those environment overrides and only supports ordinary `.git` directories, so unsupported discovery cases fail unavailable rather than falling back to unscanned Git behavior.
- No ancestor marker cannot distinguish a bare repository from a plain directory without a minimal `git rev-parse --is-bare-repository` probe. That probe is non-executing, reads only repository metadata/configuration, and never proceeds to status/log/diff because bare repositories remain unsupported.
- Repository discovery itself may observe filesystem changes between the ancestor walk and the later Git probes. Validation is repeated at the observation points described below, but it is not atomic.

### 1.4 Ineffective hook verification

`GitSafetyGate._run_verification()` creates a marker `pre-commit` hook but then runs `git status`. Git status does not invoke `pre-commit`.

Observed behavior:

- `git status` succeeds while the marker remains absent.
- `git commit --allow-empty` is a real hook trigger.
- With the current safety flags, including `-c core.hooksPath=/dev/null`, a commit succeeds and the marker remains absent.

Security impact: the gate can report hook neutralization as verified without ever testing the hook path. The existing `test_marker_hooks_noexec` repeats the same ineffective status-based check and provides false confidence.

### 1.5 Gate probes bypass supervision

`GitSafetyGate._run_verification()` uses direct `subprocess.run()` calls for:

- `git --version`
- `git init`
- `git status`

Only the process-cleanup probe uses `_run_supervised_command()`. This bypasses Part 1 supervision, process-group cleanup, bounded output handling, and the fail-closed invocation path for most gate probes.

Security impact: a hung, forking, or output-flooding probe can escape the controlled execution path or leave descendants behind, and gate failures may not use the same cleanup guarantees as normal Git operations.

### 1.6 Executable selection and identity

- `_build_env()` inherits the current process `PATH`.
- `GitRunner.__init__()` uses `shutil.which("git")`.
- `GitSafetyGate._run_verification()` has a separate `shutil.which("git")` fallback.
- The resolved path is not required to be absolute, regular, or stable.
- The parent directories from the filesystem root to the executable are not validated for type, ownership, or group/other write permission.
- A later runner can resolve a different executable after the gate was verified.
- The executable can be replaced between verification and use without detection.

Security impact: the verified Git executable and the executable used by normal operations may differ, or the same path may point to different bytes over time. A group/other-writable or unexpected-owner parent directory can let another user replace the executable even when the executable file's own mode is safe. Gate verification does not bind to the executable identity or its parent-directory chain.

Even a metadata identity check cannot prove which bytes the kernel executes. The supervisor launches the executable by pathname, so a replacement or in-place modification after the final identity check and before `exec` remains possible. This plan defines the exact executable and parent-directory metadata it can check, shares those identities between the gate and runner, and documents the remaining pathname-execution race instead of claiming it is eliminated.

### 1.7 Security requirement: Git executable parent-directory validation

Every Git invocation must use a Git executable whose entire canonical parent-directory chain is safe. The resolver and every revalidation must enforce all of the following:

1. Validate every directory component from the filesystem root through the canonical Git executable's parent directory, inclusive.
2. Require each component to be a real directory after canonical path resolution. A component that is a symlink, regular file, or other non-directory is rejected.
3. Reject any component whose permission bits include group or other write permission: `mode & 0o022 != 0`.
4. Allow component ownership only by root or the effective user. Reject any other owner unless a future exception is explicitly documented and security-justified; this plan defines none.
5. Do not exempt sticky world-writable directories such as `/tmp`. A chain containing any `0o022` directory is rejected even if the directory is sticky or the executable is in a private subdirectory beneath it.
6. Resolve symlinks once during initial resolution and validate the resulting canonical components. Store the canonical executable path and canonical directory-chain identity. During revalidation, do not follow symlinks; reject a component that has become a symlink or otherwise changed.
7. Capture a directory-chain identity for every canonical component and revalidate it, alongside the existing executable identity checks, before every Git invocation and before every gate probe. A missing component or a change in device, inode, type, mode, owner, group, link count, size, or timestamp fails closed.
8. Add tests for group-writable parent directories, world-writable parent directories, unexpected directory ownership, normal root-owned system paths, and private user-owned executable directories. Also test symlink resolution and directory-chain changes before invocation.

These checks reduce the risk of another user replacing Git through a writable parent directory. They cannot eliminate privileged or same-user races between validation and execution, because the supervisor launches the executable by pathname and does not inherit a validated executable or directory descriptor. This plan must not claim atomic protection.

### 1.8 Separate status parser correctness issue

This is not part of the execution-safety implementation in this pass and must not be expanded into a parser rewrite unless it becomes necessary for safety.

The porcelain-v2 `-z` parser currently reads paths from later NUL fields:

- Ordinary `1 ...` records contain the path in the same NUL-delimited record.
- Untracked `? ...` records contain the path in the same record.
- Rename `2 ...` records contain the current path in the same record and the original path in the following NUL field.

The current parser uses `parts[i + 1]` for ordinary and untracked records and `parts[i + 2]` for renames, so it can misassign paths and skip records. This is a correctness bug to document as a follow-up, not a reason to change the parser in this pass.

## 2. Expected functions and tests

### 2.1 Production functions

| Function or area | Expected change |
| --- | --- |
| `is_prohibited_config_key()` | Reject truthy `extensions.worktreeConfig` values. |
| `scan_git_config_output()` | Preserve existing bounded scanning; cover the new prohibited key in tests. |
| `classify_repo()` | Find the nearest `.git` marker with a no-follow ancestor walk; validate root or parent config before running candidate-repository Git probes; reject worktree config; preserve `not_repository_root`; keep stable unavailable reasons. |
| New ancestor-discovery helper | Walk canonical project-root ancestors without Git, identify the nearest `.git` marker, and distinguish ordinary directories from unsupported `.git` files/symlinks. |
| New config identity helper | Perform no-follow `lstat`, regular-file check, hardlink check, owner/mode checks, descriptor `fstat`, and post-scan revalidation, while treating descriptor validation separately from what Git reopens. |
| New worktree-config helper or layout check | Reject `.git/config.worktree` defensively and/or reject enabled worktree config before any candidate Git command, including for a validated parent repository. |
| `_build_env()` | Accept an optional captured `PATH` so a runner uses the same environment path for verification and execution; keep current behavior as the default for existing callers. |
| New executable resolver | Resolve Git once per runner/gate to an absolute, canonical, regular executable and capture the exact metadata identity defined in section 3.6. |
| New executable parent-chain helper | Validate every canonical directory component from the filesystem root through the executable's parent, and capture the directory-chain identity defined in section 3.6. |
| `GitRunner.__init__()` | Store the resolved executable, full executable identity, full parent-directory chain identity, and captured PATH instead of a bare `shutil.which()` result. |
| `GitRunner.run()` | Require the gate-verified executable and directory-chain identities, compare them with the runner identities, restat the executable and every parent component, and fail closed on mismatch or replacement before every invocation. |
| `GitSafetyGate._run_verification()` | Replace direct `subprocess.run()` calls with bounded `_run_supervised_command()` calls; replace the status hook check with a real commit hook check; revalidate executable and directory-chain identity before probes and at the end. |
| `GitSafetyGate.verify()` | Record the verified executable identity and parent-directory chain identity; never mark verified unless every probe, cleanup, and identity recheck succeeds. |
| `GitSafetyGate` test reset/lookup | Support test-only executable identity setup without weakening production checks. |
| `get_status()` parser | No production change in this pass; document the separate porcelain-v2 issue only. |

### 2.2 Tests expected to change or be added

| Test area | Expected coverage |
| --- | --- |
| `TestGitConfigScanStrict` | Truthy worktree extension rejected; false-like extension remains allowed; existing prohibited keys remain rejected. |
| New worktree-config tests | A real temporary repository with `extensions.worktreeConfig=true` and a malicious `.git/config.worktree` is classified unavailable, and no marker or filter executes. |
| New config identity tests | Symlinked config, hardlinked config, non-regular config, owner mismatch, group/other-writable config, descriptor/pathname distinction, and identity change during scan. |
| New parent repository tests | Nested project under a safe ordinary parent repository returns `not_repository_root` only after parent config validation; nested unsafe parent config is rejected before probes; parent `.git` file/symlink returns `not_repository_root` without probes; root `.git` file/symlink remains unsupported layout. |
| `TestGitSafetyAndClassification` | Classification order rejects dangerous root or parent config before running candidate Git probes; existing bare, non-repository, subdirectory, and unsafe ownership reasons remain stable. |
| `TestGitSafetyGateLifecycle` | Gate probes are supervised; direct `subprocess.run()` is not used; hook probe detects an executed hook; executable identity mismatch fails closed. |
| `TestGitMarkers` | Replace `test_marker_hooks_noexec` status-only logic with a positive control and a real commit safety check. |
| New executable identity tests | Missing, relative, non-regular, non-executable, replaced, and changed-after-gate executables; every metadata field in the identity comparison; gate/runner sharing; documented final-check-to-execution limitation. |
| New executable parent-directory tests | Group-writable and world-writable parent directories, unexpected ownership, normal root-owned system paths, private user-owned executable directories, symlink resolution, sticky `/tmp` rejection, and directory-chain metadata changes before invocation. |
| `TestGitProcessManagementAndCleanup` | Adapt fake-executable setup to provide a matching test identity; preserve all Part 1 supervision assertions. |
| `TestGitHttpIntegration` | Worktree-config and executable-change failures return stable unavailable/503 behavior without leaking details. |
| Full regression | Existing focused and full suites must pass with no skips caused by the new checks. |

## 3. Minimal implementation

### 3.1 Reject worktree config

In `is_prohibited_config_key()`:

- Lowercase and trim the key and value as today.
- For `extensions.worktreeconfig`, treat `""`, `false`, `0`, `no`, and `off` as false-like; reject every other value.
- Keep all existing prohibited-key behavior unchanged.

In `classify_repo()`:

- Inspect `.git/config.worktree` without following symlinks for whichever repository marker was selected, whether at the project root or at a validated parent.
- Fail closed with `unsafe_repository_configuration` if the file exists, even if the extension appears disabled. This is the conservative defense-in-depth check for an unsupported repository-local configuration source.
- Do not scan `.git/config.worktree` with a second permissive command path. The supported layout is the ordinary `.git/config` file only.
- Ensure the worktree extension is rejected before any Git command runs with the candidate repository as its working tree.

### 3.2 Validate config file identity

Add a small helper used by `classify_repo()` for both a project-root config and a validated parent-repository config:

1. `os.lstat()` the config path; do not follow symlinks.
2. Reject missing, symlink, non-regular, or `st_nlink != 1` files with `unsupported_repository_layout`.
3. Reject config and `.git` ownership not equal to the effective user ID with `unsafe_repository_ownership`.
4. Reject group/other-writable `.git` or config permissions with `unsafe_repository_configuration`.
5. Open the config with `O_RDONLY | O_NOFOLLOW | O_CLOEXEC`, `fstat()` it, and verify it is the same ordinary file observed by `lstat`.
6. Run the existing bounded `git config --file <absolute pathname> --no-includes --null --list` scan only after validation.
7. After the scan, compare both `fstat()` on the still-open descriptor and a fresh `lstat()` on the pathname. Compare device, inode, kind, owner, mode, size, link count, and timestamps. Any observed change means `unsafe_repository_configuration`.
8. Close the descriptor on every path.

Descriptor validation proves only that the validator opened the expected ordinary file at that instant. It does not prove that Git read that descriptor or that Git read the same inode. Git is still invoked with a pathname and reopens the file independently. A post-scan check can detect a substitution that is still visible when the check runs, but it cannot detect a swap-and-restore that occurs between observation points, and it cannot protect a later Git invocation.

Do not attempt to make the scan read the validated descriptor through the existing supervisor. The current architecture does not pass that descriptor into the supervised child, and changing the supervisor for this purpose is out of scope. Do not use a private copied config as a substitute, because that would not bind later Git commands to the copy. Instead:

- Re-run classification immediately before each status/log/diff operation as the existing endpoints do; do not cache eligibility across requests.
- Perform the post-scan descriptor/pathname comparison and fail closed on any observed change.
- Rely on ownership and write-permission checks to block other-user replacement.
- Document the same-effective-UID swap-and-restore race and the final-check-to-execution window as residual limitations, not as solved conditions.

Do not require ownership of the Git executable to equal the effective user, because system Git is normally root-owned. Do require the executable itself to be a regular, non-group/other-writable executable with a captured identity.

### 3.3 Repository discovery and classification order

Replace the current "run probes first, inspect `.git` later" flow with ancestor discovery followed by config validation:

1. Start from the already canonicalized project root. Walk the project root and each ancestor to the filesystem root with `os.lstat()`, stopping at the nearest `.git` entry. This discovery step must not invoke Git.
2. If the marker is at the project root, require an ordinary `.git` directory. Reject a symlink, file, non-directory, foreign owner, or unsafe directory permissions. Validate the config identity and worktree-config rules for that root, scan the config, and only then run the repository probes.
3. If the nearest marker is at an ancestor, the project is nested inside a repository. Require the ancestor `.git` to be an ordinary directory. Validate and scan that parent repository's `.git/config` and worktree rules first, then run the probes from the project root.
4. If the nearest ancestor marker is a `.git` file, `.git` symlink, or other non-directory, the existing supported architecture cannot validate linked-worktree, submodule, or separate-gitdir configuration. Return `not_repository_root` for the nested project without running candidate Git probes.
5. If no `.git` marker exists on the ancestor chain, run only the minimal bare probe. A bare repository returns `bare_repository`; otherwise return `not_repository`. Do not run status, log, diff, or the normal inside-work-tree/HEAD probes in this no-marker case.
6. A marker at the project root takes precedence over an ancestor marker. A root `.git` file or symlink remains `unsupported_repository_layout`; it must not fall through to parent discovery.

After either root or parent config validation, the existing probes remain the authority for rejecting a non-root project:

- A nested project under a safe ordinary parent repository runs the probes and compares `rev-parse --show-toplevel` with the canonical project root. Because the top level is the parent repository, the result remains `not_repository_root`.
- A nested project under an unsafe or prohibited parent config returns `unsafe_repository_configuration` or `unsafe_repository_ownership` before probes, rather than a misleading `not_repository_root`. This is intentional fail-closed behavior.
- A nested project under a parent `.git` marker that the supported layout cannot validate returns `not_repository_root` without probes, preserving the existing subdirectory outcome without claiming to validate unsupported parent layouts.
- A root project with an ordinary `.git` directory continues to use the existing bare, inside-work-tree, top-level, ownership, config, and unborn checks after its config has been validated.

This ordering prevents `extensions.worktreeConfig`, `core.worktree`, includes, or other prohibited settings from influencing the early probes before the config is rejected. The precedence change for a directory containing a fake `.git` with unsafe config is intentionally fail-closed.

Bootstrap limitations are unavoidable in the existing architecture:

- The filesystem walk is not full Git discovery. It does not validate `.git` files/symlinks, separate gitdirs, linked worktrees, submodules, alternates, or environment-driven `GIT_DIR`/`GIT_COMMON_DIR` discovery.
- The application clears those environment overrides and only supports ordinary `.git` directories, so unsupported layouts fail unavailable instead of falling back to unscanned Git behavior.
- The no-marker bare probe is the only candidate repository Git probe that can run before local config validation. It is limited to `rev-parse --is-bare-repository`, does not execute hooks, filters, external diff, status, log, or diff, and bare repositories never become available endpoints.
- The config scan is itself a Git invocation. It reads the explicit absolute `--file` with `--no-includes` and must not run status/log/diff/hooks/filters/external helpers. If repository initialization for that command observes parent context before the file scan completes, that is a bootstrap observation limitation, not a claim of atomic validation.
- Discovery and later Git probes are separate observations. A same-effective-UID process can change files between them; other-user replacement is blocked by ownership and permission checks. Do not attempt to solve this by modifying the Part 1 supervisor or by adding fd-passing support.

### 3.4 Replace the hook probe

In `GitSafetyGate._run_verification()`:

1. Initialize the temporary probe repository as today.
2. Write an executable `pre-commit` hook that creates a marker file and exits zero.
3. Run a real commit with all production safety flags:

```text
git <global flags> <safety flags> \
  -c user.name=Git-Safety-Probe \
  -c user.email=safety@invalid \
  -c commit.gpgsign=false \
  commit --allow-empty -m safety-probe
```

4. Do not pass `--no-verify` or `-n`; either would bypass the hook and invalidate the test.
5. Require a successful return code, successful supervision cleanup, no timeout, and no marker file.
6. Return `hook_neutralization_failed` if the marker appears.
7. Return a stable commit-probe reason if the commit itself fails.
8. Keep the temporary probe repository isolated under the configured Git temp directory and remove it in `finally`.

The safety flags must include the existing `core.hooksPath=/dev/null`. The test suite must prove both directions: a positive control where the hook runs and creates the marker, and the negative safety path where it does not.

### 3.5 Supervise every gate probe

Replace all direct `subprocess.run()` calls in `_run_verification()` with `_run_supervised_command()`:

- Version probe: bounded timeout and output; require return code zero and `git version` in stdout.
- Init probe: require zero return code, cleanup success, and no timeout.
- Commit probe: bounded timeout and output; require zero return code, cleanup success, and no timeout.
- Process-cleanup probe: retain the existing supervised child/grandchild cleanup check.

For every supervised call, require:

- `cleanup_ok` is true.
- `timed_out` is false.
- `reason` is not `invocation_failed`.
- The expected return code is present.

Do not call `GitRunner.run()` from the gate, because that would recurse into gate verification. Pass the resolved executable and controlled environment directly to the supervisor.

Before each gate Git probe, revalidate both the executable identity and the parent-directory chain identity. After all probes, perform the same identity checks again. Mark the gate verified only after every probe, cleanup check, and final executable/directory-chain identity check succeeds. Do not use a direct `shutil.which()` fallback inside the gate.

### 3.6 Bind the executable identity

This section implements the mandatory parent-directory validation requirement in section 1.7; it does not replace or weaken that requirement.

Add a resolver that:

- Uses the captured `PATH` snapshot for the runner or gate.
- Calls `shutil.which("git", path=...)`.
- Rejects a relative result; the executable path must be absolute.
- Canonicalizes the candidate path and verifies it is a regular file.
- Verifies it is executable.
- Rejects group/other-writable executables.
- Captures the identity fields listed below.

Define a `GitExecutableIdentity` as an exact metadata match on:

- Canonical absolute path string.
- `st_dev` and `st_ino`.
- Regular-file type via `stat.S_ISREG`.
- Permission bits via `st_mode & 0o7777`.
- `st_uid` and `st_gid`.
- `st_nlink`.
- `st_size`.
- `st_mtime_ns`.
- `st_ctime_ns`.

Two identities match only when the canonical path and every listed field are equal. Device/inode detect replacement, permission and ownership fields detect metadata changes, link count detects added hardlinks, and size/timestamps detect ordinary in-place modification. `ctime_ns` is useful because an unprivileged process cannot restore it after modifying the file. This is a metadata identity, not a guarantee about future bytes.

#### Executable parent-directory chain

The resolver must validate every directory component from the filesystem root through the canonical executable's parent directory, inclusive. For a canonical executable such as `/usr/bin/git`, the validated chain is `/`, `/usr`, and `/usr/bin`; the executable file itself is covered by the separate executable identity.

The conservative policy is:

- Resolve all symlinks once and use the resulting canonical absolute path. Every component of the canonical path must be a real directory: `os.lstat()` must report `stat.S_ISDIR`, and a component that is a symlink, regular file, or other non-directory is rejected. This is checked again during revalidation, so a component that becomes a symlink or is replaced after resolution fails closed.
- Reject any directory component whose permission bits include group or other write permission: `st_mode & 0o022 != 0`.
- Allow directory ownership by root (`st_uid == 0`) or the effective user (`st_uid == os.geteuid()`). Reject every other owner. This plan defines no ownership exceptions; a future exception would require an explicit security justification.
- Do not exempt sticky world-writable directories. A Git executable whose canonical chain includes `/tmp` or any other `0o022` directory is rejected even if the directory has the sticky bit or the executable lives in a private subdirectory beneath it.
- Do not rely on path components before canonicalization. For example, `/bin/git` resolves through `/bin` to the canonical `/usr/bin/git`, so the validation applies to `/`, `/usr`, and `/usr/bin`, not to the unresolved `/bin` spelling.

Capture a directory-chain identity for every canonical component consisting of:

- Canonical component path string.
- `st_dev` and `st_ino`.
- Directory type via `stat.S_ISDIR`.
- Permission bits via `st_mode & 0o7777`.
- `st_uid` and `st_gid`.
- `st_nlink`.
- `st_size`.
- `st_mtime_ns`.
- `st_ctime_ns`.

A directory-chain match requires every component, in root-to-parent order, to match every listed field. Device/inode detect replacement, type and permission fields detect substitution or mode changes, owner/group fields detect ownership changes, and metadata timestamps detect directory-entry or metadata changes. This is still a metadata snapshot, not an atomic filesystem guarantee.

Revalidate the complete directory chain, alongside the executable identity, before every gate Git probe and before every normal Git invocation. Re-walk the stored canonical components with `lstat()` and compare each component with the captured chain identity. A missing component, non-directory, symlink, unexpected owner, group/other-writable mode, or metadata mismatch fails closed with `git_executable_changed`.

Symlink handling is intentionally one-way: resolve symlinks during initial resolution, store the canonical executable path, and validate the canonical directory components. If the original symlink spelling changes later, it does not change the stored canonical execution path. If a canonical component or the executable target changes, revalidation detects it and fails closed. Do not follow symlinks during revalidation.

A content hash is not required for the minimal implementation. Hashing the whole Git binary at the gate and again before every execution adds I/O cost for a several-megabyte executable, and it still does not bind the bytes that the supervisor later executes by pathname. An attacker could replace the file after the hash check or between hashing and `exec`; only descriptor-based execution or an equivalent execution binding would close that gap, and that is outside this plan. An optional gate-time hash can be considered defense-in-depth evidence, but it must not be described as eliminating the replacement race or as a substitute for the metadata checks.

Gate and runner share one verified executable identity and one verified directory-chain identity:

1. `GitRunner` resolves and stores the executable path, full executable identity, full parent-directory chain identity, and captured PATH.
2. `GitSafetyGate.verify()` uses the runner identities when supplied, or the resolver identities when no runner is supplied. Before each probe and at the end, it revalidates the executable and directory-chain identities. All gate probes execute that absolute path and captured PATH.
3. On success, the gate stores the verified executable identity and directory-chain identity under its lock. A later `verify()` call returns the already-verified state; it does not silently re-bind to a different runner or chain.
4. `GitRunner.run()` obtains the gate-verified executable and chain identities, requires the runner's canonical path, executable identity, and directory-chain identity to equal them, then restats the current executable and every parent component and compares the results with the verified identities.
5. Any path change, parent-component change, metadata change, replacement, permission change, unexpected owner, or group/other-writable parent calls `GATE.fail("git_executable_changed")` and raises the standard 503 `git_unavailable` error.

This makes normal operation use the same executable identity and parent-directory chain the gate verified. A later PATH change, a different runner resolution, a binary replacement, or a parent-directory replacement fails closed instead of silently running an unverified executable. It does not make the checks atomic.

There is a remaining pathname-execution race: after the final `stat()` checks and before the supervisor's `exec`, the executable or a parent directory can be replaced or modified in place. The existing supervisor launches by pathname and does not use `fexecve` or inherit a validated executable descriptor or directory descriptor. Rechecking immediately before each invocation narrows the window; it does not eliminate it. Do not claim that executable or directory-chain metadata checks prevent all TOCTOU races. Parent-directory checks reduce the risk of another user replacing Git through a writable parent, but privileged and same-effective-UID races remain possible, especially when the executable directory is owned by the effective user. Other-user replacement is constrained by the ownership and write-permission policy, but ACLs, capabilities, and privileged modification are outside what these mode checks can prove.

Update test fixtures that replace `runner.git` with fake scripts to also set a matching executable identity and parent-directory chain identity through the gate test-reset/test-helper path. Because `/tmp` is intentionally rejected as a sticky world-writable parent, fake executables must use a safe private test fixture root with an acceptable chain, or use explicitly mocked directory identities for policy unit tests. Production must not gain a test-only bypass or a `/tmp` exemption.

## 4. Marker-based regression tests

### 4.1 Hook behavior

Replace `TestGitMarkers.test_marker_hooks_noexec` with a commit-based test:

- Initialize a temporary repository.
- Create an initial commit without the marker hook.
- Install a marker `pre-commit` hook.
- Positive control: run a real commit without the safety hooks-path override; require success and require the marker to appear.
- Remove the marker.
- Negative test: run a real commit through `GitRunner.run()` with production safety flags; require success and require the marker to remain absent.

Add a gate-focused test:

- Temporarily remove or override the hooks-path safety value.
- Run `GATE.verify()`.
- Require failure with `hook_neutralization_failed`, proving the gate uses a commit that can trigger the hook rather than a status command that cannot.

### 4.2 Worktree config

- Unit test truthy and false-like `extensions.worktreeConfig` values.
- Create `extensions.worktreeConfig=true` plus a `.git/config.worktree` containing a marker filter or another prohibited key.
- Call `classify_repo()` and require `unsafe_repository_configuration`.
- Require the marker to remain absent.
- Verify that the rejection happens before candidate repository probes, for example by using an instrumented runner that fails if a probe runs first.

### 4.3 Parent repository discovery

- Create a parent repository with a safe config and a nested project directory; require `not_repository_root` after parent config validation.
- Put prohibited config in the parent repository and verify the nested project returns `unsafe_repository_configuration` before status/log/diff or normal repository probes.
- Put a marker/filter in a parent worktree config and verify it is rejected and never executes.
- Give the parent a `.git` file or `.git` symlink and require `not_repository_root` without candidate Git probes.
- Give the project root a `.git` file or symlink inside a parent repository and require `unsupported_repository_layout`, proving the root marker takes precedence.
- Verify a bare repository still returns `bare_repository` and a plain directory still returns `not_repository` with no normal probes.

### 4.4 Config identity

- Symlink `.git/config` to another file; require `unsupported_repository_layout`.
- Hardlink `.git/config`; require `unsupported_repository_layout`.
- Replace `.git/config` with a directory or other non-regular object; require `unsupported_repository_layout`.
- Change config permissions to group/other-writable; require `unsafe_repository_configuration`.
- Exercise owner mismatch through a controlled mock when the test user cannot `chown`.
- Simulate a metadata change between validation and scan; require `unsafe_repository_configuration`.
- Verify the descriptor check and the pathname recheck are separate: a pathname replacement visible at the post-scan check fails closed, while a swap-and-restore after the final check remains a documented residual case rather than an asserted solved condition.
- Verify no Git status/log/diff command executes after a config identity failure.

### 4.5 Gate supervision and executable binding

- Patch `subprocess.run` to fail and verify `GATE.verify()` still succeeds, proving gate probes use the supervisor path.
- Instrument supervised calls and require version, init, commit, and cleanup probes.
- Force a supervised probe to report failed cleanup or timeout; require gate failure.
- Replace the executable path or mutate its file after verification; require 503 `git_unavailable` and a permanently failed gate.
- Verify relative, missing, directory, non-executable, and group/other-writable executable candidates are rejected.
- Exercise every executable identity field: canonical path, device/inode, type, permission bits, owner/group, link count, size, and nanosecond timestamps.
- Exercise every parent-directory chain identity field and require root-to-parent order.
- Reject a group-writable parent directory (`mode & 0o022`) and a world-writable parent directory.
- Reject a parent directory owned by an account other than root or the effective user; use a controlled mock when the test user cannot `chown`.
- Reject a canonical executable under `/tmp` or any chain containing a sticky world-writable directory; do not add a `/tmp` exemption.
- Accept a normal root-owned system path such as the real `/usr/bin/git` when its components satisfy the policy.
- Accept a private user-owned executable directory only when all canonical components are root/euid-owned and not group/other-writable.
- Verify symlink resolution: validate the canonical chain, ignore later changes to the original symlink spelling, and reject a canonical component that becomes a symlink.
- Mutate a parent directory's mode, owner, inode, or timestamps after gate verification and before invocation; require 503 `git_unavailable` and a permanently failed gate.
- Verify the gate and runner reject different paths, executable identities, or directory-chain identities even when both paths refer to the same bytes.
- Verify a gate verified with no runner binds later runners to the same executable and chain identities; a later PATH change fails closed.
- Preserve the fake Git process-management tests by giving their helper scripts matching executable and chain identities in a safe private fixture root.
- Do not assert that the final-check-to-execution race is eliminated; document it as untestable with the current pathname-based supervisor.

At minimum, the required parent-directory test set must include these cases, in addition to the symlink and revalidation cases above:

- `test_parent_directory_group_writable_rejected`: a canonical component with group write (`mode & 0o022`) is rejected.
- `test_parent_directory_world_writable_rejected`: a canonical component with other write (`mode & 0o022`) is rejected.
- `test_parent_directory_unexpected_owner_rejected`: a component owned by neither root nor the effective user is rejected; use a controlled mock when `chown` is unavailable.
- `test_parent_directory_root_owned_system_path_accepted`: a normal root-owned system path whose components satisfy the policy is accepted.
- `test_parent_directory_private_user_owned_accepted`: a private executable directory owned by the effective user with safe components is accepted.
- `test_parent_directory_chain_change_rejected`: mutating any captured component before invocation fails closed.

### 4.6 HTTP-level stability

- A project with an enabled worktree config returns the stable unavailable reason from status, log, and diff.
- An unexpected executable identity change returns the existing 503 `git_unavailable` contract from every Git endpoint.
- Error messages do not expose paths, command output, hook contents, or internal probe details.

## 5. Failure and fail-closed behavior

| Condition | Result |
| --- | --- |
| Git executable missing or unusable | Unavailable `git_not_installed`; gate failure where verification is required. |
| Executable path relative, non-regular, non-executable, group/other-writable, or identity changed | Gate failure `git_executable_changed`; 503 `git_unavailable` from endpoints. |
| Any canonical executable parent component is missing, not a real directory, a symlink, group/other-writable, or unexpectedly owned | Gate failure `git_executable_changed`; 503 `git_unavailable` from endpoints. |
| Executable parent-directory chain identity changes before or during invocation | Gate failure `git_executable_changed`; 503 `git_unavailable` from endpoints. |
| Executable is under `/tmp` or another sticky world-writable directory | Rejected; no sticky-directory exemption. |
| Gate version/init/commit probe fails, times out, or cleanup fails | Permanent gate failure; 503 `git_unavailable`. |
| Hook marker appears after safety commit | Permanent gate failure `hook_neutralization_failed`; 503 `git_unavailable`. |
| Worktree config extension truthy or `.git/config.worktree` present in the validated root or parent | Unavailable `unsafe_repository_configuration`. |
| Config missing, symlink, hardlink, non-regular, or replaced | Unavailable `unsupported_repository_layout` or `unsafe_repository_configuration` as defined above. |
| Config or `.git` foreign ownership | Unavailable `unsafe_repository_ownership`. |
| Config or `.git` group/other-writable | Unavailable `unsafe_repository_configuration`. |
| Config content/metadata changes during scan | Unavailable `unsafe_repository_configuration`. |
| Prohibited config key in a validated root or parent | Unavailable `unsafe_repository_configuration`; no status/log/diff command. |
| Nested project under a safe ordinary parent repository | `not_repository_root` after parent config validation. |
| Nested project under an unvalidatable parent `.git` file/symlink | `not_repository_root` without candidate Git probes. |
| Nested project under prohibited parent config | `unsafe_repository_configuration` or `unsafe_repository_ownership` before probes. |
| Config pathname differs from the validated descriptor during or after scan | Fail closed when observed; swap-and-restore after the final check remains a documented residual risk. |
| Executable path/identity differs from the gate-verified identity | Gate failure `git_executable_changed`; 503 `git_unavailable`. |
| Executable or parent directory replaced or modified after the final check but before `exec` | Documented residual pathname-execution race; executable and chain metadata checks narrow but do not eliminate it. |
| Privileged or same-effective-UID race after validation | Documented residual limitation; no false claim of complete atomic protection. |

The gate remains one-way once failed. A failure must not be retried into a verified state without a process restart or an explicit test-only reset.

## 6. Dependencies and implementation order

1. Worktree-config rejection and config identity validation, including descriptor/pathname distinction.
2. Parent and root repository discovery, with parent config validation before candidate probes.
3. Safe classification ordering so root or parent config is rejected before candidate repository probes.
4. Hook verification replacement with a real commit.
5. Gate probe supervision.
6. Executable resolution, executable metadata identity capture, canonical parent-directory chain validation and identity capture, and gate/runner binding.
7. Test-fixture adaptation for fake executables.
8. Focused tests, then full regression.

The parent-discovery and config work must land before the gate work is considered complete because worktree config can affect early repository probing. Executable binding must land before any test claims that gate verification covers the executable used by normal operations. The descriptor/pathname and final-check-to-execution residual races must be documented in the implementation and tests; they must not be represented as solved.

## 7. Acceptance criteria

### 7.1 Worktree config and config identity

- A repository with truthy `extensions.worktreeConfig` is rejected with `unsafe_repository_configuration`.
- A `.git/config.worktree` file is never loaded as an unscanned configuration source, whether the validated marker is at the project root or a parent.
- A marker in worktree config is not executed during classification or any Git endpoint.
- Symlinked, hardlinked, missing, and non-regular `.git/config` files are rejected.
- `.git` and config ownership and write permissions are validated.
- Config identity is rechecked after scanning, with the distinction between the validated descriptor and the pathname Git reopens stated explicitly.
- Dangerous root or parent config is rejected before candidate repository probes.
- A nested project under a safe ordinary parent repository returns `not_repository_root`; unsupported parent layouts return `not_repository_root` without candidate probes; unsafe parent config fails closed before probes.
- Existing bare, non-repository, subdirectory-root, and unsafe-ownership outcomes remain stable.
- The plan does not claim atomic config identity protection; same-effective-UID swap-and-restore remains documented.

### 7.2 Hook verification

- The gate uses a real commit without `--no-verify`.
- A positive control proves the marker hook executes when not neutralized.
- Production safety flags leave the marker absent.
- Removing the hooks-path safety causes gate failure.
- `test_marker_hooks_noexec` no longer tests `git status`.

### 7.3 Gate supervision, executable binding, and parent-directory validation

- No direct `subprocess.run()` remains in `GitSafetyGate._run_verification()`.
- Every gate Git probe uses `_run_supervised_command()` with bounded timeout/output and cleanup checks.
- Gate verification fails if any probe times out, has cleanup failure, or reports invocation failure.
- The gate records the exact metadata identity it verified: canonical path, device/inode, regular-file type, permission bits, owner/group, link count, size, and nanosecond timestamps.
- Every canonical directory component from the filesystem root through the executable's parent is validated as a real directory, with no unresolved symlinks or non-directory components in the stored chain.
- Any group- or other-writable directory component (`mode & 0o022`) is rejected, including a sticky world-writable directory such as `/tmp`; no sticky-directory exemption exists.
- Directory component ownership is limited to root or the effective user; an unexpected owner fails closed and no implicit exception is permitted.
- The canonical directory-chain identity is captured and revalidated alongside the executable identity before every gate probe and every normal Git invocation.
- Normal Git execution uses the same absolute executable path and full identity; gate and runner share the verified identity rather than independently trusting separate resolutions.
- Replacing or changing the executable or any parent-directory component after verification fails closed with 503 `git_unavailable`.
- A content hash is not required; its performance cost and inability to bind the final `exec` are documented, and no test claims it eliminates TOCTOU.
- The final-check-to-execution pathname race is explicitly documented as residual; tests do not assert impossible atomicity.
- The parent-directory checks are documented as reducing the risk of another user replacing Git through a writable parent directory, not as eliminating privileged or same-user validation-to-execution races.
- All endpoints remain consistent for the failure reason.

### 7.4 Regression

- Focused `python -m unittest tests.test_git -v` passes.
- Full `python -m unittest discover -s tests -t .` passes.
- No new skips are introduced for the new checks.
- `python -m compileall -q ai_platform tests` passes.
- No source or test changes are made by this planning task.
- No production repository is written to during tests or probes.

## 8. Must remain untouched

- `_git_supervisor_main()`, `_git_inner_main()`, `_run_supervised_command()`, supervisor bootstrap, namespace setup, identity mapping, control protocol, PID/user namespace behavior, PDEATHSIG/lifeline handling, and pidfd cleanup semantics.
- Part 1 handshake and cleanup tests, except for test-fixture adaptation needed to provide a matching executable identity; their assertions must not be weakened.
- M1/M2A security modules and tests unrelated to Git execution safety.
- Checkpoint/restore features, project registration, file editing, and production Git write operations.
- The status parser in this pass; document the porcelain-v2 issue only.
- Existing documentation other than this new plan.
- Git history and the working tree: no commit, stage, reset, checkout, stash, or clean.
- The user's registered project repositories; all probes must use isolated temporary repositories.

## 9. Unresolved assumptions and limitations

- The plan recommends rejecting `.git/config.worktree` presence outright, even when the extension is disabled. If compatibility requires allowing an ignored file, the minimum requirement remains rejecting truthy `extensions.worktreeConfig` and never loading the file.
- Parent discovery is a conservative filesystem walk, not full Git discovery. `.git` files/symlinks, separate gitdirs, linked worktrees, submodules, alternates, and environment-driven gitdir selection are unsupported; nested cases using them return `not_repository_root` without candidate probes. Bare detection remains the one no-marker Git bootstrap probe.
- A malformed or unsupported ancestor `.git` marker may be reported as `not_repository_root` even where Git would have reported `not_repository`. This is a conservative classification approximation; it must be documented rather than presented as exact Git-discovery parity.
- A nested project under unsafe parent config returns an unsafe reason rather than `not_repository_root`. This is intentional fail-closed precedence and should be reflected in tests and documentation.
- The config scan is a Git command even though it reads an explicit `--file`. Repository initialization for that command is a bootstrap observation; no status/log/diff/hooks/filters/external helpers are authorized, and the scan does not prove atomic config identity.
- Descriptor validation does not prove Git read the same inode. Post-scan checks detect substitutions visible at observation points, but same-effective-UID swap-and-restore and later replacement cannot be eliminated without supervisor/fd or OS sandbox changes. This plan documents the limitation and does not modify the approved Part 1 supervisor.
- The executable policy must not hardcode a distro path. The resolver uses the captured PATH and canonical absolute path, while rejecting unsafe file types and group/other-writable candidates.
- Executable identity is a metadata match, not a byte-content guarantee. A content hash is optional defense-in-depth at best, costs full-binary I/O, and cannot bind the pathname used by the final `exec`. Metadata checks do not eliminate TOCTOU.
- Parent-directory validation reduces the risk of another user replacing Git through a writable or unexpectedly owned parent directory, but it cannot eliminate privileged or same-effective-UID races between validation and execution. The supervisor still executes by pathname without inheriting a validated executable or directory descriptor, so this plan does not claim atomic protection.
- Fake Git executables in process-management tests will need a matching test identity setup. Production must not gain a bypass mechanism to make those tests easier.
- Classification precedence changes for a fake `.git` directory containing unsafe config. This is intentional fail-closed behavior and must be reflected in tests.
- Ownership tests that require changing file owners may need mocks or documented privilege-based skips; they must not silently pass when the condition cannot be created.
- The separate porcelain-v2 status parser defect is real and observable, but it is not part of this execution-safety pass. It should be tracked as a follow-up with its own tests and review.
