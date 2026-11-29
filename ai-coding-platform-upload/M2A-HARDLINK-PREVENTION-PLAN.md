# M2A Hardlink Prevention Plan

Date: 2026-10-31

## Threat model
- Attacker is a local process running as the **same effective UID** as the server (same-user attacker). This matches the project threat model in the audit ("same-user threat model", "hostile same-user writer").
- Goal: create an additional hardlink to the replacement file inode before it becomes the target file, so the link receives the new contents.
- Target: `ProjectFiles.save_text_file()` replaces an existing regular file via `os.replace()` from a temp file created in the same directory.
- Existing protections: root/ancestor path revalidation before `os.replace()`, temp in target dir with `O_CREAT|O_EXCL|O_NOFOLLOW` mode 0600, metadata applied and verified, extended attribute checks, `st_nlink == 1` required on original target, and post-replacement verification (now includes independent `st_nlink == 1` check added in hardlink fix).
- Current failure mode: hardlink created between metadata application and replacement verification can survive replacement; detection happens after `os.replace()`, so replacement has already occurred and an outside link can receive new contents.

## Root cause
- `os.replace()` makes the temp inode the target via rename/replace. A process with write permission to the target directory and access to the temp inode (via `/proc/self/fd/<fd>`, `linkat` with directory fds, or if it can obtain a directory handle to the temp directory) can `link()` the temp inode before or during the window after metadata is set but before replacement completes, or to the target after replacement.
- The temp file is created in the **same directory** as the target (`_create_temp(parent_fd, parts[:-1])` uses `dir_fd=parent_fd`) so that `os.replace()` can use directory fds and fsync the directory. Creating it in the same directory is necessary for atomic replace and to avoid EXDEV across filesystems, but it also makes the inode hardlinkable by any process with search/write access to that directory.
- Same-UID processes are not prevented from creating hardlinks on Linux/POSIX in general (hardlinks are a directory operation). There is no standard POSIX mechanism to "lock" an inode against hardlink creation by other processes except by restricting directory permissions or using unprivileged features that are not universally available/safe here.
- Post-replacement verification cannot undo `os.replace()`; it can only detect and report failure (and the new contents may already be visible via an existing link).

## Evaluated approaches
| Approach | Prevention/Detection | Atomicity | Portability | Notes |
|---|---|---|---|---|
| **O_TMPFILE** (Linux, O_TMPFILE on a directory fd) | Prevention possible in some flows: create unnamed file in directory, write/metadata, then `linkat` from `/proc/self/fd/<fd>` to final name or use `renameat2` with `RENAME_WHITEOUT`/other; or `linkat(fd, "", dirfd, name, AT_EMPTY_PATH)`. An attacker cannot hardlink an unnamed inode until it is linked into the namespace. | Good if using `linkat` with `AT_EMPTY_PATH` to install atomically, or careful rename. | Linux-specific. Filesystems must support O_TMPFILE. | On Linux you can do `fd = open(dir, O_RDWR|O_TMPFILE, 0600)`, write, fchmod/fchown, fsync, then `linkat(fd, "", target_dirfd, target_name, AT_EMPTY_PATH)`. The inode has no directory entry until `linkat` with `AT_EMPTY_PATH`; once linked, it has nlink>=1 and can be hardlinked by others. Also can use `rename` from `/proc/self/fd/<fd>` in some cases (EXDEV issues). Cannot prevent hardlinking *after* it becomes linked. |
| **Create temp in private/unlinked directory** | Prevention of cross-directory hardlinking is not the issue; attacker with access to target dir can link. If temp is in unlinked dir, attacker cannot link via target dir to the temp, but attacker can still create hardlinks in the target dir or use directory handles. Also cannot `os.replace()` across directories if EXDEV. | EXDEV breaks atomic replace. | Portable in principle but breaks atomicity. | Tested: creating in unlinked dir makes subsequent operations fail or EXDEV; not viable for same-dir atomic replace. |
| **linkat from /proc/self/fd to target in different dir** | Not useful for placing into target dir atomically; EXDEV possible. | Poor. | Linux-specific. | Not suitable. |
| **renameat2 with RENAME_EXCHANGE/RENAME_NOREPLACE** | Can help with atomic swap/exchange but does not prevent another process from hardlinking the inode. | Some atomicity benefits but different semantics. | Linux-specific, not portable. | Does not solve the race. |
| **Descriptor-only operations / never expose inode** | Cannot; to become the target file it must appear in the directory. Once in the directory, any process with write access to that directory can create additional hardlinks (same UID). | N/A. | N/A. | Fundamental POSIX limitation for same-user directory-writable processes. |
| **Restrict directory permissions** | If target directory were not writable by attacker, attacker cannot hardlink. But the same user runs both processes in this threat model; permissions cannot prevent same UID. Also directory is the project root (user-controlled). | N/A. | Portable. | Not effective against same-UID attacker. |
| **chattr +i / immutable (Linux)** | Makes file immutable; cannot modify or replace, cannot create hardlinks in some cases? Hardlink creation requires directory write; immutability affects the file. Not a general solution, requires privileges, not portable. | Breaks intended save behavior. | Linux-specific, often requires CAP_LINUX_IMMUTABLE or root. | Not viable. |
| **Check nlink after install + verify content** | Detection only (current approach + enhancement). Cannot prevent. | No effect on atomicity. | Portable. | What we just implemented. |
| **Copy-in-place / overwrite in place** | Different atomicity guarantees, still vulnerable to hardlinks/races. | Worse. | Portable. | Not better. |

### Key findings
- **Complete prevention is NOT possible against another process running under the same UID** on standard Linux/POSIX filesystems. A same-UID process with write access to the directory containing the file can create hardlinks at any time (via `link()`/`linkat()`). Directory permissions do not protect against the owner.
- O_TMPFILE prevents hardlinking while the file is unnamed, but **once the inode is linked into the directory namespace (via `linkat(AT_EMPTY_PATH)`) it becomes linkable by others**. The installation step (`linkat` with `AT_EMPTY_PATH` to place into target directory) creates the first directory entry but does not make the inode "hardlink-proof"; after installation it has nlink>=1 and is subject to hardlink creation by processes with directory write permission.
- Therefore prevention is impossible under the stated same-UID threat model. The only viable approaches are: (1) detection after installation (current fix), (2) attempt to minimize window, (3) change threat model/permissions, (4) document limitation clearly.

## Recommended implementation
Since complete prevention is impossible, implement a **defense-in-depth** strategy that minimizes the window and makes detection robust, while being explicit about limitations.

### Recommended design (pragmatic, safe)
1. **Keep current approach but minimize window**: Create temp in same dir, write, apply metadata, fsync temp, capture identity, close temp fd if possible, revalidate target, `os.replace()` using revalidated dir fds, fsync dir, verify replacement.
2. **Add detection enhancements** (already done): Independent `st_nlink == 1` check in `_verify_replacement()` after `fstat()`. This is detection, not prevention.
3. **Consider O_TMPFILE for Linux** (optional optimization): Create unnamed temp via `O_TMPFILE`, write/metadata/fsync, then install with `linkat(fd, "", parent_fd, final_name, AT_EMPTY_PATH)`. This prevents hardlinking during write/metadata phase, but does **not** prevent hardlinking after installation. The race window moves to after `linkat` returns. Also need to handle filesystems without O_TMPFILE support (fallback to current approach). This is a partial improvement, not prevention.
4. **Do not attempt unsafe rollback**: If hardlink detected post-replacement, report `file_write_failed` as now done; do not unlink attacker links or try to restore old content.
5. **Document threat model**: Clearly state same-UID limitation.

### Exact files that would change (if implementing O_TMPFILE fallback)
If we want to try O_TMPFILE as a hardening measure:
- `ai_platform/files.py`: Add helper to create temp via O_TMPFILE with fallback to current `_create_temp()`. Modify `save_text_file()` to handle O_TMPFILE fd (which has no name in directory) and use `linkat(AT_EMPTY_PATH)` for installation or `rename` from `/proc/self/fd/<fd>` if needed. Need to handle `os.link` with `src_dir_fd` and empty name, and `AT_EMPTY_PATH`. Also need to ensure metadata/verification work the same way.
- `tests/test_editor.py`: Add tests for O_TMPFILE path if used, and ensure fallback works.

**Note**: This is hardening, not prevention. The race still exists after installation.

### Required regression tests
Keep existing tests and add:
- `test_save_rejects_hardlink_added_to_temp_before_verification` (already added) - detects hardlink after replacement.
- `test_save_rejects_hardlink_added_after_replacement` (already tested via probe) - detection still works; verify behavior.
- Consider test for O_TMPFILE path if implemented.

### Atomicity and crash-recovery implications
- Current approach: temp + `os.replace()` with dir fds gives atomic replace on same filesystem. Crash before replace leaves temp or original; crash during replace leaves either old or new (POSIX rename/replace guarantees). Crash after replace leaves new content.
- O_TMPFILE + `linkat(AT_EMPTY_PATH)`: `linkat` with `AT_EMPTY_PATH` is atomic for installation; similar atomicity properties. Crash before installation leaves unnamed file (will be cleaned up if fd closed, but fd must be managed). Crash after installation similar to replace.
- No rollback mechanism is safe or complete under concurrent modification; explicit "no rollback" is correct.

### Remaining limitations
- **Same-UID attacker can hardlink after installation**: Impossible to prevent.
- **Same-UID attacker can hardlink during installation window**: If using O_TMPFILE, window moves to after `linkat`; cannot eliminate.
- **Directory write access required**: Attacker needs write access to target directory - same user has this.
- **Platform differences**: O_TMPFILE support varies; need fallback.
- **No way to revoke existing hardlinks**: Once created, they persist.

## Clear PASS/FAIL criteria
**PASS criteria (for a prevention claim):**
- No hardlink can be created to the replacement inode before it becomes the target file, even by same-UID process with directory write access.
- Atomicity preserved.
- No security regression.

**FAIL criteria:**
- Any approach that only detects after replacement and claims prevention.
- Any approach that requires root/privileges.
- Any approach that breaks atomic replace or weakens containment.

**Verdict:** Complete prevention is **NOT POSSIBLE** under the current same-UID threat model. The correct response is detection (implemented) with clear documentation of the residual race. O_TMPFILE can reduce the pre-installation window but does not eliminate the post-installation race.
