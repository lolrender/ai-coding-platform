# M2 Review: Editor, Git, and Checkpoints

**Status:** Implementation plan for approval. No M2 code has been written.

**Baseline:** `23f5737` (`Build M1 secure local foundation`). The working tree was clean when this review was prepared. The M1 suite passed: `python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v` (44 tests).

**Scope:** Milestone M2 only. This document reviews the existing foundation, defines the M2 design, and specifies the tests required before M2 can be accepted.

---

## 1. Executive Summary

M2 turns the read-only M1 file browser into a local editing and recovery surface. It adds:

- A vendored, offline CodeMirror 5 editor with explicit save and conflict detection.
- Read-only Git status, branch, log, and diff views.
- Checkpoint snapshots stored in hidden Git refs.
- A preview-first, approval-gated restore flow that preserves the user's index and unrelated worktree changes.
- A minimal diff viewer and unsaved-change indicators.
- Editor, Git, and checkpoint test modules.

The central safety design is:

1. Checkpoints are created with a temporary Git index and `git commit-tree`; the user's real index and working tree are never used as scratch space.
2. Restore applies only the delta introduced by the selected checkpoint. It does not reset the repository to an old commit.
3. Every restore starts with a read-only preview that lists affected paths and shows the exact diff.
4. Restore creates a pre-restore checkpoint before changing a file.
5. Conflicts are per-path and require explicit opt-in. Unrelated changes are preserved or skipped, never silently overwritten.
6. File writes use expected-content hashes, same-directory temporary files, and atomic replacement. The user's Git index is never mutated by save or restore.

The largest review items are the intentional M1 test adaptations described in section 9, the decision to require the project root to be the Git top level, and the unsupported-path limits described in section 8.

---

## 2. Scope and Non-Goals

### 2.1 In scope

- Vendored CodeMirror 5 with a pinned version, manifest, and license.
- Text file save with expected-hash conflict detection.
- Git repository detection, status, branch, log, and diff.
- Checkpoint creation using hidden refs and a temporary index.
- Checkpoint listing and comparison.
- Guarded restore with preview, explicit approval, and a pre-restore checkpoint.
- A basic unified-diff viewer.
- Unsaved-change indicators and external-change warning.
- A hook for warning that an agent may have changed files. M2 does not run an agent.
- Tests for all of the above, including the full restore matrix required by `PLAN.md`.
- Narrow adaptations to M1 tests where M2 intentionally changes the contract, documented in section 9.

### 2.2 Out of scope

- Agent adapters, OpenCode execution, PTY/terminal, or any process execution for an engine.
- Task execution, provider sessions, approvals workflow for agent runs, or cross-engine handoff.
- Search.
- Rich diff editing, merge resolution, or three-way conflict UI.
- Full partial-restore UX beyond per-path selection.
- Snapshot support for non-Git projects.
- Changes to authentication, loopback-only binding, CSRF, Origin, Host validation, or project-root policy.
- M3 or later work.
- Installing packages, invoking npm/npx, adding a bundler, or loading CodeMirror from a CDN.
- Destructive Git commands such as `git reset --hard`, `git checkout -- <path>`, or index-mutating restore operations.

---

## 3. M2 Acceptance Criteria

M2 is complete only when all of the following hold:

1. `python3 -m unittest tests.test_editor tests.test_git tests.test_checkpoints -v` passes.
2. Edits are saved safely and concurrent changes are detected.
3. CodeMirror loads offline from `web/vendor/` with its license notice present.
4. Checkpoint creation does not change the user's index or working tree; tests compare Git state before and after creation.
5. Restore requires explicit approval, lists affected files, and shows the exact diff first.
6. Restore creates a pre-restore checkpoint.
7. Restore preserves staged, unstaged, untracked, modified, deleted, and binary cases as specified.
8. Unrelated user changes are never silently overwritten; conflicts require per-path opt-in.
9. Git operations are safe for repositories with no commits.
10. M1 acceptance tests still pass, including the narrowly adapted assertions in section 9.

Manual acceptance should also verify:

- Open a project, edit a file, save it, and confirm the unsaved indicator clears.
- Change the file outside the UI, attempt to save, and confirm the conflict prompt appears with a safe choice.
- View branch, status, log, and a diff without mutating the repository.
- Create a checkpoint with staged and unstaged changes present, then compare the real index/worktree state before and after.
- Preview and restore a checkpoint with user changes present. Confirm unrelated changes survive, conflicts require explicit selection, and a pre-restore checkpoint exists.
- Disconnect the network or block external hosts and confirm the editor still loads from local assets.

---

## 4. Baseline Review

### 4.1 What M1 provides

- Loopback-only HTTP server with strict Host, Origin, CSRF, session, and security-header checks.
- Single-instance server lock and startup-token authentication.
- SQLite schema version 1 with `projects` and `events`.
- Project registration and preview with root and symlink checks.
- Read-only directory listing and UTF-8 text file reading using fd-relative, no-follow path traversal.
- SSE event stream with replay and heartbeat.
- Read-only web UI: project list, file browser, text viewer, event/status shell.
- Tests: `test_security`, `test_paths`, `test_db`, `test_events`, `test_http` (44 passing).

### 4.2 What is missing for M2

- No `git_service.py`, `checkpoints.py`, or `editor` backend.
- No schema version 2 or checkpoints table.
- No project file writes.
- No Git status/log/diff API.
- No checkpoint preview/restore API.
- No vendored assets or manifest.
- `STATIC_FILES` is a fixed whitelist, so every new asset must be explicitly added.
- `_read_json()` uses one global 64 KiB body cap, which is smaller than the configured 1 MiB readable file size once encoded in JSON.
- `AppError` has no structured details field for conflict metadata.
- `PROJECT_ROUTE` accepts only `files`, `file`, and `open`.
- The UI has a read-only `<pre>` viewer, not an editor host.

### 4.3 Relevant current code

- `ai_platform/http_server.py`: route table, static whitelist, body reader, error responses.
- `ai_platform/files.py`: fd-relative directory and file reads; natural place to add stat and save primitives.
- `ai_platform/db.py`: schema version 1 and migration entrypoint.
- `ai_platform/security.py`: `AppError`, session/CSRF checks, root validation.
- `ai_platform/events.py`: event persistence and SSE publication.
- `web/app.js`, `web/index.html`, `web/api.js`: current UI shell.
- `tests/__init__.py`: `ServerHarness` used by HTTP tests.
- `tests/test_db.py`, `tests/test_http.py`: assertions intentionally affected by M2 schema/routes.

---

## 5. Security and Safety Invariants

These invariants apply to every M2 change:

1. The server remains loopback-only. No new unauthenticated or non-loopback path is introduced.
2. Every state-changing request requires Origin, authentication, and CSRF checks.
3. Paths remain validated relative to the registered project root, using no-follow traversal. Save must not introduce a traversal or symlink escape.
4. User-supplied paths are never passed through a shell. Git is invoked with argument lists and a controlled environment.
5. Save and restore never mutate the user's Git index, do not create commits on the user's branch, and do not move the user's branch or HEAD.
6. Checkpoint refs live under `refs/ai-platform/checkpoints/...`; they are not checked out and are not part of normal branch history.
7. Restore cannot begin without a preview, an exact diff, explicit paths, an approval token, and a successful state recheck.
8. A pre-restore checkpoint is created before the first file is changed. If it cannot be created, restore is refused.
9. A partial restore reports exactly what changed and keeps the pre-restore checkpoint as the recovery point.
10. Limits are enforced before expensive or unbounded work: file size, body size, diff size, path count, Git output, and Git runtime.

---

## 6. Proposed API and Configuration Changes

All state-changing routes use the existing Origin, session, and CSRF checks. Read routes use the existing session check.

### 6.1 File routes

Existing:

- `GET /api/projects/:id/files?path=...`
- `GET /api/projects/:id/file?path=...`

Add or extend:

- `GET /api/projects/:id/file/stat?path=...`
  - Returns `path`, `size`, `mtime_ns`, `sha256`, and `kind` for a regular UTF-8 text file.
  - Used by the editor to detect external changes without downloading the file again.
- Extend `GET /api/projects/:id/file?path=...`
  - Keep `content`, `path`, and `size`.
  - Add `sha256`, `mtime_ns`, and `editable` (false for binary or oversized files).
- `PUT /api/projects/:id/file?path=...`
  - Body: `content`, `base_sha256`, optional `mtime_ns`, optional `resolution`.
  - Requires all existing state-changing checks.
  - Returns the new `sha256`, `mtime_ns`, and `size`.
  - Returns `409 file_conflict` with `details.current_sha256`, `details.current_mtime_ns`, and `details.current_size` when the on-disk file no longer matches `base_sha256`.
  - `resolution` is `"overwrite"` only after an explicit user decision. Omitted or any other value means no overwrite.

Save body limit: a dedicated `max_save_body` of 8 MiB, validated before reading the body. Do not raise the global `max_json_body` for unrelated endpoints.

### 6.2 Git routes

- `GET /api/projects/:id/git/status`
  - Repository state, branch/HEAD, upstream if available, ahead/behind if safely derivable, and bounded entries with `path`, `index_status`, `worktree_status`, and `untracked`.
  - Returns `available: false` with a stable reason for non-repositories or unsupported roots.
- `GET /api/projects/:id/git/log`
  - Bounded recent commits: `sha`, short SHA, parents, author, timestamp, subject.
- `GET /api/projects/:id/git/diff`
  - Query selects `worktree`, `staged`, or a specific path.
  - Returns bounded unified diff text and metadata. Binary changes are identified, not rendered as raw bytes.
  - Refuses output above the configured diff limit with a stable error instead of truncating in a misleading way.

### 6.3 Checkpoint routes

- `POST /api/projects/:id/checkpoints`
  - Body: optional `label`, optional `task_id` reserved for M3.
  - Creates a checkpoint from the current worktree and index state without mutating either.
  - Returns checkpoint metadata and manifest summary.
- `GET /api/projects/:id/checkpoints`
  - Returns bounded checkpoint metadata, newest first.
- `GET /api/projects/:id/checkpoints/:checkpoint_id`
  - Returns metadata and manifest, bounded by the checkpoint limits.
- `POST /api/projects/:id/checkpoints/:checkpoint_id/restore-preview`
  - Body: optional `paths` to narrow the preview.
  - Read-only. Returns affected files, conflict classifications, exact bounded diff, and a preview token.
  - The token binds the checkpoint, current worktree/index fingerprints, selected paths, conflict decisions already made, diff hash, and expiry.
- `POST /api/projects/:id/checkpoints/:checkpoint_id/restore`
  - Body: `preview_token`, explicit `paths`, and per-path `overwrite_conflicts` decisions.
  - Rechecks the preview state immediately before writing.
  - Creates a pre-restore checkpoint, then restores only the approved delta.
  - Returns per-path results, including skipped and failed paths.

Checkpoint IDs and preview tokens are server-generated opaque values. Do not accept client-supplied checkpoint refs or commit SHAs as targets.

### 6.4 Proposed configuration additions

Add to `Config` with conservative defaults:

- `max_save_body = 8 * 1024 * 1024`
- `max_diff_bytes = 512 * 1024`
- `max_diff_files = 500`
- `max_git_status_entries = 2000`
- `max_git_log_entries = 50`
- `max_git_output_bytes = 4 * 1024 * 1024`
- `git_timeout_seconds = 15`
- `restore_preview_ttl_seconds = 300`
- `max_restore_previews = 16`
- `max_checkpoint_files = 20000`
- `max_checkpoint_bytes = 512 * 1024 * 1024`
- `max_restore_paths = 2000`

All limits must be enforced server-side; UI validation is not a security control.

### 6.5 Error detail extension

`AppError` currently carries only `status`, `code`, and `message`. M2 should add an optional `details: dict[str, object] | None = None` field and serialize it only when present. Existing M1 responses keep their shape.

Stable new codes should include at least:

- `file_conflict`
- `file_not_editable`
- `not_repository`
- `not_repository_root`
- `git_unavailable`
- `git_output_too_large`
- `checkpoint_create_failed`
- `checkpoint_not_found`
- `checkpoint_unsupported_paths`
- `restore_preview_expired`
- `restore_preview_stale`
- `restore_no_paths`
- `restore_conflicts_unresolved`
- `restore_partial_failure`

Do not expose filesystem paths outside the project root or raw Git stderr in client responses.

---

## 7. Backend Design

### 7.1 Git service

Add `ai_platform/git_service.py` with a single safe invocation helper:

- `subprocess.run()` with an argument list, `shell=False`, `check=False`, fixed `cwd`, controlled environment, captured output, and timeout.
- Set `GIT_OPTIONAL_LOCKS=0` where safe and avoid commands that refresh or lock the user's index.
- Force a stable locale (`LC_ALL=C`) and disable interactive prompts.
- Parse machine-readable formats where possible (`--porcelain=v1 -z`, `--numstat`, `--name-status -z`).
- Bound stdout/stderr and terminate on timeout.
- Never use `git status` in a way that writes the index.

Repository detection:

- Run `git rev-parse --is-inside-work-tree` and `--show-toplevel`.
- **Proposed policy:** the registered project root must equal the resolved Git top level. If it is a subdirectory of a repository, Git/checkpoint features are unavailable with `not_repository_root`. This prevents checkpoints and restores from silently affecting files outside the selected project.
- Bare repositories, missing Git, unsafe repository ownership, and no-commit repositories must produce explicit, testable states.

No-commit repositories:

- Do not assume `HEAD` resolves.
- Use `git read-tree --empty` as the checkpoint base when there is no commit.
- Status, log, and diff must return valid empty/unborn states rather than failing generically.

Dirty-file and binary detection:

- Use Git's mechanical binary detection for status/diff classification.
- Use the same UTF-8/NUL rules as the editor for making a path editable.
- Unsupported paths are reported, not guessed at.

### 7.2 Checkpoint creation

Add `ai_platform/checkpoints.py`. Creation must not touch `.git/index` or the worktree.

Proposed algorithm:

1. Resolve the project as the Git top level.
2. Create a private temporary directory under the platform data directory, not inside the project.
3. Set `GIT_INDEX_FILE` to a new temporary index path for every Git call in the operation.
4. Determine the base tree:
   - If a commit exists, `git read-tree <base_sha>`.
   - Otherwise, `git read-tree --empty`.
5. Build the snapshot tree from the worktree including tracked and untracked, non-ignored files:
   - Use `git add -A -- .` against the temporary index to stage the desired view.
   - This must not affect the real index because `GIT_INDEX_FILE` is overridden.
   - Enforce file-count and byte limits before or during staging.
6. `git write-tree` to get the target tree.
7. `git commit-tree <tree>` with a deterministic-ish generated message, environment-only author/committer identity, and hooks disabled.
8. Create the hidden ref with an atomic ref update:
   - `refs/ai-platform/checkpoints/<project_id>/<checkpoint_id>`
   - Verify the ref did not already exist.
9. Insert the checkpoint DB row only after the ref exists.
10. Record the base SHA, commit SHA, tree SHA, manifest, label, kind, and timestamps.
11. Clean up the temporary index directory in a `finally` block.
12. Publish a checkpoint-created event.

Important details:

- Disable hooks and GPG signing for these synthetic commits.
- Provide a local fallback identity only for `commit-tree`; do not modify the user's Git config.
- Ignored files are excluded by design. The UI must state that checkpoints cover non-ignored worktree files.
- The manifest should contain path, mode/type, size, and object SHA, plus totals and truncation/unsupported markers.
- Checkpoints are immutable. Do not reuse a ref for a later snapshot.
- M2 does not garbage-collect checkpoint refs. Retention is explicit and documented; deleting them is a later concern.

### 7.3 Checkpoint data model

Bump `SCHEMA_VERSION` to 2 and add a forward migration from version 1. Migration must run inside a transaction where practical, set `PRAGMA user_version = 2` only after success, and preserve all existing projects/events.

Proposed `checkpoints` columns:

- `id TEXT PRIMARY KEY`
- `project_id TEXT NOT NULL` with `REFERENCES projects(id) ON DELETE CASCADE`
- `task_id TEXT` nullable, reserved for M3
- `ref TEXT NOT NULL UNIQUE`
- `commit_sha TEXT NOT NULL`
- `tree_sha TEXT NOT NULL`
- `base_sha TEXT` nullable for unborn repositories
- `label TEXT NOT NULL`
- `kind TEXT NOT NULL` (`manual` or `pre_restore`)
- `restored_from TEXT` nullable
- `manifest_json TEXT NOT NULL`
- `created_at TEXT NOT NULL`

Add an index on `(project_id, created_at DESC)`. Validate `kind` and JSON like the existing project-settings handling. Never persist raw file contents in SQLite.

### 7.4 File save design

Extend `files.py` with an explicit save path rather than reusing read-only helpers.

Requirements:

- Validate path and root with the same no-follow, fd-relative rules.
- Require a regular existing file for overwrite saves. Creating new files is not required by M2; if added, it must be separately reviewed and tested.
- Require `base_sha256` from the last read. Hash the current file immediately before conflict handling.
- Enforce `max_save_body` and the existing per-file byte limit.
- Validate that the body is a JSON object, `content` is a string, and all unknown fields are rejected.
- Encode as UTF-8 and reject content that cannot be represented.
- Preserve the existing file mode. Do not change ownership.
- Write to a temporary file in the same directory using `O_CREAT | O_EXCL | O_NOFOLLOW` with a random name.
- Write all bytes, `fsync` the temporary file, close, and atomically `os.replace` onto the target.
- Recheck the target's expected hash and path identity immediately before replacement.
- `fsync` the directory where supported.
- Verify the final file hash after replacement.
- Never write through a symlink. Never follow a replaced path component.
- Never stage, unstage, or commit the file.

Conflict behavior:

- If the current hash differs from `base_sha256`, return `409 file_conflict` and write nothing.
- If the client explicitly sends `resolution: "overwrite"`, re-read and hash once more immediately before replacement. This is an intentional user override, not a silent clobber.
- Document the remaining narrow TOCTOU window honestly: Python has no portable atomic compare-and-swap for file contents. The preview/conflict check and final recheck minimize it, but cannot eliminate a hostile local writer racing the final rename. The UI must not claim perfect exclusion.

### 7.5 Restore design

Restore is a delta operation, not a repository reset.

For a checkpoint, identify:

- The base tree at checkpoint creation.
- The checkpoint target tree.
- The current worktree file state.
- The user's current index entries, read without mutation.
- The current branch/HEAD state.

Correctness rule:

> A path is part of the restore only when the checkpoint target differs from the checkpoint base. Unchanged files are never rewritten, even if they differ in the current worktree.

This avoids reverting unrelated edits made after the checkpoint. It also means a checkpoint does not represent "make everything look exactly like this snapshot" unless the user explicitly asks for that later feature.

For each delta path, classify:

- **Clean:** current worktree content equals the checkpoint base (or the path is absent consistently with the base). Safe to apply.
- **Staged user change:** the index differs from the checkpoint base. Preserve the index; treat as a conflict if applying would make the index/worktree relationship misleading or destructive.
- **Unstaged user modification:** current worktree differs from both base and target. Conflict unless explicitly overwritten.
- **Untracked:** current file is untracked. Conflict if restore would create or delete it; explicit opt-in required.
- **Deleted:** target deletes the path but the user has a replacement or modification. Conflict unless explicitly overwritten.
- **Binary:** include in affected-files list and manifest, but do not render raw content. Restore may proceed only with explicit per-path opt-in.
- **Unsupported:** symlink, gitlink/submodule, non-UTF-8 path, or other non-regular entry. Report and exclude from M2 restore.
- **Unmerged index:** block the entire restore with a clear message; do not attempt to resolve merges.

Preview:

- Read-only and side-effect free.
- Return a bounded affected-file list with action (`create`, `update`, `delete`, `skip`), conflict reason, and whether user opt-in is required.
- Show the exact unified diff for text files that fit the limit.
- Refuse the preview if the diff cannot be represented within limits, rather than silently truncating a safety decision.
- Compute a preview token over: checkpoint ID, current HEAD, index fingerprint, worktree fingerprints for affected paths, selected paths, diff hash, and expiry.
- Do not create the pre-restore checkpoint during preview.

Execution:

1. Validate and consume/recheck the preview token.
2. Recheck HEAD, index fingerprint, and affected worktree hashes.
3. Reject if the preview is expired, stale, incomplete, or has unresolved conflicts.
4. Create a pre-restore checkpoint. If this fails, stop before writing anything.
5. For each approved path, materialize the target blob using `git cat-file` with the appropriate filters, in a bounded manner. Do not use `git checkout`.
6. Write using the same same-directory temp-file and atomic-replace rules as save.
7. For deletions, verify the current hash matches the preview expectation before unlinking.
8. Verify each written blob with `git hash-object` or SHA-256 as appropriate.
9. On a per-path failure, stop applying that path, continue or stop according to a documented policy, and return `restore_partial_failure` with exact results.
10. Keep the pre-restore checkpoint regardless of partial failure.
11. Record a restore event with checkpoint IDs, paths, and outcomes. Do not record file contents.
12. Never touch the real index, HEAD, branch, or refs other than the new hidden checkpoint ref.

Restore must be serialized per project (or globally) so two restores cannot interleave. Use the existing lock patterns or a dedicated lock; do not rely on UI state.

---

## 8. Editor, Frontend, and Asset Plan

### 8.1 CodeMirror pin

Use CodeMirror 5, not CodeMirror 6, because M2 has no build step and the project must remain installable without npm.

Proposed pin:

- Version: `5.65.21`
- License: MIT
- npm tarball: `https://registry.npmjs.org/codemirror/-/codemirror-5.65.21.tgz`
- Registry integrity: `sha512-6teYk0bA0nR3QP0ihGMoxuKzpl5W80FpnHpBJpgy66NK3cZv5b/d/HY8PnRvfSsCG1MTfr92u2WUl+wT0E40mQ==`
- Registry shasum: `cacf320606c5450ad3b3da34bb9c666afec21068`

These values were checked against the npm registry while preparing this review. Reverify them when acquiring the tarball, and record the actual SHA-256 of the acquired archive in the vendor manifest.

Vendoring rules:

- Acquire the published tarball once, inspect its contents, and copy only the needed built files. Do not install npm packages into the repository.
- Place assets under `web/vendor/codemirror/`.
- Include the upstream `LICENSE` and attribution in `web/vendor/`.
- Include `web/vendor/MANIFEST.json` with package name, version, license, upstream URL, archive hashes, acquisition date, and the list of vendored files with their SHA-256 values.
- Add `web/vendor/README.md` explaining provenance, scope, and how to update the pin.
- Do not load from a CDN at runtime. No network request is required to render the editor.
- Keep the CSP strict. If a CodeMirror feature requires inline styles, handle it through local stylesheets or document a narrowly scoped CSP change for review. Prefer no CSP relaxation.

Add explicit `STATIC_FILES` entries for every shipped JS, CSS, license, and manifest path. Avoid a catch-all static directory handler.

### 8.2 Editor behavior

- Replace or supplement the read-only `<pre>` viewer with one CodeMirror instance.
- Supported M2 language modes should be a small, explicitly tested set (at minimum plain text and one common mode such as Python or JavaScript). Do not claim broad language support.
- Read-only mode for binary, oversized, unsupported-encoding, or non-regular files.
- Track the loaded content, loaded `sha256`, and dirty state.
- Warn on navigation away while dirty.
- Save is explicit; no autosave in M2.
- On save conflict, preserve the user's buffer and present:
  - Reload from disk (discard local edits only after confirmation).
  - Overwrite deliberately (explicit `resolution: "overwrite"`).
  - Cancel.
- After a successful save, update the loaded hash and clear dirty state only if the buffer still matches what was saved.
- Poll or re-stat a bounded set of open files periodically, plus on window focus, to detect external changes. Do not claim real-time agent awareness.
- If the file changed externally while clean, offer reload. If dirty, show a conflict warning.
- The agent-aware warning is a hook: when M3 later signals a write, the editor can warn that an agent may have changed the file. M2 itself runs no agent and must not imply otherwise.

### 8.3 Git and checkpoint UI

Minimal M2 UI:

- Branch/HEAD indicator and a bounded status list.
- Recent-log list.
- Diff viewer: narrow affected-file list plus bounded unified diff.
- Checkpoint creation with optional label.
- Checkpoint list with kind, time, label, base SHA, and file count.
- Restore preview dialog: affected paths, action, conflict reason, diff, and explicit per-path opt-in for conflicts.
- Restore confirmation requiring the preview token and explicit approval. No one-click restore.
- Restore result panel listing successes, skips, and failures.
- Empty/unavailable states for non-repositories, unsupported roots, no commits, oversized diffs, and stale previews.

Keep the existing event/status area intact. Add new modules rather than turning `app.js` into one large file if the existing structure supports splitting cleanly. Follow the current plain-JS module/script conventions; do not introduce a framework or bundler.

### 8.4 Events

Publish events for:

- `checkpoint.created`
- `checkpoint.restored` with per-path outcome counts
- `editor.external_change` if the server can detect it during a stat/save conflict

Events must contain no file contents. Existing SSE replay and ordering behavior must be preserved.

---

## 9. Required M1 Test Adaptations

M1 tests are not to be weakened. M2 intentionally changes two contracts, so the following narrow edits are required:

1. `tests/test_db.py::test_schema_and_secure_file_modes`
   - Replace the hard-coded `PRAGMA user_version == 1` assertion with equality to `SCHEMA_VERSION`.
   - The point of the test is that initialization sets the current schema version, not that the version remains forever 1.
2. `tests/test_db.py::test_newer_schema_is_rejected`
   - Use `SCHEMA_VERSION + 1` rather than hard-coded `2`.
   - This keeps the "newer than supported" behavior meaningful after the version bump.
3. `tests/test_http.py::test_file_limits_and_read_only_routes`
   - The assertion that `PUT file` must return 405 is intentionally superseded by the M2 save endpoint.
   - Remove only the `("PUT", "file")` expectation that a valid save-shaped request is rejected. Keep assertions that unsupported methods on other resources still return 405.
   - Keep the binary 415 and oversized 413 assertions unchanged.
   - Rename the test to reflect method boundaries, for example `test_file_limits_and_method_boundaries`.
   - Add new save tests elsewhere rather than overloading this M1 test.

Everything else in M1 must remain intact: auth failures, Host/Origin/CSRF rejection, path traversal, symlink escape, read-only project removal behavior, SSE replay, persistence, schema-newer rejection, and file limits.

The M2 completion report must call out these test changes explicitly so reviewers can confirm no security assertion was lost.

---

## 10. Test Plan

### 10.1 `tests/test_editor.py`

Asset and offline behavior:

- Vendored files exist under `web/vendor/`.
- License notice and manifest are served or present as required.
- `MANIFEST.json` version/hashes match the vendored files.
- The UI references local assets only; a scan catches CDN or external script/style URLs.
- New static assets are served with expected content types and security headers.
- Every vendored path is in the static whitelist; unknown vendor paths are 404.

Save behavior:

- Successful save changes bytes, returns new hash/mtime/size, and preserves mode.
- Save with stale `base_sha256` returns 409 and leaves the file byte-identical.
- Explicit overwrite resolution succeeds only after conflict detection.
- Missing or malformed `content`, unknown fields, wrong body type, and oversized bodies are rejected without writes.
- Symlink, traversal, non-regular, unregistered project, and root-change cases are rejected without writes.
- UTF-8 content round-trips, including multibyte characters and newline preservation.
- Binary/unsupported files are not editable.
- A write failure leaves no temporary file behind and does not replace the target.
- Save does not stage or alter the Git index.
- External change between read and save is detected.
- If practical, simulate the final recheck race and document the limitation rather than asserting impossible atomicity.

Editor state/UI tests can be limited to what the existing test harness can exercise without a browser framework. Prefer server/API tests for safety and keep any JS checks static and deterministic.

### 10.2 `tests/test_git.py`

- Non-Git project returns `not_repository`/`available: false` without crashing.
- Git root equals project root: available.
- Project subdirectory of a Git repo: `not_repository_root`.
- Unborn repository: status/log/diff are safe and empty rather than errors.
- Status reports staged, unstaged, untracked, deleted, renamed, and binary entries.
- Status handles spaces and newlines in paths via `-z` parsing.
- Log is bounded and ordered newest first.
- Diff covers worktree, staged, a specific path, binary, deleted, and oversized cases.
- All Git calls terminate on timeout and do not emit unbounded output.
- Git invocation does not use shell interpolation.
- Git operations do not mutate index, refs, branch, or worktree.

### 10.3 `tests/test_checkpoints.py`

Checkpoint creation:

- Creates a hidden ref and DB row under the expected naming scheme.
- Does not change the user's index bytes/state, HEAD, branch, or worktree.
- Captures tracked and untracked non-ignored files.
- Excludes ignored files and documents that behavior.
- Handles unborn repositories.
- Handles binary files in the manifest without embedding contents.
- Enforces file-count and byte limits.
- Fails cleanly for unsupported paths and cleans temporary files.
- Label validation and event emission.
- Immutable refs: no duplicate overwrite.

Restore matrix, at minimum:

- Staged changes.
- Unstaged changes.
- Untracked files.
- Modified files.
- Deleted files.
- Binary files.
- No-commit repository.
- Create/update/delete deltas.
- Unchanged path with unrelated later edits is not rewritten.
- Unrelated user changes survive restore.
- Conflict requires per-path opt-in; unresolved conflict blocks execution.
- Staged user changes are preserved and the index is byte-for-byte/state-for-state unchanged.
- Untracked collision is not overwritten without explicit opt-in.
- Deletion only occurs when expected hash matches the preview.
- Preview is read-only; no pre-restore checkpoint is created during preview.
- Preview lists all affected files and exact bounded diff.
- Expired token, stale worktree, stale index, changed HEAD, changed path selection, and replayed token are rejected.
- Pre-restore checkpoint exists before writes and remains after partial failure.
- Restore writes verified content and reports per-path results.
- Partial failure returns the documented error and recovery point.
- Unsupported symlink/gitlink/submodule/non-UTF-8 path is reported and not restored.
- Unmerged index blocks restore.
- Restore never uses destructive checkout/reset and never moves HEAD or the branch.
- Restore is serialized; concurrent restores do not interleave.

Test fixture support:

- Extend `tests/__init__.py` with a temporary Git repository helper, or add a separate test-only helper module.
- Fixtures should support unborn repos, staged/unstaged/untracked states, binary files, weird path names, hooks that would fail if invoked, and a local identity independent of global Git config.
- Assertions comparing index/worktree state should use mechanical snapshots (`git ls-files --stage -z`, file hashes, refs, HEAD) rather than only checking a single file.

### 10.4 Regression suite

Run:

```sh
python3 -m unittest tests.test_editor tests.test_git tests.test_checkpoints -v
python3 -m unittest tests.test_security tests.test_paths tests.test_db tests.test_events tests.test_http -v
```

If lint/type tooling exists, run it. If no project command exists, do not invent one; report what was run.

---

## 11. Risks and Mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Restore rewrites unrelated user work | Data loss | Delta-only restore; preview; per-path conflicts; pre-restore checkpoint; atomic writes |
| Checkpoint creation mutates the real index | User state corruption | `GIT_INDEX_FILE` on every checkpoint Git call; before/after state assertions |
| Save clobbers an external edit | Data loss | Required base hash; 409 conflict; explicit overwrite; narrow final recheck; honest TOCTOU disclosure |
| Git command hangs or floods output | Server unavailable/OOM | Timeouts, bounded output, bounded entries, argument lists |
| Git root is above project root | Actions touch unrelated files | Require project root == top level; otherwise disable Git/checkpoints |
| Unsupported symlinks/submodules | Incorrect restore | Detect, report, exclude from M2 restore |
| Large/binary diff overwhelms UI | Poor UX/resource exhaustion | Bounded preview; refuse unreviewable diff; no raw binary rendering |
| Hidden refs accumulate forever | Disk growth | Document retention; no automatic GC in M2; expose size/count; future cleanup |
| Ignored files are absent from checkpoints | User surprise | Clear UI/documentation; checkpoints cover non-ignored files only |
| Stale preview token | Restoring wrong state | Bind hashes/HEAD/index/selection/diff; short TTL; recheck at execution |
| Partial restore leaves mixed state | Confusion | Per-path results; keep pre-restore checkpoint; explicit recovery instructions |
| M1 test edits hide a regression | Security regression | Narrow, documented changes; retain all security assertions; review diff |
| CodeMirror asset drift | Supply-chain risk | Pin version/integrity; vendor manifest; license; local-only loading; review archive |

Additional design limitations to disclose:

- Local hostile processes can still race file writes; M2 minimizes but cannot eliminate this.
- Git's clean filters/smudge filters may produce content that differs from the raw worktree. Restoration must use the same filter path and verify the resulting blob; tests should cover a configured filter if practical, or document the limitation.
- Files that cannot be represented as UTF-8 are not editable or text-diffable.
- M2 has no agent execution, so "agent-aware" means detection/warning plumbing only.

---

## 12. Implementation Sequence

1. Add the schema v2 migration, checkpoints table, and narrow `test_db` adjustments. Confirm M1 DB tests pass.
2. Add `AppError.details`, new limits, and save-body handling without changing existing endpoint behavior.
3. Implement safe file stat/save in `files.py`; add route handling and editor API tests.
4. Vendor CodeMirror, add manifest/license, extend the static whitelist, and add asset tests. Integrate the editor UI and conflict states.
5. Implement `git_service.py` with bounded invocation, status/log/diff, no-commit handling, and root-restriction tests.
6. Integrate Git UI and diff viewer.
7. Implement checkpoint creation with a temporary index and hidden refs; add preservation tests.
8. Implement checkpoint listing/detail and preview generation with token/state binding.
9. Implement restore execution with pre-restore checkpoint, atomic writes, conflict opt-in, and partial-failure reporting.
10. Add the full restore matrix, unsupported-path tests, and UI approval flow.
11. Run M2 and M1 suites, inspect the M1 test diff for lost assertions, and complete manual acceptance.
12. Update documentation only where required by M2 (vendor provenance, checkpoint limitations, restore behavior).

Do not begin M3 work until M2 passes and is reviewed.

---

## 13. Completion Checklist

- [ ] M2 deliverables implemented within scope.
- [ ] No M3 agent/PTY/terminal/search functionality added.
- [ ] CodeMirror vendored, pinned, licensed, offline, and manifest-verified.
- [ ] Save is hash-guarded, atomic, mode-preserving, and does not touch Git state.
- [ ] Git status/log/diff are bounded and safe for unborn repositories.
- [ ] Checkpoint creation preserves the real index and worktree.
- [ ] Preview is read-only, complete, bounded, and token-bound.
- [ ] Restore requires explicit approval and per-path conflict opt-in.
- [ ] Pre-restore checkpoint is created before writes and retained on failure.
- [ ] Unrelated changes and staged state are preserved.
- [ ] Full restore matrix passes.
- [ ] M2 test command passes.
- [ ] M1 test command passes with only the documented adjustments.
- [ ] Documentation states limitations: Git-root-only, ignored files, unsupported paths, binary preview, hostile local race, no GC.
- [ ] No secrets, generated caches, temporary indexes, or npm artifacts are committed.

---

## 14. Open Questions for Approval

1. **M1 test adjustments:** Accept the narrow `test_db` version assertions and the `PUT file` method-boundary change, with all security assertions retained?
2. **Git root restriction:** Require the registered project root to equal the Git top level, or support subdirectory projects with an explicit reduced Git feature set?
3. **Restore semantics:** Confirm delta-only restore (apply what the checkpoint changed; never rewrite unrelated current files) as the M2 contract.
4. **Unsupported paths:** Confirm symlinks, gitlinks/submodules, and non-UTF-8 paths are detected and excluded from M2 restore rather than supported.
5. **Oversized previews:** Confirm that an unreviewable diff refuses restore instead of truncating the safety preview.
6. **Ignored files:** Confirm checkpoints exclude ignored files in M2.
7. **CodeMirror acquisition:** Approve downloading the pinned npm tarball once for vendoring, with hash verification and no package installation.
8. **Checkpoint retention:** Confirm no automatic GC in M2 and document manual retention expectations.
