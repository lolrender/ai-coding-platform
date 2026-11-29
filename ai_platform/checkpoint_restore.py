from __future__ import annotations

import difflib
import errno
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .checkpoints import CheckpointService, _valid_oid
from .config import Config
from .db import Database
from .projects import ProjectStore
from .security import AppError, relative_parts
from .workspaces import _open_absolute_directory

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOATIME", 0)
_CHUNK = 64 * 1024


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _state_identity(info: os.stat_result) -> dict[str, int]:
    return {
        "dev": info.st_dev,
        "ino": info.st_ino,
        "mode": info.st_mode,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
        "nlink": info.st_nlink,
        "uid": info.st_uid,
    }


class CheckpointRestoreService:
    """Preview-token guarded, delta-only restore that never writes the Git index."""

    def __init__(
        self,
        projects: ProjectStore,
        database: Database,
        config: Config,
        checkpoints: CheckpointService,
    ) -> None:
        self.projects = projects
        self.database = database
        self.config = config
        self.checkpoints = checkpoints
        self.runner = checkpoints.runner
        # Checkpoint creation and restore share one reentrant project lock so a
        # manual snapshot cannot capture a half-applied multi-file restore.
        self._locks = checkpoints._locks
        self._recover_interrupted_executions()

    def _recover_interrupted_executions(self) -> None:
        # The platform server holds a single-instance data-directory lock. Any
        # execution left active when a new service is constructed was interrupted.
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, result_json FROM checkpoint_restore_previews WHERE state = 'executing'"
            ).fetchall()
            for row in rows:
                try:
                    result = json.loads(row["result_json"]) if row["result_json"] else {}
                except (TypeError, json.JSONDecodeError):
                    result = {}
                if not isinstance(result, dict):
                    result = {}
                prior_phase = result.get("phase")
                result["phase_before_interruption"] = prior_phase
                result["status"] = "interrupted"
                result["phase"] = "interrupted"
                recovery_id = result.get("pre_restore_checkpoint_id")
                recovery_row = connection.execute(
                    "SELECT status FROM checkpoints WHERE id = ?",
                    (recovery_id,),
                ).fetchone() if isinstance(recovery_id, str) else None
                recovery_available = recovery_row is not None and recovery_row["status"] == "complete"
                result["recovery_checkpoint_available"] = recovery_available
                result["files_may_have_changed"] = bool(
                    result.get("files_may_have_changed") or prior_phase == "applying"
                    or result.get("next_path")
                )
                result["recovery_required"] = recovery_available or result["files_may_have_changed"]
                result["message"] = (
                    "The server stopped during checkpoint restoration. Inspect the listed paths and use the pre-restore checkpoint if recovery is needed."
                )
                connection.execute(
                    "UPDATE checkpoint_restore_previews SET state = 'failed', result_json = ? WHERE id = ? AND state = 'executing'",
                    (_json(result), row["id"]),
                )

    def _lock_for(self, project_id: str) -> threading.RLock:
        return self._locks[project_id]

    def _git(self, root: Path, args: list[str], *, max_bytes: int | None = None) -> bytes:
        result = self.runner.run(
            root,
            args,
            max_bytes=max_bytes if max_bytes is not None else self.config.max_git_output_bytes,
        )
        if result.truncated:
            raise AppError(413, "restore_git_output_too_large", "Git returned more data than the restore safety limit permits.")
        if result.returncode != 0:
            raise AppError(409, "restore_git_state_unavailable", "The repository state could not be verified safely.")
        return result.stdout

    def _tree_entries(self, root: Path, tree_oid: str, object_format: str) -> dict[str, dict[str, str]]:
        output = self._git(
            root,
            ["ls-tree", "-r", "-z", "--full-tree", tree_oid],
            max_bytes=self.config.max_git_output_bytes,
        )
        entries: dict[str, dict[str, str]] = {}
        for record in output.split(b"\0"):
            if not record:
                continue
            try:
                metadata, raw_path = record.split(b"\t", 1)
                raw_mode, raw_type, raw_oid = metadata.split(b" ", 2)
                path = raw_path.decode("utf-8", "strict")
            except (ValueError, UnicodeDecodeError) as exc:
                raise AppError(409, "restore_tree_unsupported", "A checkpoint tree contains a path that cannot be restored safely.") from exc
            parts = relative_parts(path, self.config.max_path_length)
            if not parts or "/".join(parts) != path:
                raise AppError(409, "restore_tree_unsupported", "A checkpoint tree contains an unsafe path.")
            mode = raw_mode.decode("ascii", "strict")
            kind = raw_type.decode("ascii", "strict")
            oid = _valid_oid(raw_oid, object_format)
            if kind not in ("blob", "commit") or mode not in ("100644", "100755", "120000", "160000"):
                raise AppError(409, "restore_tree_unsupported", "A checkpoint tree contains an unsupported entry type.")
            if kind == "commit" and mode != "160000":
                raise AppError(409, "restore_tree_unsupported", "A checkpoint tree contains an invalid gitlink.")
            if kind == "blob" and mode == "160000":
                raise AppError(409, "restore_tree_unsupported", "A checkpoint tree contains an invalid blob mode.")
            if path in entries:
                raise AppError(409, "restore_tree_invalid", "A checkpoint tree contains duplicate paths.")
            entries[path] = {"mode": mode, "type": kind, "oid": oid}
        return entries

    def _index_file_signature(self, root: Path) -> dict[str, Any]:
        raw = self._git(root, ["rev-parse", "--git-path", "index"], max_bytes=4096)
        if not raw.endswith(b"\n"):
            raise AppError(409, "restore_git_state_unavailable", "The Git index path could not be verified.")
        raw_path = raw[:-1]
        if not raw_path or b"\n" in raw_path or b"\0" in raw_path:
            raise AppError(409, "restore_git_state_unavailable", "The Git index path is invalid.")
        path = Path(os.fsdecode(raw_path))
        if not path.is_absolute():
            path = root / path
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return {"path": os.path.abspath(path), "missing": True}
        except OSError as exc:
            raise AppError(409, "restore_git_state_unavailable", "The Git index file could not be inspected safely.") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise AppError(409, "restore_git_state_unavailable", "The Git index file has unsafe type, ownership, or permissions.")
        return {
            "path": os.path.abspath(path),
            "missing": False,
            "dev": info.st_dev,
            "ino": info.st_ino,
            "mode": info.st_mode,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "ctime_ns": info.st_ctime_ns,
            "uid": info.st_uid,
        }

    def _repository_guard(self, root: Path, object_format: str) -> dict[str, Any]:
        head_result = self.runner.run(root, ["rev-parse", "--verify", "--quiet", "HEAD"], max_bytes=128)
        if head_result.truncated:
            raise AppError(409, "restore_git_state_unavailable", "HEAD could not be verified.")
        if head_result.returncode == 0:
            head = _valid_oid(head_result.stdout, object_format)
        elif head_result.returncode == 1:
            head = None
        else:
            raise AppError(409, "restore_git_state_unavailable", "HEAD could not be verified.")
        branch_result = self.runner.run(root, ["symbolic-ref", "--quiet", "HEAD"], max_bytes=4096)
        if branch_result.truncated or branch_result.returncode not in (0, 1):
            raise AppError(409, "restore_git_state_unavailable", "The current branch could not be verified.")
        branch = branch_result.stdout.decode("utf-8", "strict").strip() if branch_result.returncode == 0 else None
        return {
            "head": head,
            "branch": branch,
            "index_file_signature": self._index_file_signature(root),
        }

    def _repository_state(self, root: Path, object_format: str) -> dict[str, Any]:
        head_result = self.runner.run(root, ["rev-parse", "--verify", "--quiet", "HEAD"], max_bytes=128)
        if head_result.truncated:
            raise AppError(409, "restore_git_state_unavailable", "HEAD could not be verified.")
        if head_result.returncode == 0:
            head = _valid_oid(head_result.stdout, object_format)
        elif head_result.returncode == 1:
            head = None
        else:
            raise AppError(409, "restore_git_state_unavailable", "HEAD could not be verified.")
        branch_result = self.runner.run(root, ["symbolic-ref", "--quiet", "HEAD"], max_bytes=4096)
        if branch_result.truncated or branch_result.returncode not in (0, 1):
            raise AppError(409, "restore_git_state_unavailable", "The current branch could not be verified.")
        branch = branch_result.stdout.decode("utf-8", "strict").strip() if branch_result.returncode == 0 else None
        index_signature_before = self._index_file_signature(root)
        index_bytes = self._git(root, ["ls-files", "--stage", "-z"])
        index_debug = self._git(root, ["ls-files", "--debug", "-z"])
        index_signature_after = self._index_file_signature(root)
        if index_signature_before != index_signature_after:
            raise AppError(409, "restore_git_state_unavailable", "The Git index changed while its preview fingerprint was being captured.")
        index_fingerprint = hashlib.sha256(
            len(index_bytes).to_bytes(8, "big") + index_bytes
            + len(index_debug).to_bytes(8, "big") + index_debug
        ).hexdigest()
        index_file_signature = index_signature_after
        index: dict[str, dict[str, str]] = {}
        unmerged: list[str] = []
        for record in index_bytes.split(b"\0"):
            if not record:
                continue
            try:
                metadata, raw_path = record.split(b"\t", 1)
                raw_mode, raw_oid, raw_stage = metadata.split(b" ", 2)
                path = raw_path.decode("utf-8", "strict")
                mode = raw_mode.decode("ascii", "strict")
                oid = _valid_oid(raw_oid, object_format)
                stage = int(raw_stage)
            except (ValueError, UnicodeDecodeError) as exc:
                raise AppError(409, "restore_index_invalid", "The Git index could not be parsed safely.") from exc
            if stage:
                unmerged.append(path)
            elif path in index:
                raise AppError(409, "restore_index_invalid", "The Git index contains duplicate stage-zero entries.")
            else:
                index[path] = {"mode": mode, "oid": oid}
        return {
            "head": head,
            "branch": branch,
            "index_sha256": index_fingerprint,
            "index_file_signature": index_file_signature,
            "index": index,
            "unmerged": sorted(set(unmerged)),
        }

    def _open_root(self, root: Path) -> int:
        fd = -1
        try:
            fd = _open_absolute_directory(root, preserve_atime=True)
            opened = os.fstat(fd)
            path_info = os.lstat(root)
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            raise AppError(409, "restore_project_changed", "The registered project root cannot be opened safely.") from exc
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(path_info.st_mode)
            or stat.S_ISLNK(path_info.st_mode)
            or (opened.st_dev, opened.st_ino) != (path_info.st_dev, path_info.st_ino)
            or opened.st_uid != os.geteuid()
            or opened.st_mode & 0o022
        ):
            os.close(fd)
            raise AppError(409, "restore_project_unsafe", "The registered project root changed or has unsafe permissions.")
        return fd

    @staticmethod
    def _root_identity(info: os.stat_result) -> dict[str, int]:
        # Directory mtime/ctime change as restored files are added or removed.
        return {"dev": info.st_dev, "ino": info.st_ino, "mode": info.st_mode, "uid": info.st_uid}

    def _verify_root_identity(self, root: Path, root_fd: int, expected: dict[str, int]) -> None:
        try:
            opened = self._root_identity(os.fstat(root_fd))
            path_info = os.lstat(root)
            named = self._root_identity(path_info)
        except OSError as exc:
            raise AppError(409, "restore_project_changed", "The registered project root changed during restore.") from exc
        if not stat.S_ISDIR(path_info.st_mode) or stat.S_ISLNK(path_info.st_mode) or opened != expected or named != expected:
            raise AppError(409, "restore_project_changed", "The registered project root changed during restore.")

    def _open_parent(self, root_fd: int, parts: tuple[str, ...]) -> tuple[int | None, list[dict[str, int]], str | None]:
        fd = os.dup(root_fd)
        chain: list[dict[str, int]] = []
        try:
            for part in parts[:-1]:
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    os.close(fd)
                    fd = -1
                    return None, chain, "missing_parent"
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)):
                    os.close(fd)
                    fd = -1
                    return None, chain, "unsafe_parent"
                try:
                    next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except OSError as exc:
                    os.close(fd)
                    fd = -1
                    raise AppError(409, "restore_path_unsafe", "A parent directory changed during safe access.") from exc
                try:
                    opened = os.fstat(next_fd)
                except OSError as exc:
                    os.close(next_fd)
                    os.close(fd)
                    fd = -1
                    raise AppError(409, "restore_path_unsafe", "A parent directory could not be verified safely.") from exc
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    os.close(next_fd)
                    os.close(fd)
                    fd = -1
                    return None, chain, "changed_parent"
                chain.append({"dev": opened.st_dev, "ino": opened.st_ino, "mode": opened.st_mode})
                os.close(fd)
                fd = next_fd
            return fd, chain, None
        except BaseException:
            if fd >= 0:
                os.close(fd)
            raise

    def _capture_path(
        self,
        root_fd: int,
        path: str,
        object_format: str,
        *,
        include_data: bool = False,
    ) -> tuple[dict[str, Any], bytes | None]:
        parts = relative_parts(path, self.config.max_path_length)
        if not parts or "/".join(parts) != path:
            raise AppError(400, "restore_invalid_path", "A restore path is invalid.")
        parent_fd, parents, problem = self._open_parent(root_fd, parts)
        if parent_fd is None:
            if problem == "missing_parent":
                return ({
                    "kind": "absent",
                    "parents": parents,
                    "missing_parents": list(parts[len(parents):-1]),
                }, None)
            return ({"kind": "unsupported", "reason": problem, "parents": parents}, None)
        try:
            name = parts[-1]
            try:
                before_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return ({"kind": "absent", "parents": parents}, None)
            if not stat.S_ISREG(before_path.st_mode):
                reason = "symlink" if stat.S_ISLNK(before_path.st_mode) else "special_file"
                return ({"kind": "unsupported", "reason": reason, "identity": _state_identity(before_path), "parents": parents}, None)
            if (
                before_path.st_uid != os.geteuid()
                or before_path.st_nlink != 1
                or before_path.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                or before_path.st_mode & 0o022
            ):
                return ({"kind": "unsupported", "reason": "unsafe_file_metadata", "identity": _state_identity(before_path), "parents": parents}, None)
            if before_path.st_size > self.config.restore_max_file_bytes:
                return ({"kind": "unsupported", "reason": "file_too_large", "identity": _state_identity(before_path), "parents": parents}, None)
            try:
                file_fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                raise AppError(409, "restore_path_changed", "An affected file changed before it could be opened.", {"path": path}) from exc
            try:
                before_fd = os.fstat(file_fd)
                if _state_identity(before_fd) != _state_identity(before_path):
                    raise AppError(409, "restore_path_changed", "An affected file changed while it was being inspected.", {"path": path})
                try:
                    if os.listxattr(file_fd):
                        return ({"kind": "unsupported", "reason": "extended_attributes", "identity": _state_identity(before_fd), "parents": parents}, None)
                except OSError as exc:
                    if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                        raise AppError(409, "restore_path_unsafe", "File metadata could not be inspected safely.", {"path": path}) from exc
                digest = hashlib.sha256()
                git_digest = hashlib.new(object_format)
                git_digest.update(b"blob " + str(before_fd.st_size).encode("ascii") + b"\0")
                chunks: list[bytes] | None = [] if include_data and before_fd.st_size <= self.config.restore_max_file_bytes else None
                total = 0
                while True:
                    chunk = os.read(file_fd, _CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.config.workspace_max_bytes:
                        raise AppError(409, "restore_path_changed", "An affected file grew beyond the restore inspection limit during preview.", {"path": path})
                    digest.update(chunk)
                    git_digest.update(chunk)
                    if chunks is not None:
                        if total <= self.config.restore_max_file_bytes:
                            chunks.append(chunk)
                        else:
                            chunks = None
                after_fd = os.fstat(file_fd)
                if _state_identity(after_fd) != _state_identity(before_fd) or total != before_fd.st_size:
                    raise AppError(409, "restore_path_changed", "An affected file changed while it was being inspected.", {"path": path})
                try:
                    after_path = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except OSError as exc:
                    raise AppError(409, "restore_path_changed", "An affected file disappeared or changed during inspection.", {"path": path}) from exc
                if _state_identity(after_path) != _state_identity(before_fd):
                    raise AppError(409, "restore_path_changed", "An affected file was replaced while it was being inspected.", {"path": path})
                state = {
                    "kind": "file",
                    "mode": "100755" if before_fd.st_mode & 0o111 else "100644",
                    "sha256": digest.hexdigest(),
                    "git_oid": git_digest.hexdigest(),
                    "size": total,
                    "identity": _state_identity(before_fd),
                    "parents": parents,
                }
                return state, b"".join(chunks) if chunks is not None else None
            finally:
                os.close(file_fd)
        finally:
            os.close(parent_fd)

    @staticmethod
    def _tree_state(entry: dict[str, str] | None) -> dict[str, str] | None:
        if entry is None:
            return None
        if entry["type"] != "blob" or entry["mode"] not in ("100644", "100755"):
            return {"mode": entry["mode"], "oid": entry["oid"], "type": entry["type"]}
        return {"mode": entry["mode"], "oid": entry["oid"], "type": "blob"}

    @staticmethod
    def _matches_tree(current: dict[str, Any], tree: dict[str, str] | None) -> bool:
        if tree is None:
            return current.get("kind") == "absent"
        return (
            tree.get("type") == "blob"
            and current.get("kind") == "file"
            and current.get("mode") == tree.get("mode")
            and current.get("git_oid") == tree.get("oid")
        )

    def _blob(self, root: Path, oid: str) -> bytes:
        return self._git(
            root,
            ["cat-file", "blob", oid],
            max_bytes=self.config.restore_max_file_bytes,
        )

    def _diff(self, path: str, before: bytes | None, after: bytes | None) -> tuple[str | None, bool]:
        old = before or b""
        new = after or b""
        if b"\0" in old or b"\0" in new:
            return None, True
        try:
            old_text = old.decode("utf-8", "strict")
            new_text = new.decode("utf-8", "strict")
        except UnicodeDecodeError:
            return None, True
        if old.count(b"\n") + new.count(b"\n") > 20_000:
            raise AppError(413, "restore_diff_too_complex", "The selected file has too many lines for a bounded review preview.")
        lines = difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"current/{path}",
            tofile=f"checkpoint/{path}",
        )
        parts: list[str] = []
        total = 0
        for line in lines:
            total += len(line.encode("utf-8"))
            if total > self.config.max_diff_bytes:
                raise AppError(413, "restore_preview_too_large", "The complete restore diff exceeds the review limit; no truncated preview was created.")
            parts.append(line)
        return "".join(parts), False

    def _validate_path_list(self, value: object, label: str, *, required: bool) -> list[str]:
        if not isinstance(value, list) or (required and not value) or len(value) > self.config.restore_max_paths:
            raise AppError(400, "restore_invalid_selection", f"{label} must be a non-empty list of supported project paths.")
        result: list[str] = []
        seen: set[str] = set()
        for path in value:
            if not isinstance(path, str):
                raise AppError(400, "restore_invalid_selection", f"{label} contains an invalid path.")
            parts = relative_parts(path, self.config.max_path_length)
            if not parts or "/".join(parts) != path or path in seen:
                raise AppError(400, "restore_invalid_selection", f"{label} contains an invalid or duplicate path.")
            seen.add(path)
            result.append(path)
        return sorted(result)

    def preview(
        self,
        project_id: str,
        checkpoint_id: str,
        selected_paths: object,
        overwrite_conflicts: object,
    ) -> dict[str, Any]:
        selected = self._validate_path_list(selected_paths, "selected_paths", required=False)
        overwrite = self._validate_path_list(overwrite_conflicts, "overwrite_conflicts", required=False)
        if not set(overwrite).issubset(selected):
            raise AppError(400, "restore_invalid_selection", "Conflict approvals must be selected restore paths.")
        with self._lock_for(project_id):
            checkpoint = self.checkpoints.get(project_id, checkpoint_id)
            if checkpoint["status"] != "complete":
                raise AppError(409, "restore_checkpoint_incomplete", "Incomplete checkpoints cannot be restored.")
            project = self.projects.require(project_id)
            root = Path(project.path)
            if root.resolve(strict=True).as_posix() != project.path:
                raise AppError(409, "restore_project_changed", "The registered project root is no longer canonical.")
            object_format = checkpoint["object_format"]
            base_entries = self._tree_entries(root, checkpoint["base_tree_sha"], object_format)
            target_entries = self._tree_entries(root, checkpoint["target_tree_sha"], object_format)
            delta = sorted(
                path for path in set(base_entries) | set(target_entries)
                if self._tree_state(base_entries.get(path)) != self._tree_state(target_entries.get(path))
            )
            if not delta:
                raise AppError(409, "restore_no_changes", "This checkpoint contains no restorable changes relative to its base.")
            if not selected:
                selected = delta
            if len(selected) > self.config.restore_max_paths:
                raise AppError(413, "restore_selection_too_large", "The restore preview contains too many paths; select a smaller subset.")
            if not set(selected).issubset(delta):
                raise AppError(400, "restore_invalid_selection", "The selected paths are not all part of this checkpoint's restore delta.")
            repo_state = self._repository_state(root, object_format)
            if repo_state["unmerged"]:
                raise AppError(409, "restore_unmerged_index", "Resolve all unmerged Git index entries before restoring.", {"paths": repo_state["unmerged"][:100]})
            root_fd = self._open_root(root)
            try:
                root_identity = self._root_identity(os.fstat(root_fd))
                total_current_bytes = 0
                total_target_bytes = 0
                path_rows: list[dict[str, Any]] = []
                path_fingerprints: dict[str, dict[str, Any]] = {}
                diff_bytes = 0
                for path in selected:
                    base = self._tree_state(base_entries.get(path))
                    target = self._tree_state(target_entries.get(path))
                    if (base is not None and base.get("type") != "blob") or (target is not None and target.get("type") != "blob"):
                        path_rows.append({
                            "path": path, "action": "unsupported", "status": "not_restorable",
                            "reason": "symlink_or_gitlink", "conflict": False, "diff": None,
                        })
                        continue
                    current, current_data = self._capture_path(root_fd, path, object_format, include_data=True)
                    path_fingerprints[path] = current
                    if current.get("kind") == "absent":
                        current_data = b""
                    if current.get("kind") != "file" and current.get("kind") != "absent":
                        path_rows.append({
                            "path": path, "action": "unsupported", "status": "not_restorable",
                            "reason": current.get("reason", current.get("kind")),
                            "conflict": False, "diff": None,
                        })
                        continue
                    if current.get("kind") == "file":
                        total_current_bytes += current.get("size", 0)
                        if total_current_bytes > self.config.restore_max_total_bytes:
                            raise AppError(413, "restore_selection_too_large", "The selected current files exceed the total restore inspection limit.")
                    index = repo_state["index"].get(path)
                    worktree_matches_base = self._matches_tree(current, base)
                    worktree_matches_target = self._matches_tree(current, target)
                    index_matches_target = (
                        (index is None and target is None)
                        or (
                            index is not None and target is not None
                            and index.get("mode") == target.get("mode")
                            and index.get("oid") == target.get("oid")
                        )
                    )
                    index_effect = None
                    if not index_matches_target:
                        if worktree_matches_target:
                            if target is None and index is not None:
                                index_effect = "The working-tree file is already absent; the existing Git index entry remains unchanged."
                            elif target is not None and index is None:
                                index_effect = "The working-tree file already matches this checkpoint and remains untracked because the Git index has no entry."
                            elif target is not None and index is not None:
                                index_effect = "The Git index entry remains unchanged and differs from the working-tree file, which already matches this checkpoint."
                        elif target is None and index is not None:
                            index_effect = "The Git index entry will remain unchanged; deleting this working-tree file will leave an unstaged deletion relative to the index."
                        elif target is not None and index is None:
                            index_effect = "The Git index has no entry for this path; the restored file will remain untracked."
                        elif target is not None and index is not None:
                            index_effect = "The Git index entry will remain unchanged; the restored working-tree file will differ from it, creating an unstaged working-tree change."
                    index_matches_base = (
                        (index is None and base is None)
                        or (
                            index is not None and base is not None
                            and index.get("mode") == base.get("mode")
                            and index.get("oid") == base.get("oid")
                        )
                    )
                    reasons: list[str] = []
                    if not index_matches_base:
                        reasons.append("staged")
                    if not worktree_matches_base and not worktree_matches_target:
                        reasons.append("untracked_collision" if base is None else "unstaged")
                    if target is not None:
                        target_size = int(self._git(root, ["cat-file", "-s", target["oid"]], max_bytes=64).strip())
                        if target_size > self.config.restore_max_file_bytes:
                            path_rows.append({
                                "path": path, "action": "unsupported", "status": "not_restorable",
                                "reason": "checkpoint_file_too_large", "conflict": bool(reasons),
                                "conflict_reasons": reasons, "base": base, "target": target,
                                "current": {"mode": current.get("mode"), "sha256": current.get("sha256"), "size": current.get("size")},
                                "diff": None,
                            })
                            continue
                        total_target_bytes += target_size
                        if total_target_bytes > self.config.restore_max_total_bytes:
                            raise AppError(413, "restore_selection_too_large", "The selected checkpoint files exceed the total restore size limit.")
                        target_data = self._blob(root, target["oid"])
                    else:
                        target_data = None
                    if current.get("kind") == "file" and current.get("size", 0) > self.config.restore_max_file_bytes:
                        path_rows.append({
                            "path": path, "action": "unsupported", "status": "not_restorable",
                            "reason": "current_file_too_large", "conflict": bool(reasons), "conflict_reasons": reasons,
                            "current": {"mode": current.get("mode"), "sha256": current.get("sha256"), "size": current.get("size")},
                            "base": base, "target": target, "diff": None,
                        })
                        continue
                    if current_data is None:
                        path_rows.append({
                            "path": path, "action": "unsupported", "status": "not_restorable",
                            "reason": "current_file_unavailable_for_preview", "conflict": bool(reasons), "conflict_reasons": reasons,
                            "base": base, "target": target, "diff": None,
                        })
                        continue
                    diff, binary = self._diff(path, current_data, target_data)
                    if binary:
                        reasons.append("binary")
                    if diff is not None:
                        diff_bytes += len(diff.encode("utf-8"))
                        if diff_bytes > self.config.max_diff_bytes:
                            raise AppError(413, "restore_preview_too_large", "The complete restore preview exceeds the review limit; no truncated preview was created.")
                    conflict = bool(reasons) and not worktree_matches_target
                    status = "already_target" if worktree_matches_target else ("conflict" if conflict else "clean")
                    action = "delete" if target is None else ("write" if not worktree_matches_target else "none")
                    path_rows.append({
                        "path": path, "action": action, "status": status,
                        "conflict": conflict, "conflict_reasons": reasons,
                        "base": base, "index": index, "current": {
                            "kind": current.get("kind"), "mode": current.get("mode"),
                            "sha256": current.get("sha256"), "size": current.get("size"),
                        },
                        "target": target, "diff": diff, "binary": binary,
                        "index_effect": index_effect,
                    })
                conflicts = sorted(row["path"] for row in path_rows if row.get("conflict"))
                if not set(overwrite).issubset(conflicts):
                    raise AppError(400, "restore_invalid_conflict_approval", "Conflict approvals must match paths classified as conflicts.")
                if any(row["status"] == "not_restorable" for row in path_rows):
                    # A preview may show unsupported paths, but execution is refused if any remain selected.
                    pass
                diff_payload = _json(path_rows)
                diff_hash = hashlib.sha256(diff_payload.encode("utf-8")).hexdigest()
                token = secrets.token_urlsafe(32)
                preview_id = secrets.token_hex(16)
                expires = time.time() + self.config.restore_preview_ttl_seconds
                payload = {
                    "project_id": project_id,
                    "checkpoint_id": checkpoint_id,
                    "expires_at": expires,
                    "checkpoint_commit_sha": checkpoint["checkpoint_commit_sha"],
                    "base_tree_sha": checkpoint["base_tree_sha"],
                    "target_tree_sha": checkpoint["target_tree_sha"],
                    "object_format": object_format,
                    "head": repo_state["head"],
                    "branch": repo_state["branch"],
                    "index_sha256": repo_state["index_sha256"],
                    "index_file_signature": repo_state["index_file_signature"],
                    "root_identity": root_identity,
                    "selected_paths": selected,
                    "overwrite_conflicts": overwrite,
                    "path_fingerprints": path_fingerprints,
                    "preview_diff_sha256": diff_hash,
                    "paths": path_rows,
                }
                payload["payload_hmac_sha256"] = hmac.new(
                    token.encode("ascii"),
                    _json(payload).encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                with self.database.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    now = time.time()
                    connection.execute(
                        "UPDATE checkpoint_restore_previews SET state = 'expired' WHERE state = 'pending' AND expires_at <= ?",
                        (now,),
                    )
                    cutoff = now - 86400
                    connection.execute(
                        "DELETE FROM checkpoint_restore_previews WHERE state IN ('consumed', 'expired') AND expires_at < ?",
                        (cutoff,),
                    )
                    old_failures = connection.execute(
                        "SELECT id, result_json FROM checkpoint_restore_previews WHERE state = 'failed' AND expires_at < ?",
                        (cutoff,),
                    ).fetchall()
                    for failed_row in old_failures:
                        try:
                            failed_result = json.loads(failed_row["result_json"]) if failed_row["result_json"] else {}
                        except (TypeError, json.JSONDecodeError):
                            failed_result = {}
                        if not isinstance(failed_result, dict):
                            failed_result = {}
                        # Keep every failed operation that may need a recovery checkpoint.
                        if not failed_result.get("recovery_checkpoint_available") and not failed_result.get("files_may_have_changed"):
                            connection.execute(
                                "DELETE FROM checkpoint_restore_previews WHERE id = ? AND state = 'failed'",
                                (failed_row["id"],),
                            )
                    pending = connection.execute(
                        """SELECT
                               COUNT(*) AS total_count,
                               COALESCE(SUM(CASE WHEN project_id = ? THEN 1 ELSE 0 END), 0) AS project_count
                           FROM checkpoint_restore_previews
                           WHERE (state = 'pending' AND expires_at > ?) OR state = 'executing'""",
                        (project_id, now),
                    ).fetchone()
                    if pending["project_count"] >= self.config.restore_max_pending_previews_per_project:
                        raise AppError(429, "restore_preview_project_limit", "This project has too many pending restore previews.")
                    if pending["total_count"] >= self.config.restore_max_pending_previews_total:
                        raise AppError(429, "restore_preview_limit", "The platform has too many pending restore previews.")
                    connection.execute(
                        """INSERT INTO checkpoint_restore_previews (
                            id, token_sha256, project_id, checkpoint_id, created_at,
                            expires_at, state, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)""",
                        (
                            preview_id, hashlib.sha256(token.encode("ascii")).hexdigest(),
                            project_id, checkpoint_id, _now_text(), expires, _json(payload),
                        ),
                    )
                return {
                    "preview_id": preview_id,
                    "preview_token": token,
                    "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat().replace("+00:00", "Z"),
                    "project_id": project_id,
                    "checkpoint_id": checkpoint_id,
                    "selected_paths": selected,
                    "overwrite_conflicts": overwrite,
                    "conflicts_requiring_explicit_approval": conflicts,
                    "paths": path_rows,
                    "preview_diff_sha256": diff_hash,
                    "index_preserved": True,
                    "head_preserved": True,
                    "warning": "The pre-restore checkpoint protects supported working-tree bytes only; it does not preserve the staged/unstaged distinction or restore the Git index.",
                }
            finally:
                os.close(root_fd)

    def _mark_preview(self, preview_id: str, state: str, result: dict[str, Any] | None = None) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE checkpoint_restore_previews SET state = ?, result_json = ? WHERE id = ?",
                (state, _json(result) if result is not None else None, preview_id),
            )

    def _record_progress(self, preview_id: str, result: dict[str, Any]) -> None:
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE checkpoint_restore_previews SET result_json = ? WHERE id = ? AND state = 'executing'",
                (_json(result), preview_id),
            )
            if cursor.rowcount != 1:
                raise AppError(500, "restore_journal_unavailable", "Restore progress could not be recorded durably.")

    def list_recovery_operations(self, project_id: str) -> list[dict[str, Any]]:
        self.projects.require(project_id)
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id, checkpoint_id, created_at, state, result_json
                   FROM checkpoint_restore_previews
                   WHERE project_id = ? AND state IN ('executing', 'failed')
                     AND result_json IS NOT NULL
                   ORDER BY created_at DESC, id DESC LIMIT 20""",
                (project_id,),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                try:
                    result = json.loads(row["result_json"])
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(result, dict):
                    continue
                recovery_id = result.get("pre_restore_checkpoint_id")
                if not recovery_id and result.get("status") not in {"interrupted"}:
                    continue
                recovery_available = False
                if isinstance(recovery_id, str):
                    checkpoint = connection.execute(
                        "SELECT status FROM checkpoints WHERE id = ? AND project_id = ?",
                        (recovery_id, project_id),
                    ).fetchone()
                    recovery_available = (
                        checkpoint is not None and checkpoint["status"] == "complete"
                        and result.get("recovery_checkpoint_available", True) is not False
                    )
                results.append({
                    "preview_id": row["id"],
                    "checkpoint_id": row["checkpoint_id"],
                    "created_at": row["created_at"],
                    "state": row["state"],
                    "result": result,
                    "recovery_checkpoint_available": recovery_available,
                })
        return results

    @staticmethod
    def _state_matches_expected(
        current: dict[str, Any],
        expected: dict[str, Any],
        path: str,
        created_directories: dict[str, dict[str, int]],
    ) -> bool:
        current_core = {key: value for key, value in current.items() if key not in {"parents", "missing_parents"}}
        expected_core = {key: value for key, value in expected.items() if key not in {"parents", "missing_parents"}}
        if current_core != expected_core:
            return False
        expected_parents = expected.get("parents", [])
        current_parents = current.get("parents", [])
        if len(current_parents) < len(expected_parents) or current_parents[:len(expected_parents)] != expected_parents:
            return False
        parts = path.split("/")
        expected_missing = expected.get("missing_parents", [])
        if expected_missing != list(parts[len(expected_parents):-1]):
            return False
        if current.get("missing_parents", []) != list(parts[len(current_parents):-1]):
            return False
        for index in range(len(expected_parents), len(current_parents)):
            relative_directory = "/".join(parts[:index + 1])
            known = created_directories.get(relative_directory)
            actual = current_parents[index]
            if known is None or any(actual.get(key) != known.get(key) for key in ("dev", "ino", "mode")):
                return False
        return True

    def _cleanup_created_directories(
        self,
        created: list[tuple[int, str, int, int, str]],
        *,
        remove: bool,
    ) -> None:
        for parent_fd, name, device, inode, _relative_directory in reversed(created):
            if remove:
                try:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (device, inode):
                        os.rmdir(name, dir_fd=parent_fd)
                        try:
                            os.fsync(parent_fd)
                        except OSError:
                            pass
                except OSError:
                    # A non-empty, replaced, or otherwise uncertain directory is left untouched.
                    pass
            os.close(parent_fd)

    def _create_missing_parent_directories(
        self,
        root_fd: int,
        parts: tuple[str, ...],
        expected: dict[str, Any],
        created_directories: dict[str, dict[str, int]],
    ) -> tuple[int, list[dict[str, int]], list[tuple[int, str, int, int, str]]]:
        expected_existing = expected.get("parents", [])
        expected_missing = expected.get("missing_parents", [])
        if expected_missing != list(parts[len(expected_existing):-1]):
            raise AppError(409, "restore_preview_corrupt", "The missing parent directory plan is invalid.")
        fd = os.dup(root_fd)
        chain: list[dict[str, int]] = []
        created: list[tuple[int, str, int, int, str]] = []
        try:
            for index, part in enumerate(parts[:-1]):
                try:
                    info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                    exists = True
                except FileNotFoundError:
                    info = None
                    exists = False
                if index < len(expected_existing):
                    expected_info = expected_existing[index]
                    if (
                        not exists
                        or not stat.S_ISDIR(info.st_mode)
                        or (info.st_dev, info.st_ino, info.st_mode)
                        != (expected_info["dev"], expected_info["ino"], expected_info["mode"])
                    ):
                        raise AppError(409, "restore_preview_stale", "A parent directory changed after preview.")
                else:
                    relative_directory = "/".join(parts[:index + 1])
                    if exists:
                        known = created_directories.get(relative_directory)
                        if (
                            known is None
                            or (info.st_dev, info.st_ino, info.st_mode)
                            != (known.get("dev"), known.get("ino"), known.get("mode"))
                        ):
                            raise AppError(409, "restore_preview_stale", "A previously missing parent directory appeared after preview.")
                    else:
                        try:
                            os.mkdir(part, 0o700, dir_fd=fd)
                        except FileExistsError as exc:
                            raise AppError(409, "restore_preview_stale", "A parent directory appeared during restore.") from exc
                        info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                        created.append((os.dup(fd), part, info.st_dev, info.st_ino, relative_directory))
                        created_directories[relative_directory] = {
                            "dev": info.st_dev, "ino": info.st_ino, "mode": info.st_mode,
                        }
                        os.fsync(fd)
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                ):
                    raise AppError(409, "restore_path_unsafe", "A restore parent directory has unsafe ownership or permissions.")
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                opened = os.fstat(next_fd)
                if (opened.st_dev, opened.st_ino, opened.st_mode) != (info.st_dev, info.st_ino, info.st_mode):
                    os.close(next_fd)
                    raise AppError(409, "restore_path_stale", "A parent directory changed during restore.")
                chain.append({"dev": opened.st_dev, "ino": opened.st_ino, "mode": opened.st_mode})
                os.close(fd)
                fd = next_fd
            return fd, chain, created
        except BaseException:
            if fd >= 0:
                os.close(fd)
            self._cleanup_created_directories(created, remove=True)
            for _fd, _name, _device, _inode, relative_directory in created:
                created_directories.pop(relative_directory, None)
            raise

    def _apply_one(
        self,
        root: Path,
        root_fd: int,
        path: str,
        target: dict[str, str] | None,
        expected: dict[str, Any],
        object_format: str,
        created_directories: dict[str, dict[str, int]],
    ) -> dict[str, Any]:
        current, _ = self._capture_path(root_fd, path, object_format, include_data=False)
        if not self._state_matches_expected(current, expected, path, created_directories):
            raise AppError(409, "restore_path_stale", "An affected path changed immediately before restore.", {"path": path})
        expected = current
        if target is None and current.get("kind") == "absent":
            return {"path": path, "status": "already_target", "action": "delete"}
        parts = relative_parts(path, self.config.max_path_length)
        created_parent_fds: list[tuple[int, str, int, int, str]] = []
        if target is not None and current.get("kind") == "absent" and current.get("missing_parents"):
            parent_fd, parent_chain, created_parent_fds = self._create_missing_parent_directories(
                root_fd, parts, expected, created_directories
            )
            current_after_directories, _ = self._capture_path(root_fd, path, object_format, include_data=False)
            if (
                current_after_directories.get("kind") != "absent"
                or current_after_directories.get("parents") != parent_chain
                or current_after_directories.get("missing_parents")
            ):
                os.close(parent_fd)
                self._cleanup_created_directories(created_parent_fds, remove=True)
                for _fd, _name, _device, _inode, relative_directory in created_parent_fds:
                    created_directories.pop(relative_directory, None)
                raise AppError(409, "restore_path_stale", "A restore path changed while its parent directories were created.", {"path": path})
            expected_after_directories = {"kind": "absent", "parents": parent_chain}
        else:
            parent_fd, parents, problem = self._open_parent(root_fd, parts)
            if parent_fd is None:
                raise AppError(409, "restore_path_unsafe", "A restore parent directory is no longer safe.", {"path": path, "reason": problem})
            expected_after_directories = expected

        installed = False
        temp_name: str | None = None
        temp_exists = False
        try:
            name = parts[-1]
            if target is None:
                if current.get("kind") == "absent":
                    return {"path": path, "status": "already_target", "action": "delete"}
                current_again, _ = self._capture_path(root_fd, path, object_format, include_data=False)
                if current_again != expected:
                    raise AppError(409, "restore_path_stale", "An affected file changed immediately before deletion.", {"path": path})
                os.unlink(name, dir_fd=parent_fd)
                os.fsync(parent_fd)
                if self._capture_path(root_fd, path, object_format)[0].get("kind") != "absent":
                    raise OSError("delete verification failed")
                return {"path": path, "status": "applied", "action": "delete"}
            if target["mode"] not in ("100644", "100755"):
                raise AppError(409, "restore_target_unsupported", "The checkpoint contains an unsupported target mode.", {"path": path})
            data = self._blob(root, target["oid"])
            if len(data) > self.config.restore_max_file_bytes:
                raise AppError(413, "restore_file_too_large", "The checkpoint file exceeds the per-file restore limit.", {"path": path})
            digest = hashlib.sha256(data).hexdigest()
            temp_name = ".ai-platform-restore-" + secrets.token_hex(12)
            temp_fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=parent_fd,
            )
            temp_exists = True
            try:
                view = memoryview(data)
                while view:
                    count = os.write(temp_fd, view)
                    if count <= 0:
                        raise OSError("short write")
                    view = view[count:]
                os.fchmod(temp_fd, 0o755 if target["mode"] == "100755" else 0o644)
                os.fsync(temp_fd)
            finally:
                os.close(temp_fd)
            current_again, _ = self._capture_path(root_fd, path, object_format, include_data=False)
            if current_again != expected_after_directories:
                raise AppError(409, "restore_path_stale", "An affected file changed immediately before replacement.", {"path": path})
            if current.get("kind") == "absent":
                os.link(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                os.unlink(temp_name, dir_fd=parent_fd)
                temp_exists = False
            else:
                os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                temp_exists = False
            installed = True
            os.fsync(parent_fd)
            verified, _ = self._capture_path(root_fd, path, object_format, include_data=False)
            if verified.get("kind") != "file" or verified.get("sha256") != digest or verified.get("mode") != target["mode"]:
                raise OSError("restore write verification failed")
            return {"path": path, "status": "applied", "action": "write", "sha256": digest, "mode": target["mode"]}
        finally:
            if temp_exists and temp_name is not None:
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass
            os.close(parent_fd)
            self._cleanup_created_directories(created_parent_fds, remove=not installed)
            if not installed:
                for _fd, _name, _device, _inode, relative_directory in created_parent_fds:
                    created_directories.pop(relative_directory, None)

    def execute(
        self,
        project_id: str,
        checkpoint_id: str,
        preview_token: object,
        confirm: object,
        overwrite_conflicts: object,
    ) -> dict[str, Any]:
        if not isinstance(preview_token, str) or len(preview_token) < 32 or len(preview_token) > 128:
            raise AppError(400, "restore_invalid_token", "A valid restore preview token is required.")
        if confirm is not True:
            raise AppError(400, "restore_confirmation_required", "Explicit restore confirmation is required.")
        approved = self._validate_path_list(overwrite_conflicts, "overwrite_conflicts", required=False)
        try:
            token_bytes = preview_token.encode("ascii", "strict")
        except UnicodeEncodeError as exc:
            raise AppError(400, "restore_invalid_token", "A valid restore preview token is required.") from exc
        token_hash = hashlib.sha256(token_bytes).hexdigest()
        with self._lock_for(project_id):
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """SELECT id, project_id, checkpoint_id, expires_at, state, payload_json
                       FROM checkpoint_restore_previews WHERE token_sha256 = ?""",
                    (token_hash,),
                ).fetchone()
                if row is None or row["project_id"] != project_id or row["checkpoint_id"] != checkpoint_id:
                    raise AppError(404, "restore_preview_not_found", "The restore preview was not found.")
                if row["state"] != "pending":
                    raise AppError(409, "restore_preview_used", "This restore preview has already been used or invalidated.")
                if row["expires_at"] <= time.time():
                    raise AppError(409, "restore_preview_expired", "The restore preview expired; create a new preview.")
                payload = json.loads(row["payload_json"])
                stored_payload_hmac = payload.pop("payload_hmac_sha256", None)
                expected_payload_hmac = hmac.new(
                    token_bytes,
                    _json(payload).encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                if (
                    not isinstance(stored_payload_hmac, str)
                    or not hmac.compare_digest(stored_payload_hmac, expected_payload_hmac)
                    or payload.get("expires_at") != row["expires_at"]
                    or hashlib.sha256(_json(payload["paths"]).encode("utf-8")).hexdigest() != payload.get("preview_diff_sha256")
                ):
                    raise AppError(409, "restore_preview_corrupt", "The saved restore preview failed its integrity check.")
                if approved != payload["overwrite_conflicts"]:
                    raise AppError(400, "restore_conflict_confirmation_mismatch", "The confirmed conflict paths do not match the preview.")
                preview_id = row["id"]
                initial_journal = {
                    "status": "executing", "phase": "validating",
                    "project_id": project_id, "checkpoint_id": checkpoint_id,
                    "pre_restore_checkpoint_id": None, "paths": [],
                    "files_may_have_changed": False,
                }
                connection.execute(
                    "UPDATE checkpoint_restore_previews SET state = 'executing', result_json = ? WHERE id = ? AND state = 'pending'",
                    (_json(initial_journal), preview_id),
                )

            pre_restore_id: str | None = None
            recovery_checkpoint_created = False
            restore_phase = "validating"
            outcomes: list[dict[str, Any]] = []
            created_directories: dict[str, dict[str, int]] = {}
            root: Path | None = None
            try:
                checkpoint = self.checkpoints.get(project_id, checkpoint_id)
                if (
                    payload.get("project_id") != project_id
                    or payload.get("checkpoint_id") != checkpoint_id
                    or payload.get("selected_paths") != [item.get("path") for item in payload.get("paths", [])]
                    or checkpoint["status"] != "complete"
                    or checkpoint["checkpoint_commit_sha"] != payload["checkpoint_commit_sha"]
                    or checkpoint["base_tree_sha"] != payload["base_tree_sha"]
                    or checkpoint["target_tree_sha"] != payload["target_tree_sha"]
                    or checkpoint["object_format"] != payload["object_format"]
                ):
                    raise AppError(409, "restore_checkpoint_changed", "The selected checkpoint or preview identity changed and is no longer restorable.")
                path_rows = payload["paths"]
                if any(item["status"] == "not_restorable" for item in path_rows):
                    raise AppError(409, "restore_path_unsupported", "The selection contains paths that cannot be restored safely.")
                project = self.projects.require(project_id)
                root = Path(project.path)
                if root.resolve(strict=True).as_posix() != project.path:
                    raise AppError(409, "restore_project_changed", "The registered project root is no longer canonical.")
                root_fd = self._open_root(root)
                try:
                    root_identity = payload.get("root_identity")
                    if not isinstance(root_identity, dict):
                        raise AppError(409, "restore_preview_corrupt", "The preview does not contain a valid project-root identity.")
                    self._verify_root_identity(root, root_fd, root_identity)
                    repo_before = self._repository_state(root, payload["object_format"])
                    if repo_before["unmerged"]:
                        raise AppError(409, "restore_unmerged_index", "Resolve all unmerged Git index entries before restoring.", {"paths": repo_before["unmerged"][:100]})
                    if (
                        repo_before["head"] != payload["head"]
                        or repo_before["branch"] != payload["branch"]
                        or repo_before["index_sha256"] != payload["index_sha256"]
                        or repo_before["index_file_signature"] != payload["index_file_signature"]
                    ):
                        raise AppError(409, "restore_preview_stale", "HEAD, branch, or Git index changed after preview; create a new preview.")
                    for path, expected in payload["path_fingerprints"].items():
                        actual, _ = self._capture_path(root_fd, path, payload["object_format"])
                        if actual != expected:
                            raise AppError(409, "restore_preview_stale", "An affected file changed after preview; create a new preview.", {"path": path})
                    applicable = [
                        item for item in path_rows
                        if item["status"] != "already_target"
                        and (not item.get("conflict") or item["path"] in approved)
                    ]
                    # A fresh, complete recovery point is mandatory before the first project write.
                    if applicable:
                        pre_restore_id = secrets.token_hex(16)
                        restore_phase = "creating_recovery_checkpoint"
                        self._record_progress(preview_id, {
                            "status": "executing", "phase": restore_phase,
                            "project_id": project_id, "checkpoint_id": checkpoint_id,
                            "pre_restore_checkpoint_id": pre_restore_id,
                            "recovery_checkpoint_state": "creating",
                            "paths": [], "next_path": None,
                            "files_may_have_changed": False,
                        })
                        try:
                            self.checkpoints.create(project_id, checkpoint_id=pre_restore_id)
                        except Exception as exc:
                            raise AppError(
                                409, "restore_recovery_checkpoint_failed",
                                "A protective recovery checkpoint could not be created. No project files were changed.",
                                {"cause": getattr(exc, "code", "checkpoint_create_failed")},
                            ) from exc
                        verified_recovery = self.checkpoints.get(project_id, pre_restore_id)
                        if verified_recovery["status"] != "complete":
                            raise AppError(409, "restore_recovery_checkpoint_incomplete", "The pre-restore recovery checkpoint is incomplete; no files were changed.", {"checkpoint_id": pre_restore_id})
                        recovery_entries = {
                            entry.get("path"): entry
                            for entry in verified_recovery["manifest"].get("files", [])
                            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
                        }
                        uncovered: list[str] = []
                        mismatched: list[str] = []
                        for path in (item["path"] for item in applicable):
                            expected_current = payload["path_fingerprints"][path]
                            if expected_current.get("kind") != "file":
                                continue
                            recovery_entry = recovery_entries.get(path)
                            if recovery_entry is None:
                                uncovered.append(path)
                            elif any(recovery_entry.get(key) != expected_current.get(source_key) for key, source_key in (
                                ("sha256", "sha256"), ("mode", "mode"), ("size", "size")
                            )):
                                mismatched.append(path)
                        if uncovered or mismatched:
                            raise AppError(
                                409, "restore_recovery_coverage_incomplete",
                                "The pre-restore checkpoint did not capture every affected file with the exact bytes and mode reviewed in the preview. No project files were changed.",
                                {
                                    "checkpoint_id": pre_restore_id,
                                    "uncovered_paths": uncovered[:100],
                                    "mismatched_paths": mismatched[:100],
                                },
                            )
                        recovery_checkpoint_created = True
                        restore_phase = "recovery_checkpoint_ready"
                        self._record_progress(preview_id, {
                            "status": "executing", "phase": restore_phase,
                            "project_id": project_id, "checkpoint_id": checkpoint_id,
                            "pre_restore_checkpoint_id": pre_restore_id,
                            "recovery_checkpoint_state": "available",
                            "paths": [], "next_path": None,
                            "files_may_have_changed": False,
                        })
                    # Checkpoint creation must not have changed the repository or any selected path.
                    repo_after_checkpoint = self._repository_state(root, payload["object_format"])
                    if applicable and (
                        repo_after_checkpoint["head"] != payload["head"]
                        or repo_after_checkpoint["branch"] != payload["branch"]
                        or repo_after_checkpoint["index_sha256"] != payload["index_sha256"]
                        or repo_after_checkpoint["index_file_signature"] != payload["index_file_signature"]
                    ):
                        raise AppError(409, "restore_preview_stale", "Repository state changed while creating the recovery checkpoint; no files were changed.")
                    if applicable:
                        self._verify_root_identity(root, root_fd, root_identity)
                        for path, expected in payload["path_fingerprints"].items():
                            actual, _ = self._capture_path(root_fd, path, payload["object_format"])
                            if actual != expected:
                                raise AppError(409, "restore_preview_stale", "An affected file changed while creating the recovery checkpoint; no files were changed.", {"path": path})
                    for item in payload["paths"]:
                        path = item["path"]
                        expected = payload["path_fingerprints"][path]
                        if item["status"] == "already_target":
                            outcomes.append({
                                "path": path, "status": "already_target", "action": "none",
                                "index_effect": item.get("index_effect"),
                            })
                            continue
                        if item.get("conflict") and path not in approved:
                            outcomes.append({
                                "path": path, "status": "skipped_conflict",
                                "reason": item.get("conflict_reasons", []),
                                "index_effect": item.get("index_effect"),
                            })
                            continue
                        target_entry = item.get("target")
                        try:
                            self._verify_root_identity(root, root_fd, root_identity)
                            current_repo = self._repository_guard(root, payload["object_format"])
                            if (
                                current_repo["head"] != payload["head"]
                                or current_repo["branch"] != payload["branch"]
                                or current_repo["index_file_signature"] != payload["index_file_signature"]
                            ):
                                raise AppError(409, "restore_repository_changed", "HEAD, branch, or Git index changed during restore; no further files will be modified.")
                            restore_phase = "applying"
                            self._record_progress(preview_id, {
                                "status": "executing", "phase": restore_phase,
                                "project_id": project_id, "checkpoint_id": checkpoint_id,
                                "pre_restore_checkpoint_id": pre_restore_id,
                                "recovery_checkpoint_state": "available" if recovery_checkpoint_created else "not_required",
                                "paths": outcomes, "next_path": path,
                                "files_may_have_changed": True,
                            })
                            result = self._apply_one(
                                root, root_fd, path, target_entry, expected,
                                payload["object_format"], created_directories,
                            )
                            outcomes.append(result | {"index_effect": item.get("index_effect")})
                            self._record_progress(preview_id, {
                                "status": "executing", "phase": "applying",
                                "project_id": project_id, "checkpoint_id": checkpoint_id,
                                "pre_restore_checkpoint_id": pre_restore_id,
                                "recovery_checkpoint_state": "available" if recovery_checkpoint_created else "not_required",
                                "paths": outcomes, "next_path": None,
                                "files_may_have_changed": any(row.get("status") == "applied" for row in outcomes),
                            })
                        except Exception as exc:
                            outcomes.append({
                                "path": path,
                                "status": "failed",
                                "reason": getattr(exc, "code", "restore_operation_failed"),
                                "index_effect": item.get("index_effect"),
                            })
                            self._record_progress(preview_id, {
                                "status": "executing", "phase": "applying",
                                "project_id": project_id, "checkpoint_id": checkpoint_id,
                                "pre_restore_checkpoint_id": pre_restore_id,
                                "recovery_checkpoint_state": "available" if recovery_checkpoint_created else "not_required",
                                "paths": outcomes, "next_path": path,
                                "files_may_have_changed": True,
                            })
                            break
                    self._verify_root_identity(root, root_fd, root_identity)
                    repository_after = self._repository_state(root, payload["object_format"])
                    repository_preserved = (
                        repository_after["head"] == payload["head"]
                        and repository_after["branch"] == payload["branch"]
                        and repository_after["index_sha256"] == payload["index_sha256"]
                        and repository_after["index_file_signature"] == payload["index_file_signature"]
                    )
                    if not repository_preserved:
                        outcomes.append({"path": None, "status": "failed", "reason": "repository_state_changed"})
                    for item in payload["paths"]:
                        path = item["path"]
                        target_entry = item.get("target")
                        if item["status"] == "not_restorable" or any(
                            row.get("path") == path and row.get("status") == "skipped_conflict"
                            for row in outcomes
                        ):
                            continue
                        actual, _ = self._capture_path(root_fd, path, payload["object_format"])
                        matches = (
                            actual.get("kind") == "absent" if target_entry is None else
                            actual.get("kind") == "file"
                            and actual.get("mode") == target_entry.get("mode")
                            and actual.get("git_oid") == target_entry.get("oid")
                        )
                        if not matches and not any(row.get("path") == path and row.get("status") == "failed" for row in outcomes):
                            outcomes.append({
                                "path": path, "status": "failed",
                                "reason": "post_restore_verification_failed",
                                "index_effect": item.get("index_effect"),
                            })
                    self._verify_root_identity(root, root_fd, root_identity)
                    failed = any(item["status"] == "failed" for item in outcomes)
                    result = {
                        "status": "partial_failure" if failed else ("completed_with_skips" if any(item["status"] == "skipped_conflict" for item in outcomes) else "completed"),
                        "project_id": project_id,
                        "checkpoint_id": checkpoint_id,
                        "pre_restore_checkpoint_id": pre_restore_id,
                        "recovery_checkpoint_available": recovery_checkpoint_created,
                        "paths": outcomes,
                        "index_preserved": (
                            repository_after["index_sha256"] == payload["index_sha256"]
                            and repository_after["index_file_signature"] == payload["index_file_signature"]
                        ),
                        "head_preserved": repository_after["head"] == payload["head"] and repository_after["branch"] == payload["branch"],
                        "recovery_note": ("The pre-restore checkpoint covers supported working-tree bytes only; it does not restore the Git index or staged/unstaged distinction." if recovery_checkpoint_created else "No complete recovery checkpoint was available; no restore files were written unless the result reports otherwise."),
                    }
                    self._mark_preview(preview_id, "failed" if failed else "consumed", result)
                    return result
                finally:
                    os.close(root_fd)
            except Exception as exc:
                repository_state: dict[str, Any] | None = None
                if root is not None:
                    try:
                        repository_state = self._repository_state(root, payload["object_format"])
                    except Exception:
                        repository_state = None
                index_preserved = (
                    repository_state["index_sha256"] == payload["index_sha256"]
                    and repository_state["index_file_signature"] == payload["index_file_signature"]
                    if repository_state is not None else None
                )
                head_preserved = (
                    repository_state["head"] == payload["head"]
                    and repository_state["branch"] == payload["branch"]
                    if repository_state is not None else None
                )
                files_may_have_changed = (
                    any(item.get("status") in {"applied", "failed"} for item in outcomes)
                    or (restore_phase == "applying" and recovery_checkpoint_created)
                )
                result = {
                    "status": "failed",
                    "project_id": project_id,
                    "checkpoint_id": checkpoint_id,
                    "pre_restore_checkpoint_id": pre_restore_id,
                    "recovery_checkpoint_available": recovery_checkpoint_created,
                    "phase": restore_phase,
                    "paths": outcomes,
                    "error": getattr(exc, "code", "restore_failed"),
                    "message": getattr(exc, "message", str(exc) or "Restore was stopped before completion."),
                    "index_preserved": index_preserved,
                    "head_preserved": head_preserved,
                    "files_may_have_changed": files_may_have_changed,
                }
                try:
                    self._mark_preview(preview_id, "failed", result)
                except Exception:
                    pass
                if pre_restore_id is not None and recovery_checkpoint_created:
                    raise AppError(
                        500 if files_may_have_changed else 409,
                        "restore_recovery_required" if files_may_have_changed else "restore_stopped_with_recovery_point",
                        (
                            f"Restore stopped after changes may have been applied. Recovery checkpoint {pre_restore_id} is available."
                            if files_may_have_changed
                            else f"Restore stopped before applying files. Recovery checkpoint {pre_restore_id} is available."
                        ),
                        {
                            "pre_restore_checkpoint_id": pre_restore_id,
                            "paths": outcomes,
                            "files_may_have_changed": files_may_have_changed,
                            "index_preserved": index_preserved,
                            "head_preserved": head_preserved,
                        },
                    ) from exc
                raise
