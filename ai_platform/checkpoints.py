from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import git_service
from .config import Config
from .db import Database
from .events import EventHub
from .projects import ProjectStore
from .security import AppError
from .workspaces import _open_absolute_directory

_ID = re.compile(r"^[0-9a-f]{32}$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOATIME", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOATIME", 0)
_CHUNK = 64 * 1024
_SPECIAL_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX
_XATTR_UNSUPPORTED = {
    getattr(errno, "ENOSYS", errno.EINVAL),
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _stat_signature(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _valid_oid(value: bytes, object_format: str) -> str:
    try:
        text = value.strip().decode("ascii")
    except UnicodeDecodeError as exc:
        raise AppError(503, "checkpoint_git_failed", "Git returned an invalid object identifier.") from exc
    pattern = _SHA1 if object_format == "sha1" else _SHA256
    if not pattern.fullmatch(text):
        raise AppError(503, "checkpoint_git_failed", "Git returned an invalid object identifier.")
    return text


def _display_path(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")


def _unsupported(path: bytes, reason: str) -> dict[str, str]:
    try:
        display = path.decode("utf-8", "strict")
        return {"path": display, "reason": reason}
    except UnicodeDecodeError:
        return {
            "path": _display_path(path),
            "path_b64": base64.b64encode(path).decode("ascii"),
            "reason": reason,
        }


class CheckpointService:
    """Creates immutable Git-object snapshots without touching the real index or HEAD."""

    def __init__(
        self,
        projects: ProjectStore,
        database: Database,
        config: Config,
        event_hub: EventHub,
    ) -> None:
        self.projects = projects
        self.database = database
        self.config = config
        self.event_hub = event_hub
        self.runner = git_service.GitRunner(config)
        self._locks: dict[str, threading.RLock] = defaultdict(threading.RLock)

    def _check_quota(self, project_id: str, byte_count: int = 0) -> None:
        with self.database.connect() as connection:
            usage = connection.execute(
                """SELECT
                       COUNT(*) AS total_count,
                       COALESCE(SUM(byte_count), 0) AS total_bytes,
                       COALESCE(SUM(CASE WHEN project_id = ? THEN 1 ELSE 0 END), 0) AS project_count,
                       COALESCE(SUM(CASE WHEN project_id = ? THEN byte_count ELSE 0 END), 0) AS project_bytes
                   FROM checkpoints""",
                (project_id, project_id),
            ).fetchone()
        if usage["total_count"] >= self.config.checkpoint_max_total:
            raise AppError(429, "checkpoint_count_limit", "The platform checkpoint count limit has been reached.")
        if usage["project_count"] >= self.config.checkpoint_max_per_project:
            raise AppError(429, "checkpoint_project_count_limit", "This project has reached its checkpoint count limit.")
        if usage["total_bytes"] + byte_count > self.config.checkpoint_max_total_bytes:
            raise AppError(429, "checkpoint_storage_limit", "The platform checkpoint storage limit has been reached.")
        if usage["project_bytes"] + byte_count > self.config.checkpoint_max_project_bytes:
            raise AppError(429, "checkpoint_project_storage_limit", "This project has reached its checkpoint storage limit.")

    def _run(
        self,
        root: Path,
        args: list[str],
        *,
        stdin_fd: int | None = None,
        commit_timestamp: int | None = None,
        max_bytes: int | None = None,
        allow_returncodes: tuple[int, ...] = (0,),
    ) -> bytes:
        result = self.runner.run(
            root,
            args,
            stdin_fd=stdin_fd,
            commit_timestamp=commit_timestamp,
            max_bytes=max_bytes,
        )
        if result.truncated:
            raise AppError(413, "checkpoint_git_output_too_large", "Git returned more data than the checkpoint limit permits.")
        if result.returncode not in allow_returncodes:
            raise AppError(503, "checkpoint_git_failed", "A required Git checkpoint operation failed.")
        return result.stdout

    def _capture_state(self, root: Path, object_format: str) -> dict[str, Any]:
        head_result = self.runner.run(root, ["rev-parse", "--verify", "--quiet", "HEAD"])
        if head_result.truncated:
            raise AppError(503, "checkpoint_git_failed", "Git returned an invalid HEAD response.")
        if head_result.returncode == 0:
            head = _valid_oid(head_result.stdout, object_format)
            base_tree = _valid_oid(self._run(root, ["rev-parse", "--verify", "HEAD^{tree}"]), object_format)
        elif head_result.returncode == 1:
            head = None
            with tempfile.TemporaryFile(mode="w+b") as empty:
                empty.seek(0)
                base_tree = _valid_oid(
                    self._run(root, ["mktree", "-z"], stdin_fd=empty.fileno()),
                    object_format,
                )
        else:
            raise AppError(503, "checkpoint_git_failed", "Git could not determine the current HEAD.")

        symbolic = self.runner.run(root, ["symbolic-ref", "--quiet", "HEAD"])
        if symbolic.truncated:
            raise AppError(503, "checkpoint_git_failed", "Git returned an invalid branch response.")
        if symbolic.returncode == 0:
            branch = symbolic.stdout.decode("utf-8", "strict").strip()
            if not branch.startswith("refs/heads/"):
                raise AppError(409, "checkpoint_repository_unsupported", "The repository HEAD is not a normal local branch.")
        elif symbolic.returncode == 1:
            branch = None
        else:
            raise AppError(503, "checkpoint_git_failed", "Git could not inspect the current branch.")

        index_bytes = self._run(
            root,
            ["ls-files", "--stage", "-z"],
            max_bytes=self.config.max_git_output_bytes,
        )
        gitlinks: list[bytes] = []
        for item in index_bytes.split(b"\0"):
            if not item:
                continue
            try:
                metadata, path = item.split(b"\t", 1)
                mode = metadata.split(b" ", 1)[0]
            except ValueError as exc:
                raise AppError(503, "checkpoint_index_invalid", "The repository index could not be parsed safely.") from exc
            if mode == b"160000":
                gitlinks.append(path)

        return {
            "head": head,
            "base_tree": base_tree,
            "branch": branch,
            "index_sha256": hashlib.sha256(index_bytes).hexdigest(),
            "gitlinks": gitlinks,
        }

    def _open_root(self, root: Path) -> tuple[int, tuple[int, ...]]:
        fd = -1
        try:
            # Walk from "/" with O_NOFOLLOW on every component. O_NOFOLLOW on
            # os.open(root, ...) alone protects only the final component.
            fd = _open_absolute_directory(root, preserve_atime=True)
            opened = os.fstat(fd)
            current_path = os.lstat(root)
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            raise AppError(403, "checkpoint_project_root_unavailable", "The registered project root cannot be opened safely.") from exc

        signature = _stat_signature(opened)
        if (
            stat.S_ISLNK(current_path.st_mode)
            or not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(current_path.st_mode)
            or signature != _stat_signature(current_path)
        ):
            os.close(fd)
            raise AppError(409, "checkpoint_project_changed", "The registered project root changed while opening it.")
        if opened.st_uid != os.geteuid() or opened.st_mode & 0o022:
            os.close(fd)
            raise AppError(403, "checkpoint_project_root_unsafe", "The registered project root has unsafe ownership or permissions.")
        return fd, signature

    def _open_directory(
        self,
        root_fd: int,
        parts: tuple[bytes, ...],
        directory_signatures: dict[tuple[bytes, ...], tuple[int, ...]],
    ) -> int:
        fd = os.dup(root_fd)
        try:
            for index, part in enumerate(parts, 1):
                next_fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                expected = directory_signatures.get(parts[:index])
                if expected is None or _stat_signature(os.fstat(fd)) != expected:
                    raise AppError(409, "checkpoint_project_changed", "A project directory changed during checkpoint creation.")
            return fd
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def _ignored_inventory(self, root: Path) -> bytes:
        result = self.runner.run(
            root,
            ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
            max_bytes=self.config.max_git_output_bytes,
        )
        if result.truncated or result.returncode != 0:
            raise AppError(
                503,
                "checkpoint_ignore_failed",
                "Git could not enumerate ignored project files safely.",
                {"returncode": result.returncode, "truncated": bool(result.truncated)},
            )
        return result.stdout

    def _enumerate(
        self,
        root: Path,
        root_fd: int,
        root_signature: tuple[int, ...],
        gitlinks: list[bytes],
    ) -> tuple[list[dict[str, Any]], dict[tuple[bytes, ...], tuple[int, ...]], list[dict[str, str]], list[str], str]:
        directories: dict[tuple[bytes, ...], tuple[int, ...]] = {(): root_signature}
        entries: list[dict[str, Any]] = []
        unsupported: list[dict[str, str]] = []
        gitlink_set = set(gitlinks)
        queue: deque[tuple[bytes, ...]] = deque([()])
        seen_entries = 0


        # Ask Git for ignored untracked entries before walking the tree. With
        # --directory, fully ignored directories are returned once with a
        # trailing slash, allowing the scanner to prune them without opening
        # every file beneath node_modules, build output, or virtualenvs.
        ignored_inventory = self._ignored_inventory(root)
        ignored_files: set[bytes] = set()
        ignored_directories: set[bytes] = set()
        for value in ignored_inventory.split(b"\0"):
            if not value:
                continue
            if value.endswith(b"/"):
                ignored_directories.add(value[:-1])
            else:
                ignored_files.add(value)
        skipped_ignored: list[str] = []

        while queue:
            parts = queue.popleft()
            directory_fd = self._open_directory(root_fd, parts, directories)
            try:
                try:
                    scanned = list(os.scandir(directory_fd))
                except OSError as exc:
                    raise AppError(403, "checkpoint_directory_unreadable", "A project directory could not be enumerated safely.") from exc
                for entry in scanned:
                    name_bytes = os.fsencode(entry.name)
                    relative = b"/".join((*parts, name_bytes))
                    seen_entries += 1
                    if seen_entries > self.config.workspace_max_files:
                        raise AppError(413, "checkpoint_file_limit", "The project contains more filesystem entries than the checkpoint limit permits.")
                    if not parts and name_bytes == b".git":
                        continue
                    if relative in ignored_directories:
                        skipped_ignored.append(_display_path(relative) + "/")
                        continue
                    if relative in ignored_files:
                        skipped_ignored.append(_display_path(relative))
                        continue
                    if relative in gitlink_set:
                        unsupported.append(_unsupported(relative, "gitlink"))
                        continue
                    try:
                        info = os.stat(name_bytes, dir_fd=directory_fd, follow_symlinks=False)
                    except OSError:
                        unsupported.append(_unsupported(relative, "stat_failed"))
                        continue
                    try:
                        text_path = relative.decode("utf-8", "strict")
                    except UnicodeDecodeError:
                        entries.append({
                            "path_bytes": relative,
                            "text_path": None,
                            "parts": (*parts, name_bytes),
                            "info": info,
                            "kind": "unsupported",
                            "reason": "non_utf8_path",
                        })
                        continue

                    if name_bytes == b".git":
                        unsupported.append(_unsupported(relative, "nested_git_metadata"))
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if info.st_uid != os.geteuid() or info.st_mode & (0o022 | _SPECIAL_BITS):
                            entries.append({
                                "path_bytes": relative,
                                "text_path": text_path,
                                "parts": (*parts, name_bytes),
                                "info": info,
                                "kind": "unsupported",
                                "reason": "unsafe_directory",
                            })
                            continue
                        signature = _stat_signature(info)
                        directories[(*parts, name_bytes)] = signature
                        entries.append({
                            "path_bytes": relative,
                            "text_path": text_path,
                            "parts": (*parts, name_bytes),
                            "info": info,
                            "kind": "directory",
                        })
                        queue.append((*parts, name_bytes))
                    else:
                        if stat.S_ISREG(info.st_mode):
                            kind = "file"
                            reason = None
                        elif stat.S_ISLNK(info.st_mode):
                            kind = "unsupported"
                            reason = "symlink"
                        else:
                            kind = "unsupported"
                            reason = "special_file"
                        entries.append({
                            "path_bytes": relative,
                            "text_path": text_path,
                            "parts": (*parts, name_bytes),
                            "info": info,
                            "kind": kind,
                            "reason": reason,
                        })
            finally:
                os.close(directory_fd)

        selected: list[dict[str, Any]] = []
        for item in entries:
            path_bytes = item["path_bytes"]
            if item["kind"] == "unsupported":
                unsupported.append(_unsupported(path_bytes, item.get("reason", "unsupported_entry")))
            elif item["kind"] == "file":
                selected.append(item)

        # Index gitlinks are always reported, even if their working-tree path is absent.
        known_unsupported = {(row.get("path"), row.get("reason")) for row in unsupported}
        for path in gitlinks:
            try:
                text_path = path.decode("utf-8", "strict")
            except UnicodeDecodeError:
                text_path = _display_path(path)
            if (text_path, "gitlink") not in known_unsupported and not any(row.get("path_b64") == base64.b64encode(path).decode("ascii") for row in unsupported):
                unsupported.append(_unsupported(path, "gitlink"))

        return selected, directories, unsupported, sorted(set(skipped_ignored)), hashlib.sha256(ignored_inventory).hexdigest()

    def _read_and_hash_file(
        self,
        root_fd: int,
        item: dict[str, Any],
        directories: dict[tuple[bytes, ...], tuple[int, ...]],
        spool_directory: Path,
        spool_index: int,
        object_format: str,
    ) -> dict[str, Any]:
        parts: tuple[bytes, ...] = item["parts"]
        parent_fd = self._open_directory(root_fd, parts[:-1], directories)
        file_fd = -1
        spool_fd = -1
        spool_path = spool_directory / f"blob-{spool_index:08d}"
        spool_created = False
        try:
            try:
                before_path = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                file_fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent_fd)
                before_fd = os.fstat(file_fd)
            except OSError as exc:
                raise AppError(409, "checkpoint_file_changed", "A project file changed before it could be read.") from exc
            expected = _stat_signature(item["info"])
            if _stat_signature(before_path) != expected or _stat_signature(before_fd) != expected:
                raise AppError(409, "checkpoint_file_changed", "A project file changed before it could be read.")
            if (
                before_fd.st_uid != os.geteuid()
                or before_fd.st_nlink != 1
                or before_fd.st_mode & _SPECIAL_BITS
                or before_fd.st_mode & 0o022
            ):
                raise AppError(409, "checkpoint_file_unsupported", "A project file has unsupported ownership, link count, or mode.")
            try:
                if os.listxattr(file_fd):
                    raise AppError(409, "checkpoint_file_unsupported", "A project file has extended attributes that cannot be preserved.")
            except OSError as exc:
                if exc.errno not in _XATTR_UNSUPPORTED:
                    raise AppError(409, "checkpoint_file_unsupported", "A project file's extended attributes could not be inspected.") from exc

            spool_fd = os.open(
                spool_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            spool_created = True
            digest = hashlib.sha256()
            git_digest = hashlib.new(object_format)
            git_digest.update(b"blob " + str(before_fd.st_size).encode("ascii") + b"\0")
            total = 0
            while True:
                chunk = os.read(file_fd, _CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > self.config.workspace_max_bytes:
                    raise AppError(413, "checkpoint_byte_limit", "The project exceeds the checkpoint byte limit.")
                digest.update(chunk)
                git_digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(spool_fd, view)
                    if written <= 0:
                        raise OSError("short write while storing checkpoint input")
                    view = view[written:]

            after_fd = os.fstat(file_fd)
            if _stat_signature(after_fd) != expected or total != before_fd.st_size:
                raise AppError(409, "checkpoint_file_changed", "A project file changed while it was being read.")
            os.close(spool_fd)
            spool_fd = -1
            mode = "100755" if before_fd.st_mode & 0o111 else "100644"
            return {
                "path": item["text_path"],
                "path_bytes": parts,
                "mode": mode,
                "spool_path": str(spool_path),
                "expected_blob_sha": git_digest.hexdigest(),
                "size": total,
                "sha256": digest.hexdigest(),
            }
        except BaseException:
            if spool_fd >= 0:
                os.close(spool_fd)
            if spool_created:
                try:
                    spool_path.unlink()
                except OSError:
                    pass
            raise
        finally:
            if file_fd >= 0:
                os.close(file_fd)
            os.close(parent_fd)

    def _hash_blob_objects(
        self,
        root: Path,
        files: list[dict[str, Any]],
        object_format: str,
    ) -> None:
        if not files:
            return
        with tempfile.TemporaryFile(mode="w+b") as paths_input:
            for item in files:
                path_bytes = os.fsencode(item["spool_path"])
                if b"\n" in path_bytes:
                    raise AppError(409, "checkpoint_temporary_path_unsupported", "The private checkpoint storage path contains a newline.")
                paths_input.write(path_bytes + b"\n")
            paths_input.flush()
            paths_input.seek(0)
            output = self._run(
                root,
                ["hash-object", "-w", "--no-filters", "--stdin-paths"],
                stdin_fd=paths_input.fileno(),
                max_bytes=self.config.max_git_output_bytes,
            )
        object_ids = output.splitlines()
        if len(object_ids) != len(files):
            raise AppError(503, "checkpoint_blob_batch_failed", "Git did not return one object identifier for every checkpoint file.")
        for item, object_id in zip(files, object_ids):
            actual_oid = _valid_oid(object_id, object_format)
            if actual_oid != item["expected_blob_sha"]:
                raise AppError(409, "checkpoint_spool_changed", "A private checkpoint input changed before Git stored it.")
            item["blob_sha"] = actual_oid


    def _revalidate_tree(
        self,
        root: Path,
        root_fd: int,
        root_signature: tuple[int, ...],
        directories: dict[tuple[bytes, ...], tuple[int, ...]],
        files: list[dict[str, Any]],
    ) -> None:
        try:
            if _stat_signature(os.fstat(root_fd)) != root_signature:
                raise AppError(409, "checkpoint_project_changed", "The project root changed during checkpoint creation.")
            path_info = os.lstat(root)
            if _stat_signature(path_info) != root_signature:
                raise AppError(409, "checkpoint_project_changed", "The registered project root changed during checkpoint creation.")
        except OSError as exc:
            raise AppError(409, "checkpoint_project_changed", "The registered project root changed during checkpoint creation.") from exc

        for parts, expected in directories.items():
            fd = self._open_directory(root_fd, parts, directories)
            try:
                if _stat_signature(os.fstat(fd)) != expected:
                    raise AppError(409, "checkpoint_project_changed", "A project directory changed during checkpoint creation.")
            finally:
                os.close(fd)

        for item in files:
            parts = item["parts"]
            parent_fd = self._open_directory(root_fd, parts[:-1], directories)
            try:
                info = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                os.close(parent_fd)
                raise AppError(409, "checkpoint_file_changed", "A project file changed during checkpoint creation.") from exc
            os.close(parent_fd)
            if _stat_signature(info) != item["info_signature"]:
                raise AppError(409, "checkpoint_file_changed", "A project file changed during checkpoint creation.")

    def _build_tree(
        self,
        root: Path,
        files: list[dict[str, Any]],
        object_format: str,
    ) -> str:
        nodes: dict[tuple[bytes, ...], list[tuple[bytes, str, str, bytes]]] = {(): []}
        for item in files:
            parts = item["path_bytes"]
            parent = parts[:-1]
            nodes.setdefault(parent, []).append(
                (parts[-1], "blob", item["blob_sha"], item["mode"].encode("ascii"))
            )
            for depth in range(1, len(parts)):
                nodes.setdefault(parts[:depth], [])

        children_by_parent: dict[tuple[bytes, ...], list[tuple[bytes, tuple[bytes, ...]]]] = defaultdict(list)
        for child in nodes:
            if child:
                children_by_parent[child[:-1]].append((child[-1], child))

        tree_oids: dict[tuple[bytes, ...], str] = {}
        depths = sorted({len(directory) for directory in nodes}, reverse=True)
        for depth in depths:
            directories = sorted(directory for directory in nodes if len(directory) == depth)
            with tempfile.TemporaryFile(mode="w+b") as batch_input:
                for directory in directories:
                    entries = list(nodes[directory])
                    for child_name, child_path in children_by_parent[directory]:
                        entries.append((child_name, "tree", tree_oids[child_path], b"040000"))
                    entries.sort(key=lambda value: value[0] + (b"/" if value[1] == "tree" else b"\0"))
                    for name, kind, oid, mode in entries:
                        batch_input.write(
                            mode + b" " + kind.encode("ascii") + b" " +
                            oid.encode("ascii") + b"\t" + name + b"\0"
                        )
                    # An empty NUL record terminates one tree in mktree --batch mode.
                    batch_input.write(b"\0")
                batch_input.flush()
                batch_input.seek(0)
                output = self._run(
                    root,
                    ["mktree", "-z", "--batch"],
                    stdin_fd=batch_input.fileno(),
                    max_bytes=self.config.max_git_output_bytes,
                )
            object_ids = output.splitlines()
            if len(object_ids) != len(directories):
                raise AppError(503, "checkpoint_tree_batch_failed", "Git did not return one tree identifier for every checkpoint directory.")
            for directory, object_id in zip(directories, object_ids):
                tree_oids[directory] = _valid_oid(object_id, object_format)

        return tree_oids[()]

    def _persist(
        self,
        project_id: str,
        checkpoint_id: str,
        ref_name: str,
        status: str,
        created_at: str,
        state: dict[str, Any],
        target_tree: str,
        checkpoint_commit: str,
        object_format: str,
        files: list[dict[str, Any]],
        byte_count: int,
        manifest: dict[str, Any],
        manifest_json: str,
        manifest_sha256: str,
    ) -> None:
        with self.database.connect() as connection:
            # Serialize quota checks across server processes before inserting.
            connection.execute("BEGIN IMMEDIATE")
            usage = connection.execute(
                """SELECT
                       COUNT(*) AS total_count,
                       COALESCE(SUM(byte_count), 0) AS total_bytes,
                       COALESCE(SUM(CASE WHEN project_id = ? THEN 1 ELSE 0 END), 0) AS project_count,
                       COALESCE(SUM(CASE WHEN project_id = ? THEN byte_count ELSE 0 END), 0) AS project_bytes
                   FROM checkpoints""",
                (project_id, project_id),
            ).fetchone()
            if usage["total_count"] >= self.config.checkpoint_max_total:
                raise AppError(429, "checkpoint_count_limit", "The platform checkpoint count limit has been reached.")
            if usage["project_count"] >= self.config.checkpoint_max_per_project:
                raise AppError(429, "checkpoint_project_count_limit", "This project has reached its checkpoint count limit.")
            if usage["total_bytes"] + byte_count > self.config.checkpoint_max_total_bytes:
                raise AppError(429, "checkpoint_storage_limit", "The platform checkpoint storage limit has been reached.")
            if usage["project_bytes"] + byte_count > self.config.checkpoint_max_project_bytes:
                raise AppError(429, "checkpoint_project_storage_limit", "This project has reached its checkpoint storage limit.")
            connection.execute(
                """INSERT INTO checkpoints (
                    id, project_id, ref_name, status, created_at, base_commit_sha,
                    base_tree_sha, target_tree_sha, checkpoint_commit_sha, object_format,
                    file_count, byte_count, manifest_json, manifest_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    checkpoint_id, project_id, ref_name, status, created_at, state["head"],
                    state["base_tree"], target_tree, checkpoint_commit, object_format,
                    len(files), byte_count, manifest_json, manifest_sha256,
                ),
            )

    def create(self, project_id: str, *, checkpoint_id: str | None = None) -> dict[str, Any]:
        project = self.projects.require(project_id)
        with self._locks[project_id]:
            # Reject already exhausted quotas before walking or hashing the project.
            self._check_quota(project_id)
            root = Path(project.path)
            try:
                canonical = root.resolve(strict=True)
            except OSError as exc:
                raise AppError(404, "project_root_not_found", "The registered project directory no longer exists.") from exc
            if canonical.as_posix() != project.path:
                raise AppError(409, "checkpoint_project_changed", "The registered project path is no longer canonical.")
            classification = git_service.classify_repo(self.runner, canonical)
            if not classification.get("available"):
                raise AppError(409, "checkpoint_repository_unsupported", "The registered project is not a supported Git working tree.", {"reason": classification.get("reason")})

            root_fd, root_signature = self._open_root(canonical)
            if checkpoint_id is None:
                checkpoint_id = secrets.token_hex(16)
            elif not isinstance(checkpoint_id, str) or _ID.fullmatch(checkpoint_id) is None:
                os.close(root_fd)
                raise AppError(400, "invalid_checkpoint_id", "The internal checkpoint identifier is invalid.")
            ref_name = f"refs/ai-platform/checkpoints/{project_id}/{checkpoint_id}"
            created_at = _utc_now()
            ref_created = False
            spool_temp: tempfile.TemporaryDirectory[str] | None = None
            try:
                object_format = self._run(canonical, ["rev-parse", "--show-object-format"]).decode("ascii").strip()
                spool_temp = tempfile.TemporaryDirectory(
                    prefix="checkpoint-",
                    dir=Path(self.config.data_dir) / "tmp",
                )
                spool_directory = Path(spool_temp.name)
                if object_format not in ("sha1", "sha256"):
                    raise AppError(409, "checkpoint_object_format_unsupported", "The repository uses an unsupported Git object format.")
                state_before = self._capture_state(canonical, object_format)
                selected, directories, unsupported, skipped_ignored, ignored_inventory_sha256 = self._enumerate(
                    canonical, root_fd, root_signature, state_before["gitlinks"]
                )

                prepared: list[dict[str, Any]] = []
                byte_count = 0
                for item in selected:
                    info = item["info"]
                    if (
                        info.st_uid != os.geteuid()
                        or info.st_nlink != 1
                        or info.st_mode & _SPECIAL_BITS
                        or info.st_mode & 0o022
                    ):
                        unsupported.append(_unsupported(item["path_bytes"], "unsafe_file_metadata"))
                        continue
                    if info.st_size < 0 or byte_count + info.st_size > self.config.workspace_max_bytes:
                        raise AppError(413, "checkpoint_byte_limit", "The project exceeds the checkpoint byte limit.")
                    try:
                        hashed = self._read_and_hash_file(
                            root_fd, item, directories, spool_directory, len(prepared), object_format
                        )
                    except AppError as exc:
                        if exc.code == "checkpoint_file_unsupported":
                            unsupported.append(_unsupported(item["path_bytes"], "extended_attributes"))
                            continue
                        raise
                    byte_count += hashed["size"]
                    item["info_signature"] = _stat_signature(info)
                    prepared.append(hashed | {"info_signature": _stat_signature(info), "parts": item["parts"]})

                # Check the measured snapshot size before writing any Git objects.
                self._check_quota(project_id, byte_count)

                # Revalidate every enumerated directory and every captured file path before publishing a ref.
                self._revalidate_tree(canonical, root_fd, root_signature, directories, prepared)
                state_after = self._capture_state(canonical, object_format)
                for key in ("head", "base_tree", "branch", "index_sha256"):
                    if state_before[key] != state_after[key]:
                        raise AppError(409, "checkpoint_repository_changed", "HEAD, the branch, or the Git index changed during checkpoint creation.")

                self._hash_blob_objects(canonical, prepared, object_format)
                target_tree = self._build_tree(canonical, prepared, object_format)
                timestamp = int(datetime.now(timezone.utc).timestamp())
                commit_args = ["commit-tree", target_tree]
                if state_before["head"] is not None:
                    commit_args.extend(["-p", state_before["head"]])
                commit_args.extend(["-m", f"AI Coding Platform checkpoint {checkpoint_id}"])
                checkpoint_commit = _valid_oid(
                    self._run(canonical, commit_args, commit_timestamp=timestamp),
                    object_format,
                )

                # Revalidate project files and Git state again immediately before the hidden ref CAS.
                self._revalidate_tree(canonical, root_fd, root_signature, directories, prepared)
                state_final = self._capture_state(canonical, object_format)
                for key in ("head", "base_tree", "branch", "index_sha256"):
                    if state_before[key] != state_final[key]:
                        raise AppError(409, "checkpoint_repository_changed", "HEAD, the branch, or the Git index changed during checkpoint creation.")
                if hashlib.sha256(self._ignored_inventory(canonical)).hexdigest() != ignored_inventory_sha256:
                    raise AppError(409, "checkpoint_ignore_rules_changed", "Git ignore rules or the ignored-file inventory changed during checkpoint creation.")

                zeros = "0" * (40 if object_format == "sha1" else 64)
                self._run(
                    canonical,
                    ["update-ref", "--no-deref", ref_name, checkpoint_commit, zeros],
                )
                ref_created = True

                # A final check catches a concurrent HEAD/index change that raced the ref creation.
                state_published = self._capture_state(canonical, object_format)
                if any(state_before[key] != state_published[key] for key in ("head", "base_tree", "branch", "index_sha256")):
                    self._run(canonical, ["update-ref", "-d", "--no-deref", ref_name, checkpoint_commit])
                    ref_created = False
                    raise AppError(409, "checkpoint_repository_changed", "HEAD, the branch, or the Git index changed while publishing the checkpoint.")

                status = "incomplete" if unsupported else "complete"
                manifest = {
                    "schema_version": 1,
                    "checkpoint_id": checkpoint_id,
                    "project_id": project_id,
                    "status": status,
                    "created_at": created_at,
                    "object_format": object_format,
                    "base_commit_sha": state_before["head"],
                    "base_tree_sha": state_before["base_tree"],
                    "target_tree_sha": target_tree,
                    "checkpoint_commit_sha": checkpoint_commit,
                    "branch": state_before["branch"],
                    "index_sha256": state_before["index_sha256"],
                    "file_count": len(prepared),
                    "byte_count": byte_count,
                    "files": [
                        {
                            "path": item["path"],
                            "mode": item["mode"],
                            "blob_sha": item["blob_sha"],
                            "size": item["size"],
                            "sha256": item["sha256"],
                        }
                        for item in prepared
                    ],
                    "metadata_exclusions": [".git"],
                    "preserved_metadata": ["file contents", "executable bit"],
                    "not_preserved_metadata": [
                        "ownership and group",
                        "read/write permission bits",
                        "timestamps",
                        "directory metadata",
                        "ACLs",
                        "extended attributes",
                        "hard-link relationships",
                        "sparse-file layout",
                    ],
                    "skipped_ignored": skipped_ignored,
                    "unsupported_paths": unsupported,
                }
                manifest_json = json.dumps(manifest, ensure_ascii=True, separators=(",", ":"))
                manifest_bytes = manifest_json.encode("utf-8")
                if len(manifest_bytes) > self.config.checkpoint_manifest_max_bytes:
                    raise AppError(413, "checkpoint_manifest_too_large", "The checkpoint manifest exceeds its configured size limit.")
                manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
                self._persist(
                    project_id, checkpoint_id, ref_name, status, created_at, state_before,
                    target_tree, checkpoint_commit, object_format, prepared, byte_count,
                    manifest, manifest_json, manifest_sha256,
                )
                try:
                    self.event_hub.publish(
                        "checkpoint.created",
                        {"project_id": project_id, "checkpoint_id": checkpoint_id, "status": status},
                    )
                except Exception:
                    # The durable checkpoint row is authoritative; an SSE notification is best effort.
                    pass
                return {
                    "id": checkpoint_id,
                    "project_id": project_id,
                    "ref_name": ref_name,
                    "status": status,
                    "created_at": created_at,
                    "base_commit_sha": state_before["head"],
                    "base_tree_sha": state_before["base_tree"],
                    "target_tree_sha": target_tree,
                    "checkpoint_commit_sha": checkpoint_commit,
                    "object_format": object_format,
                    "file_count": len(prepared),
                    "byte_count": byte_count,
                    "manifest_sha256": manifest_sha256,
                    "manifest": manifest,
                    "restore_allowed": status == "complete",
                }
            except BaseException:
                if ref_created:
                    try:
                        self._run(canonical, ["update-ref", "-d", "--no-deref", ref_name, checkpoint_commit])
                    except Exception as cleanup_error:
                        raise AppError(
                            500,
                            "checkpoint_cleanup_required",
                            "Checkpoint creation failed and its hidden Git reference could not be removed.",
                        ) from cleanup_error
                raise
            finally:
                if spool_temp is not None:
                    spool_temp.cleanup()
                os.close(root_fd)

    def list(self, project_id: str) -> list[dict[str, Any]]:
        self.projects.require(project_id)
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id, project_id, ref_name, status, created_at, base_commit_sha,
                          base_tree_sha, target_tree_sha, checkpoint_commit_sha, object_format,
                          file_count, byte_count, manifest_sha256
                   FROM checkpoints WHERE project_id = ? ORDER BY created_at DESC, id DESC""",
                (project_id,),
            ).fetchall()
        return [dict(row) | {"restore_allowed": row["status"] == "complete"} for row in rows]

    def get(self, project_id: str, checkpoint_id: str) -> dict[str, Any]:
        if _ID.fullmatch(checkpoint_id) is None:
            raise AppError(404, "checkpoint_not_found", "The requested checkpoint was not found.")
        project = self.projects.require(project_id)
        root = Path(project.path)
        try:
            if root.resolve(strict=True).as_posix() != project.path:
                raise AppError(409, "checkpoint_project_changed", "The registered project path is no longer canonical.")
        except OSError as exc:
            raise AppError(409, "checkpoint_project_changed", "The registered project root is unavailable.") from exc
        root_fd, _root_signature = self._open_root(root)
        os.close(root_fd)
        classification = git_service.classify_repo(self.runner, root)
        if not classification.get("available"):
            raise AppError(409, "checkpoint_repository_unsupported", "The checkpoint repository is no longer supported.", {"reason": classification.get("reason")})
        with self.database.connect() as connection:
            row = connection.execute(
                """SELECT id, project_id, ref_name, status, created_at, base_commit_sha,
                          base_tree_sha, target_tree_sha, checkpoint_commit_sha, object_format,
                          file_count, byte_count, manifest_json, manifest_sha256
                   FROM checkpoints WHERE project_id = ? AND id = ?""",
                (project_id, checkpoint_id),
            ).fetchone()
        if row is None:
            raise AppError(404, "checkpoint_not_found", "The requested checkpoint was not found.")

        expected_ref = f"refs/ai-platform/checkpoints/{project_id}/{checkpoint_id}"
        if (
            row["id"] != checkpoint_id
            or row["project_id"] != project_id
            or row["ref_name"] != expected_ref
            or row["status"] not in ("complete", "incomplete")
            or row["object_format"] not in ("sha1", "sha256")
        ):
            raise AppError(409, "checkpoint_metadata_invalid", "Checkpoint metadata failed its integrity check.")

        manifest_bytes = row["manifest_json"].encode("utf-8")
        if hashlib.sha256(manifest_bytes).hexdigest() != row["manifest_sha256"]:
            raise AppError(409, "checkpoint_manifest_corrupt", "The checkpoint manifest failed its integrity check.")
        try:
            manifest = json.loads(row["manifest_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise AppError(409, "checkpoint_manifest_corrupt", "The checkpoint manifest is not valid JSON.") from exc
        if not isinstance(manifest, dict):
            raise AppError(409, "checkpoint_manifest_corrupt", "The checkpoint manifest is not a JSON object.")

        expected_manifest = {
            "checkpoint_id": checkpoint_id,
            "project_id": project_id,
            "status": row["status"],
            "object_format": row["object_format"],
            "base_commit_sha": row["base_commit_sha"],
            "base_tree_sha": row["base_tree_sha"],
            "target_tree_sha": row["target_tree_sha"],
            "checkpoint_commit_sha": row["checkpoint_commit_sha"],
            "file_count": row["file_count"],
            "byte_count": row["byte_count"],
        }
        if any(manifest.get(key) != value for key, value in expected_manifest.items()):
            raise AppError(409, "checkpoint_metadata_invalid", "Checkpoint metadata does not match its manifest.")

        ref_result = self.runner.run(root, ["rev-parse", "--verify", "--quiet", expected_ref])
        if (
            ref_result.returncode != 0
            or ref_result.truncated
            or _valid_oid(ref_result.stdout, row["object_format"]) != row["checkpoint_commit_sha"]
        ):
            raise AppError(409, "checkpoint_ref_mismatch", "The checkpoint Git reference no longer matches its stored metadata.")

        object_type = self.runner.run(
            root,
            ["cat-file", "-t", row["checkpoint_commit_sha"]],
            max_bytes=32,
        )
        if object_type.returncode != 0 or object_type.truncated or object_type.stdout.strip() != b"commit":
            raise AppError(409, "checkpoint_object_invalid", "The checkpoint reference does not point to a commit object.")

        commit_result = self.runner.run(
            root,
            ["cat-file", "-p", row["checkpoint_commit_sha"]],
            max_bytes=64 * 1024,
        )
        if commit_result.returncode != 0 or commit_result.truncated:
            raise AppError(409, "checkpoint_object_invalid", "The checkpoint commit object cannot be read safely.")
        headers, separator, _message = commit_result.stdout.partition(b"\n\n")
        if not separator:
            raise AppError(409, "checkpoint_object_invalid", "The checkpoint commit object has an invalid header.")
        tree_values: list[bytes] = []
        parent_values: list[bytes] = []
        for line in headers.splitlines():
            if line.startswith(b"tree "):
                tree_values.append(line[5:])
            elif line.startswith(b"parent "):
                parent_values.append(line[7:])
        expected_parents = (
            [row["base_commit_sha"].encode("ascii")]
            if row["base_commit_sha"] is not None
            else []
        )
        if (
            len(tree_values) != 1
            or tree_values[0] != row["target_tree_sha"].encode("ascii")
            or parent_values != expected_parents
        ):
            raise AppError(409, "checkpoint_object_invalid", "The checkpoint commit does not match its stored tree and base.")
        _valid_oid(tree_values[0], row["object_format"])
        for parent in parent_values:
            _valid_oid(parent, row["object_format"])

        for tree_label, tree_oid in (
            ("base", row["base_tree_sha"]),
            ("target", row["target_tree_sha"]),
        ):
            _valid_oid(tree_oid.encode("ascii"), row["object_format"])
            tree_type = self.runner.run(root, ["cat-file", "-t", tree_oid], max_bytes=32)
            if tree_type.returncode != 0 or tree_type.truncated or tree_type.stdout.strip() != b"tree":
                raise AppError(409, "checkpoint_object_invalid", f"The checkpoint {tree_label} tree object is unavailable or invalid.")

        return dict(row) | {
            "manifest": manifest,
            "manifest_json": None,
            "restore_allowed": row["status"] == "complete",
        }
