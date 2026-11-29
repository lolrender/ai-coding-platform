# M2 Safety Addendum — Required Decisions Before Implementation

**Status:** Review required. No M2 implementation is approved by this document alone.

**Scope:** Editor, Git status/diff, checkpoints, and guarded restore. No AI execution, terminal, PTY, or additional engines. Keep the application lightweight for a 4 GB Chromebook.

## 1. Git subprocess safety

A temporary Git index protects the user's real index only when every relevant operation uses it. It does not prevent repository configuration from triggering external programs.

### Required safeguards

- Invoke Git with an argument array, never through a shell.
- Use a controlled environment, disable system/global configuration where practical, disable pagers and prompts, and apply strict timeouts and output limits.
- Explicitly disable Git filesystem monitoring and external diff/text-conversion behavior where supported.
- Never invoke repository hooks intentionally. Disable hooks for operations that support a hook-path override, including reference updates.
- Never assume that `git add` is safe: clean filters and other repository-configured behavior may execute external programs.
- Do not use checkout, reset, merge, or restore commands that could overwrite working files or move the user's branch.
- Use only Git operations whose behavior is understood and tested. If a command cannot be shown to meet these requirements, do not use it.

### Preferred checkpoint strategy

1. Read supported regular files through validated filesystem paths.
2. Hash and store their raw bytes without Git clean filters.
3. Construct Git trees using explicitly supplied blob IDs and file modes rather than staging files with `git add`.
4. Create checkpoint commits and hidden refs using controlled Git invocations.
5. Verify that the real index, HEAD, branch, and working-tree files remain unchanged.

Git object creation and hidden checkpoint refs are intentional changes to Git's object database and private ref namespace. They must not alter ordinary branches, the index, or user files.

Git status and diff must also be reviewed for possible external-command execution. Use structured status output, disable external diff and text conversion, and never trust repository configuration merely because a command is read-only.

**Blocker:** If the implementation cannot demonstrate that its Git operations avoid unintended external program execution, disable the affected Git/checkpoint feature until a safe narrower design is available.

## 2. Checkpoint fidelity

### What a checkpoint captures

A checkpoint represents the supported, non-ignored working-tree files as they existed when the snapshot was taken. It records raw file bytes, supported file modes, and a manifest.

It does **not** claim to capture the Git index as a restorable snapshot.

- Staged changes are represented by the current working-tree bytes, not by the staged blob.
- Unstaged changes are represented by the current working-tree bytes.
- An untracked, non-ignored regular file is included.
- Ignored files are excluded and must be disclosed in the UI.
- Symlinks, gitlinks/submodules, special files, and unsupported path encodings must be explicitly reported. A snapshot must not be labelled complete if any in-scope content was skipped.
- If unsupported content prevents a trustworthy snapshot, fail checkpoint creation or clearly mark the checkpoint incomplete and prohibit restoring it.

### Pre-restore recovery point

Before any restore writes occur, create a checkpoint of the current supported working-tree bytes. It can recover those bytes later, but it cannot by itself reconstruct the user's exact staged/unstaged distinction or restore the index.

The index must remain unchanged during checkpoint creation and restore. If a restore changes a working-tree file that is staged, the resulting difference between the index and working tree must be explained in the preview.

## 3. Restore correctness

Each checkpoint records:

- **Base tree:** the repository tree at checkpoint creation, normally the then-current HEAD tree; an unborn repository uses an empty base tree.
- **Target tree:** the snapshot of supported working-tree files at checkpoint creation.

The restore delta is the set of supported paths whose target state differs from their base state. This includes additions, modifications, and deletions.

For each affected path, compare the base, target, current index entry, and current working-tree state.

- If the current state has changed since the checkpoint's base in a way that could be overwritten, classify the path as a conflict.
- Unrelated paths outside the restore delta must never be rewritten.
- Conflicts require explicit approval for each path. A general “restore all” action must not silently authorize conflicting overwrites.
- Untracked collisions, staged changes, modified files, and deletions require clear per-path preview information.
- Unmerged index state blocks restore until resolved.
- Unsupported files and paths are not restored.
- The implementation must never reset the index or move HEAD or the current branch.

If the restore cannot distinguish safely between the checkpoint's changes and unrelated user work, it must stop rather than guess.

## 4. Restore preview and approval

A preview must be read-only. It must list every affected path, its proposed action, conflict status, and the exact diff or an explicit indication that the change cannot be safely previewed.

The preview token must:

1. Be generated using a cryptographically secure random source.
2. Be short-lived and usable only once.
3. Be bound to the project and checkpoint identity.
4. Record the current HEAD, index fingerprint, affected-path fingerprints, selected paths, and preview-diff hash.
5. Expire after a short configured interval, such as five minutes.
6. Be invalidated after use, expiration, or any relevant state change.

Immediately before execution, recompute the relevant state and verify every binding. Reject the operation if HEAD, the index, any affected path, the selected path set, the checkpoint, or the preview diff has changed.

A stale preview requires a new preview and fresh approval. Do not silently refresh a stale preview and proceed.

Oversized diffs must not be silently truncated while still allowing approval. Refuse the restore until the change can be reviewed safely.

## 5. Filesystem and atomic-operation safety

- Resolve all paths against the registered project root and reject traversal outside it.
- Reject symlink traversal and unsupported special files.
- Use directory-relative filesystem operations and no-follow protections where supported.
- Before writing, verify the expected file identity and content hash.
- Write to a unique temporary file in the same directory, preserve the supported file mode, flush it as appropriate, and atomically replace the target.
- Verify the resulting content and report any verification failure.
- Before deletion, revalidate the path and expected content. Never delete a path that no longer matches the preview's expected state.
- Clean up temporary files after failures where safe.
- Report each successful and failed path. If a multi-file restore partially fails, retain the pre-restore checkpoint and clearly explain how to recover.

Atomic rename helps prevent partially written files, but it does not provide a portable atomic compare-and-swap against concurrent file changes. A process running as the same local user may still race the final validation and operation. Document this limitation honestly and minimize the race window.

If safe path validation or deletion cannot be guaranteed for a particular case, refuse that operation rather than following or deleting an uncertain path.

## 6. Required tests

### Git external-command safety

- Configure a clean filter that would create a marker file if invoked; checkpoint creation must not invoke it.
- Configure a smudge filter and verify that snapshot/restore operations do not invoke it.
- Configure an external diff driver and text-conversion driver that would create marker files; Git diff must not invoke them.
- Configure filesystem monitoring and hooks that would create marker files; relevant operations must not invoke them.
- Verify that Git calls do not use shell interpolation, remain bounded, and do not alter the ordinary branch, HEAD, index, or working-tree files unexpectedly.

### Checkpoint fidelity

- Compare raw bytes before and after checkpoint creation, including binary files and UTF-8 files with different newline sequences.
- Verify staged, unstaged, deleted, and untracked states.
- Verify index contents and state are unchanged after checkpoint creation.
- Verify ignored files are excluded and disclosed.
- Verify symlinks and unsupported entries are reported and cannot silently produce a supposedly complete snapshot.
- Verify unborn repositories are handled safely.

### Restore safety

- Test additions, modifications, deletions, staged changes, unstaged changes, untracked collisions, and binary files.
- Verify unrelated edits survive restore.
- Verify conflicts require explicit per-path approval.
- Verify index state is preserved.
- Verify preview expiration, replay, changed HEAD, changed index, changed files, changed checkpoint, and changed selections all invalidate approval.
- Verify failed writes and deletions are reported, post-operation verification catches mismatches, and partial restores retain a recovery checkpoint.
- Verify path traversal, symlink swaps, and unsupported paths are rejected.
- Mechanically compare file hashes, index entries, HEAD, branch refs, and relevant files before and after operations.

## 7. Implementation gate

Do not begin M2 implementation until these decisions are reflected in a coherent plan and the unsafe cases are addressed.

Keep M2 limited to the editor, safe file saving, bounded Git inspection, checkpoints, and guarded restore. Do not add terminal or AI execution.

If a requirement cannot be implemented and tested safely, mark it as a blocker and narrow the feature rather than promising a guarantee the implementation cannot provide.

### Remaining blockers to resolve

- Demonstrate safe Git invocation against repository-configured external behaviors.
- Define exactly how unsupported files affect checkpoint completeness.
- Finalize the conflict rules for staged paths and unrelated edits.
- Validate the preview-token invalidation design and filesystem race protections.
- Review the tests and implementation plan before approving code changes.

## 8. Final M2 contract

- A checkpoint snapshots supported, non-ignored working-tree files as raw bytes. It does not snapshot or restore the Git index.
- Checkpoint creation must preserve the real index, HEAD, ordinary refs, branch, and working-tree files.
- Restore applies only the delta between the checkpoint base and target. Paths outside that delta are never written or deleted.
- If the index entry or working-tree state for an affected path differs from the expected base state, treat it as a conflict and require explicit per-path approval.
- The real index must remain unchanged during restore. If a restored working-tree file differs from its staged index entry afterward, show that consequence in the preview and result.
- The pre-restore checkpoint protects supported working-tree bytes only; it does not recover the prior staged/unstaged distinction.
- If any affected path cannot be previewed or restored safely, refuse that path or the entire operation before making changes. Never silently truncate a diff and continue.
- Do not use `git add` to construct snapshots. Use raw-byte objects and explicitly constructed trees, or block checkpoint implementation until external-command safety is demonstrated.
- Unsupported symlinks, special files, gitlinks/submodules, and non-UTF-8 paths must be explicitly reported. Never claim full recovery coverage for a snapshot that omits relevant content.
- All M2 implementation and acceptance tests must preserve M1 behavior and security checks. No terminal or AI execution is in scope.
