from __future__ import annotations

import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .projects import ProjectStore
from .security import AppError, canonical_project_path, relative_parts
from .tasks import TaskStore

_ID = re.compile(r"^[0-9a-f]{32}$")
_NO_ATIME = getattr(os, "O_NOATIME", 0)
_DIRECTORY_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_SOURCE_DIRECTORY_FLAGS = _DIRECTORY_FLAGS | _NO_ATIME
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | _NO_ATIME
_MANIFEST_LIMIT = 32 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_REVIEW_ID = re.compile(r"^[0-9a-f]{32}$")
_APPLY_TEMP_PREFIX = ".ai-platform-apply-"
_SPECIAL_MODE_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX
_UNSUPPORTED_XATTR_ERRNOS = {
    getattr(errno, "ENOSYS", errno.EINVAL), getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _stat_snapshot(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_size,
        info.st_mtime_ns, info.st_ctime_ns,
    )


def _open_absolute_directory(path: Path, *, preserve_atime: bool = False) -> int:
    if not path.is_absolute() or ".." in path.parts:
        raise AppError(500, "workspace_storage_invalid", "The platform data directory must be a safe absolute path.")
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        components = path.parts[1:]
        for index, part in enumerate(components):
            if part in ("", "."):
                continue
            flags = _DIRECTORY_FLAGS
            if preserve_atime and index == len(components) - 1:
                flags = _SOURCE_DIRECTORY_FLAGS
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_fd(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, min(_CHUNK_SIZE, limit + 1 - total))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        total += len(chunk)
        if total > limit:
            raise AppError(413, "workspace_manifest_too_large", "Workspace metadata exceeds its safety limit.")


class WorkspaceService:
    """Creates private run-specific copies without writing to registered projects."""

    def __init__(
        self,
        projects: ProjectStore,
        tasks: TaskStore,
        platform_data_dir: Path,
        *,
        max_bytes: int = 256 * 1024 * 1024,
        max_files: int = 20_000,
    ) -> None:
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
            raise ValueError("max_files must be a positive integer")
        self.projects = projects
        self.tasks = tasks
        self.platform_data_dir = Path(platform_data_dir)
        self.workspace_root = self.platform_data_dir / "workspaces"
        self.max_bytes = max_bytes
        self.max_files = max_files
        self._review_secret = secrets.token_bytes(32)

    def create_workspace(self, project_id: str, run_id: str) -> dict[str, object]:
        if not _NO_ATIME:
            raise AppError(
                501, "workspace_source_read_unsupported",
                "This system cannot copy project files without changing source access times.",
            )
        project = self._require_association(project_id, run_id)
        source_path = canonical_project_path(project.path)
        if source_path.as_posix() != project.path:
            raise AppError(409, "workspace_source_changed", "The registered project root has changed.")
        workspace_path = self.workspace_root.resolve(strict=False)
        if (workspace_path == source_path or workspace_path.is_relative_to(source_path)
                or source_path.is_relative_to(workspace_path)):
            raise AppError(
                403, "workspace_storage_inside_project",
                "The platform workspace directory must be separate from the registered project.",
            )

        with self._workspace_lock(project_id, run_id, create_root=True):
            return self._create_workspace_locked(project_id, run_id, source_path)

    def _create_workspace_locked(
        self, project_id: str, run_id: str, source_path: Path
    ) -> dict[str, object]:
        try:
            source_fd = _open_absolute_directory(source_path, preserve_atime=True)
        except PermissionError as exc:
            raise AppError(
                403, "workspace_source_unavailable",
                "The project cannot be read without changing its access times.",
            ) from exc
        except OSError as exc:
            raise self._source_changed() from exc
        root_fd = -1
        project_fd = -1
        run_fd = -1
        reserved = False
        try:
            self._verify_source_root(source_fd, source_path)
            root_fd = self._open_workspace_root(create=True)
            project_fd = self._open_project_directory(root_fd, project_id, create=True)
            try:
                os.mkdir(run_id, 0o700, dir_fd=project_fd)
            except FileExistsError as exc:
                raise AppError(409, "workspace_exists", "A workspace already exists for this run.") from exc
            reserved = True
            run_fd = os.open(run_id, _DIRECTORY_FLAGS, dir_fd=project_fd)
            os.mkdir("content", 0o700, dir_fd=run_fd)
            content_fd = os.open("content", _DIRECTORY_FLAGS, dir_fd=run_fd)
            try:
                baseline: dict[str, dict[str, object]] = {}
                unsupported: list[dict[str, object]] = []
                budget = {"bytes": 0, "files": 0}
                source_before = os.fstat(source_fd)
                self._copy_directory(
                    source_fd, content_fd, "", baseline, unsupported, budget
                )
                source_after = os.fstat(source_fd)
                if _stat_snapshot(source_before) != _stat_snapshot(source_after):
                    raise self._source_changed()
                self._verify_source_root(source_fd, source_path)
            finally:
                os.close(content_fd)

            manifest = {
                "schema_version": 1,
                "project_id": project_id,
                "run_id": run_id,
                "state": "ready",
                "created_at": _utc_now(),
                "total_bytes": budget["bytes"],
                "file_count": budget["files"],
                "project_root_identity": self._root_identity(os.fstat(source_fd)),
                "baseline": baseline,
                "unsupported_entries": unsupported,
            }
            self._write_manifest(run_fd, manifest)
            os.fsync(run_fd)
            os.fsync(project_fd)
            reserved = False
        except Exception as exc:
            if reserved and project_fd >= 0:
                try:
                    self._remove_reserved_workspace(project_fd, run_id)
                except Exception as cleanup_error:
                    try:
                        self._mark_recovery_required(project_fd, run_id)
                    except OSError:
                        pass
                    raise AppError(
                        500,
                        "workspace_recovery_required",
                        "Workspace preparation failed and incomplete data could not be removed.",
                        {"project_id": project_id, "run_id": run_id,
                         "cleanup_error": type(cleanup_error).__name__},
                    ) from exc
            if isinstance(exc, AppError):
                raise
            raise AppError(
                500, "workspace_create_failed", "The disposable workspace could not be created."
            ) from exc
        finally:
            for fd in (run_fd, project_fd, root_fd, source_fd):
                if fd >= 0:
                    os.close(fd)
        return self._get_workspace_unlocked(project_id, run_id)

    def get_workspace(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        with self._workspace_lock(project_id, run_id, shared=True):
            return self._get_workspace_unlocked(project_id, run_id)

    def _get_workspace_unlocked(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        root_fd = self._open_workspace_root(create=False)
        project_fd = -1
        run_fd = -1
        try:
            project_fd = self._open_project_directory(root_fd, project_id, create=False)
            run_fd = self._open_run_directory(project_fd, run_id)
            if run_fd is None:
                raise AppError(404, "workspace_not_found", "No workspace exists for this run.")
            manifest = self._read_manifest(run_fd)
            root_path = self.workspace_root / project_id / run_id
            if self._has_recovery_marker(run_fd):
                return {
                    "project_id": project_id, "run_id": run_id,
                    "state": "recovery_required", "workspace_root_path": str(root_path),
                    "workspace_path": str(root_path / "content"), "issue": "cleanup_unconfirmed",
                }
            if manifest is None:
                return {
                    "project_id": project_id, "run_id": run_id,
                    "state": "recovery_required", "workspace_root_path": str(root_path),
                    "workspace_path": str(root_path / "content"),
                    "issue": "manifest_missing_or_invalid",
                }
            if manifest.get("project_id") != project_id or manifest.get("run_id") != run_id:
                return {
                    "project_id": project_id, "run_id": run_id,
                    "state": "recovery_required", "workspace_root_path": str(root_path),
                    "workspace_path": str(root_path / "content"), "issue": "manifest_scope_mismatch",
                }
            try:
                content_fd = os.open("content", _DIRECTORY_FLAGS, dir_fd=run_fd)
            except OSError:
                return {
                    "project_id": project_id, "run_id": run_id,
                    "state": "recovery_required", "workspace_root_path": str(root_path),
                    "workspace_path": str(root_path / "content"), "issue": "content_missing_or_invalid",
                }
            else:
                os.close(content_fd)
            result = dict(manifest)
            result["workspace_root_path"] = str(root_path)
            result["workspace_path"] = str(root_path / "content")
            return result
        except FileNotFoundError as exc:
            raise AppError(404, "workspace_not_found", "No workspace exists for this run.") from exc
        except OSError as exc:
            raise AppError(409, "workspace_path_unsafe", "The workspace path is not a safe directory.") from exc
        finally:
            for fd in (run_fd, project_fd, root_fd):
                if isinstance(fd, int) and fd >= 0:
                    os.close(fd)

    def inspect_changes(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        with self._workspace_lock(project_id, run_id, shared=True):
            workspace = self._get_workspace_unlocked(project_id, run_id)
            if workspace["state"] != "ready":
                raise AppError(409, "workspace_recovery_required", "This incomplete workspace cannot be compared safely.")
            project_fd = self._open_workspace_project_run(project_id, run_id)
            try:
                content_fd = os.open("content", _DIRECTORY_FLAGS, dir_fd=project_fd)
                try:
                    current: dict[str, dict[str, object]] = {}
                    unsupported: list[dict[str, object]] = []
                    budget = {"bytes": 0, "files": 0}
                    self._scan_directory(content_fd, "", current, unsupported, budget)
                finally:
                    os.close(content_fd)
            finally:
                os.close(project_fd)

            baseline = workspace["baseline"]
            if not isinstance(baseline, dict):
                raise AppError(409, "workspace_manifest_invalid", "The workspace baseline is invalid.")
            for path, entry in baseline.items():
                parts = path.split("/") if isinstance(path, str) else ()
                if (not parts or len(path) > 4096 or path.startswith("/")
                        or any(part in ("", ".", "..") for part in parts) or "\x00" in path
                        or not isinstance(entry, dict) or entry.get("kind") not in {"file", "directory", "symlink", "special"}):
                    raise AppError(409, "workspace_manifest_invalid", "The workspace baseline contains an invalid path or entry.")
            baseline_unsupported = workspace["unsupported_entries"]
            changes: dict[str, list[dict[str, object]]] = {
                "added": [], "modified": [], "deleted": [],
            }
            for path in sorted(set(baseline) | set(current)):
                old = baseline.get(path)
                new = current.get(path)
                if old is not None and not old.get("copied", True) and new is None:
                    continue
                if old is None:
                    changes["added"].append({"path": path, "kind": new["kind"], "workspace": new})
                elif new is None:
                    changes["deleted"].append({"path": path, "kind": old["kind"], "baseline": old})
                elif self._entry_changed(old, new):
                    changes["modified"].append({
                        "path": path, "kind": new["kind"], "baseline": old, "workspace": new,
                    })
            return {**changes, "unsupported_entries": [*baseline_unsupported, *unsupported]}

    def review_changes(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        with self._workspace_lock(project_id, run_id):
            workspace = self._get_workspace_unlocked(project_id, run_id)
            if workspace["state"] != "ready":
                raise AppError(409, "workspace_recovery_required", "This workspace cannot be reviewed safely.")
            review = self._build_review(project_id, run_id, workspace)
            review_id = secrets.token_hex(16)
            review["review_id"] = review_id
            review["created_at"] = _utc_now()
            review["signature"] = self._review_signature(review)
            run_fd = self._open_workspace_project_run(project_id, run_id)
            try:
                self._write_private_json(run_fd, f"review-{review_id}.json", review, replace=False)
            finally:
                os.close(run_fd)
            return review

    def _build_review(
        self, project_id: str, run_id: str, workspace: dict[str, object]
    ) -> dict[str, object]:
        project = self._require_association(project_id, run_id)
        source_path = canonical_project_path(project.path)
        if source_path.as_posix() != project.path:
            raise self._source_changed()
        try:
            source_fd = _open_absolute_directory(source_path, preserve_atime=True)
        except OSError as exc:
            raise self._source_changed() from exc
        try:
            run_fd = self._open_workspace_project_run(project_id, run_id)
        except BaseException:
            os.close(source_fd)
            raise
        try:
            self._verify_source_root(source_fd, source_path)
            root_identity = self._root_identity(os.fstat(source_fd))
            if not isinstance(workspace.get("project_root_identity"), dict):
                raise AppError(409, "workspace_baseline_legacy", "This workspace predates the safe apply baseline and cannot be applied.")
            if workspace.get("project_root_identity") != root_identity:
                raise AppError(409, "workspace_project_root_changed", "The registered project root changed after workspace creation.")
            content_fd = os.open("content", _DIRECTORY_FLAGS, dir_fd=run_fd)
            try:
                original: dict[str, dict[str, object]] = {}
                original_unsupported: list[dict[str, object]] = []
                original_budget = {"bytes": 0, "files": 0}
                self._scan_directory(
                    source_fd, "", original, original_unsupported, original_budget,
                    preserve_atime=True,
                )
                current: dict[str, dict[str, object]] = {}
                workspace_unsupported: list[dict[str, object]] = []
                workspace_budget = {"bytes": 0, "files": 0}
                self._scan_directory(
                    content_fd, "", current, workspace_unsupported, workspace_budget
                )
            finally:
                os.close(content_fd)
        finally:
            os.close(run_fd)
            os.close(source_fd)

        baseline = workspace["baseline"]
        categories: dict[str, list[dict[str, object]]] = {
            "added": [], "modified": [], "deleted": [], "conflicted": [],
            "unsupported": [], "unchanged": [],
        }
        unsupported_paths = {
            item["path"] for item in [*workspace["unsupported_entries"], *original_unsupported, *workspace_unsupported]
        }
        for path in sorted(set(baseline) | set(original) | set(current)):
            old, now, proposed = baseline.get(path), original.get(path), current.get(path)
            action = self._change_action(old, proposed)
            entry: dict[str, object] = {
                "path": path,
                "action": action or "unchanged",
                "classification": action or "unchanged",
                "baseline_fingerprint": self._entry_fingerprint(old),
                "original_fingerprint": self._entry_fingerprint(now),
                "workspace_fingerprint": self._entry_fingerprint(proposed),
                "baseline": old,
                "original": now,
                "workspace": proposed,
            }
            if action is None:
                categories["unchanged"].append(entry)
                continue
            parent_conflict = any(
                not self._project_state_matches(baseline.get(parent), original.get(parent))
                for parent in self._parent_paths(path)
            )
            if parent_conflict or not self._project_state_matches(old, now):
                entry["reason"] = "original_changed_since_workspace_creation"
                entry["classification"] = "conflicted"
                categories["conflicted"].append(entry)
            elif (path in unsupported_paths or ".git" in path.split("/")
                    or not self._regular_or_absent(old)
                    or not self._regular_or_absent(now) or not self._regular_or_absent(proposed)
                    or any(
                        part not in original or original[part].get("kind") != "directory"
                        for part in self._parent_paths(path)
                    )):
                entry["reason"] = "unsupported_entry_or_parent"
                entry["classification"] = "unsupported"
                categories["unsupported"].append(entry)
            else:
                categories[action].append(entry)
        return {
            "project_id": project_id, "run_id": run_id,
            "project_root_identity": root_identity, "changes": categories,
        }

    def apply_changes(
        self, project_id: str, run_id: str, review_id: str, selected_paths: list[str]
    ) -> dict[str, object]:
        project = self._require_association(project_id, run_id)
        if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
            raise AppError(400, "invalid_workspace_review", "The workspace review identifier is invalid.")
        if not isinstance(selected_paths, list) or not selected_paths:
            raise AppError(400, "invalid_workspace_selection", "Select at least one reviewed path.")
        normalized: list[str] = []
        for path in selected_paths:
            parts = relative_parts(path, 4096)
            canonical = "/".join(parts)
            if not parts or canonical != path:
                raise AppError(400, "invalid_workspace_selection", "A selected path is invalid.")
            if canonical in normalized:
                raise AppError(400, "duplicate_workspace_path", "A selected path was repeated.")
            normalized.append(canonical)

        with self._workspace_lock(project_id, run_id):
            run_fd = self._open_workspace_project_run(project_id, run_id)
            try:
                if self._file_exists_at(run_fd, "apply-journal.json"):
                    raise AppError(409, "workspace_apply_already_started", "This workspace already has an apply journal.")
                saved_review = self._read_private_json(run_fd, f"review-{review_id}.json")
                if not hmac.compare_digest(
                    str(saved_review.get("signature", "")), self._review_signature(saved_review)
                ):
                    raise AppError(409, "workspace_review_stale", "The saved review failed its integrity check.")
                if saved_review.get("review_id") != review_id or saved_review.get("project_id") != project_id or saved_review.get("run_id") != run_id:
                    raise AppError(409, "workspace_review_stale", "The saved review does not match this workspace.")
                workspace = self._get_workspace_unlocked(project_id, run_id)
                fresh = self._build_review(project_id, run_id, workspace)
                saved_entries = self._review_entries(saved_review)
                fresh_entries = self._review_entries(fresh)
                plans: list[dict[str, object]] = []
                prepared_bytes = 0
                for path in normalized:
                    saved = saved_entries.get(path)
                    current = fresh_entries.get(path)
                    if saved is None:
                        raise AppError(400, "workspace_path_not_reviewed", "A selected path was not included in the review.")
                    if saved.get("classification") not in {"added", "modified", "deleted"}:
                        raise AppError(409, "workspace_path_not_applicable", "Only clean regular-file changes can be applied.", {"path": path})
                    if current is None or any(saved.get(key) != current.get(key) for key in (
                        "baseline_fingerprint", "original_fingerprint", "workspace_fingerprint", "action", "classification"
                    )):
                        raise AppError(409, "workspace_review_stale", "A selected path changed after review.", {"path": path})
                    plan = dict(saved)
                    plan["parts"] = tuple(path.split("/"))
                    plan["parent_snapshots"] = {
                        parent: fresh_entries[parent]["original"]
                        for parent in self._parent_paths(path)
                    }
                    plan["expected_root_identity"] = fresh["project_root_identity"]
                    plan["data"] = self._read_workspace_change(run_fd, path, saved)
                    plan["before_data"] = (
                        self._read_project_change(project, path, saved["original"])
                        if saved.get("original") is not None else None
                    )
                    prepared_bytes += len(plan["data"] or b"") + len(plan["before_data"] or b"")
                    if prepared_bytes > self.max_bytes:
                        raise AppError(413, "workspace_apply_byte_limit", "The selected changes exceed the bounded apply limit.")
                    plans.append(plan)
                self._prepare_and_apply(project, project_id, run_id, review_id, run_fd, plans)
                return self._inspect_recovery_locked(project_id, run_id, run_fd)
            finally:
                os.close(run_fd)

    def _prepare_and_apply(
        self, project, project_id: str, run_id: str, review_id: str, run_fd: int,
        plans: list[dict[str, object]],
    ) -> None:
        if self._file_exists_at(run_fd, "apply-journal.json"):
            raise AppError(409, "workspace_apply_already_started", "This workspace already has an apply journal.")
        journal: dict[str, object] = {
            "schema_version": 1, "project_id": project_id, "run_id": run_id,
            "review_id": review_id, "state": "preparing", "created_at": _utc_now(),
            "entries": [],
        }
        entries = journal["entries"]
        for index, plan in enumerate(plans):
            before = plan.get("original")
            plan["temp_name"] = f"{_APPLY_TEMP_PREFIX}{review_id}-{index}.tmp"
            entries.append({
                "path": plan["path"], "action": plan["action"], "status": "pending",
                "before": before, "after_sha256": (
                    plan["workspace"].get("sha256") if plan.get("workspace") else None
                ), "after_mode": plan["workspace"].get("mode") if plan.get("workspace") else None,
                "backup_name": f"apply-backup-{review_id}-{index}.bin" if before is not None else None,
                "backup_sha256": None,
                "temp_name": plan["temp_name"],
            })
        try:
            self._write_private_json(run_fd, "apply-journal.json", journal, replace=False)
        except FileExistsError as exc:
            raise AppError(409, "workspace_apply_already_started", "This workspace already has an apply journal.") from exc
        try:
            for plan, item in zip(plans, entries):
                before_data = plan.get("before_data")
                if before_data is not None:
                    self._write_private_bytes(run_fd, item["backup_name"], before_data)
                    item["backup_sha256"] = hashlib.sha256(before_data).hexdigest()
                    self._write_private_json(run_fd, "apply-journal.json", journal)
            journal["state"] = "applying"
            self._write_private_json(run_fd, "apply-journal.json", journal)
        except Exception:
            journal["state"] = "recovery_required"
            self._write_private_json(run_fd, "apply-journal.json", journal)
            raise

        for plan, item in zip(plans, entries):
            try:
                self._apply_reviewed_path(project, plan)
                item["status"] = "applied"
                self._write_private_json(run_fd, "apply-journal.json", journal)
            except Exception as exc:
                item["status"] = "failed" if isinstance(exc, AppError) else "recovery_required"
                item["error"] = type(exc).__name__
                journal["state"] = "recovery_required"
                try:
                    self._write_private_json(run_fd, "apply-journal.json", journal)
                except OSError:
                    pass
                return
        journal["state"] = "completed"
        self._write_private_json(run_fd, "apply-journal.json", journal)

    def _apply_reviewed_path(self, project, plan: dict[str, object]) -> None:
        root_fd, source_path = self._open_project_root(project)
        try:
            self._verify_source_root(root_fd, source_path)
            if self._root_identity(os.fstat(root_fd)) != plan["expected_root_identity"]:
                raise AppError(409, "workspace_review_stale", "The registered project root changed after review.")
            parts = plan["parts"]
            parent_fd = self._open_parent(root_fd, parts, plan["parent_snapshots"])
            try:
                name = parts[-1]
                before = plan.get("original")
                current = self._scan_one(parent_fd, name)
                if not self._project_state_matches(before, current):
                    raise AppError(409, "workspace_review_stale", "The original path changed immediately before apply.", {"path": plan["path"]})
                action = plan["action"]
                if action == "deleted":
                    os.unlink(name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                    if self._scan_one(parent_fd, name) is not None:
                        raise OSError(errno.EIO, "deleted path remains")
                    return
                data = plan["data"]
                mode = int(plan["workspace"]["mode"]) & 0o777
                temp_name = plan["temp_name"]
                temp_fd = os.open(
                    temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600, dir_fd=parent_fd,
                )
                try:
                    self._write_all(temp_fd, data)
                    os.fchmod(temp_fd, mode)
                    os.fsync(temp_fd)
                finally:
                    os.close(temp_fd)
                try:
                    current = self._scan_one(parent_fd, name)
                    if not self._project_state_matches(before, current):
                        raise AppError(409, "workspace_review_stale", "The original path changed immediately before replacement.", {"path": plan["path"]})
                    if action == "added":
                        os.link(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                        os.unlink(temp_name, dir_fd=parent_fd)
                    else:
                        os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                finally:
                    try:
                        os.unlink(temp_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                verified = self._scan_one(parent_fd, name)
                if (verified is None or verified.get("kind") != "file"
                        or verified.get("sha256") != hashlib.sha256(data).hexdigest()
                        or verified.get("mode") != mode or verified.get("links") != 1):
                    raise OSError(errno.EIO, "applied file verification failed")
            finally:
                os.close(parent_fd)
        finally:
            os.close(root_fd)

    @staticmethod
    def _validate_journal_path(path: object, *, code: str = "workspace_journal_invalid") -> str:
        if not isinstance(path, str):
            raise AppError(409, code, "The apply journal contains an invalid path.")
        try:
            parts = relative_parts(path, 4096)
        except AppError as exc:
            raise AppError(409, code, "The apply journal contains an invalid path.") from exc
        if not parts or "/".join(parts) != path:
            raise AppError(409, code, "The apply journal contains an invalid path.")
        return path

    @classmethod
    def _validate_journal_path_list(
        cls, value: object, allowed_paths: set[str], label: str
    ) -> list[str]:
        if not isinstance(value, list):
            raise AppError(409, "workspace_journal_invalid", f"The finalization {label} field must be a list.")
        seen: set[str] = set()
        validated: list[str] = []
        for item in value:
            path = cls._validate_journal_path(item)
            if path in seen or path not in allowed_paths:
                raise AppError(409, "workspace_journal_invalid", f"The finalization {label} field contains an invalid or duplicate path.")
            seen.add(path)
            validated.append(path)
        return validated

    def _load_and_verify_journal(
        self, run_fd: int, project_id: str, run_id: str
    ) -> dict[str, Any]:
        journal = self._read_private_json(run_fd, "apply-journal.json")
        digest = journal.get("integrity_sha256")
        unsigned = {key: item for key, item in journal.items() if key != "integrity_sha256"}
        expected_digest = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        ).hexdigest()
        if not isinstance(digest, str) or not hmac.compare_digest(digest, expected_digest):
            raise AppError(409, "workspace_journal_invalid", "The apply journal failed its integrity check.")
        schema_version = journal.get("schema_version")
        if (type(schema_version) is not int or schema_version != 1
                or journal.get("project_id") != project_id
                or journal.get("run_id") != run_id
                or not isinstance(journal.get("created_at"), str)
                or not isinstance(journal.get("entries"), list)):
            raise AppError(409, "workspace_journal_invalid", "The apply journal is invalid or belongs to another workspace.")
        state = journal.get("state")
        if state not in {"preparing", "applying", "recovery_required", "completed", "finalizing"}:
            raise AppError(409, "workspace_journal_invalid", "The apply journal state is invalid.")
        review_id = journal.get("review_id")
        if not isinstance(review_id, str) or not _REVIEW_ID.fullmatch(review_id):
            raise AppError(409, "workspace_journal_invalid", "The apply journal review identifier is invalid.")
        paths_seen: set[str] = set()
        backup_paths: set[str] = set()
        for index, item in enumerate(journal["entries"]):
            if not isinstance(item, dict):
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains an invalid entry.")
            path = self._validate_journal_path(item.get("path"))
            action = item.get("action")
            before = item.get("before")
            if action not in {"added", "modified", "deleted"}:
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains an invalid action.")
            if action == "added":
                if before is not None:
                    raise AppError(409, "workspace_journal_invalid", "The apply journal contains invalid before state.")
            else:
                if not isinstance(before, dict) or before.get("kind") != "file":
                    raise AppError(409, "workspace_journal_invalid", "The apply journal contains invalid before state.")
            if action == "deleted":
                if item.get("after_sha256") is not None or item.get("after_mode") is not None:
                    raise AppError(409, "workspace_journal_invalid", "The apply journal contains invalid after state.")
            else:
                if not isinstance(item.get("after_sha256"), str) or type(item.get("after_mode")) is not int:
                    raise AppError(409, "workspace_journal_invalid", "The apply journal contains invalid after state.")
            backup_sha = item.get("backup_sha256")
            if before is None and backup_sha is not None:
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains an unexpected backup checksum.")
            if backup_sha is not None and not isinstance(backup_sha, str):
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains an invalid backup checksum.")
            error_val = item.get("error")
            if error_val is not None and not isinstance(error_val, str):
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains an invalid error field.")
            expected_backup = f"apply-backup-{review_id}-{index}.bin" if before is not None else None
            if (path in paths_seen
                    or item.get("status") not in {"pending", "applied", "failed", "recovery_required"}
                    or item.get("temp_name") != f"{_APPLY_TEMP_PREFIX}{review_id}-{index}.tmp"
                    or item.get("backup_name") != expected_backup):
                raise AppError(409, "workspace_journal_invalid", "The apply journal contains inconsistent operation data.")
            paths_seen.add(path)
            if expected_backup is not None:
                backup_paths.add(path)
        if state != "finalizing":
            if "finalization" in journal:
                raise AppError(409, "workspace_journal_invalid", "A non-finalizing journal must not carry finalization state.")
        else:
            fin = journal.get("finalization")
            if (not isinstance(fin, dict)
                    or not isinstance(fin.get("started_at"), str)
                    or fin.get("review_cleanup_status") not in {"pending", "removing", "removed"}):
                raise AppError(409, "workspace_journal_invalid", "The finalization record is missing or invalid.")
            self._validate_journal_path_list(fin.get("acknowledged_uncertain"), paths_seen, "acknowledged_uncertain")
            ack_loss_list = self._validate_journal_path_list(fin.get("acknowledged_backup_loss"), backup_paths, "acknowledged_backup_loss")
            applied_list = self._validate_journal_path_list(fin.get("paths_applied"), paths_seen, "paths_applied")
            not_applied_list = self._validate_journal_path_list(fin.get("paths_not_applied"), paths_seen, "paths_not_applied")
            if set(applied_list) & set(not_applied_list):
                raise AppError(409, "workspace_journal_invalid", "The finalization path outcome lists overlap.")
            ack_loss_set = set(ack_loss_list)
            for item in journal["entries"]:
                bstatus = item.get("backup_cleanup_status")
                if item.get("backup_name") is None:
                    if bstatus != "not_required":
                        raise AppError(409, "workspace_journal_invalid", "The finalization backup state is invalid.")
                else:
                    if bstatus not in {"verified", "acknowledged_loss", "removing", "removed"}:
                        raise AppError(409, "workspace_journal_invalid", "The finalization backup state is invalid.")
                    if bstatus == "verified" and item["path"] in ack_loss_set:
                        raise AppError(409, "workspace_journal_invalid", "The finalization backup state contradicts acknowledgments.")
                    if bstatus == "acknowledged_loss" and item["path"] not in ack_loss_set:
                        raise AppError(409, "workspace_journal_invalid", "The finalization backup state lacks acknowledgment.")
        return journal

    def _verify_backup_file(self, run_fd: int, backup_name: str, expected_sha: str | None) -> str:
        try:
            data = self._read_private_bytes(run_fd, backup_name)
        except FileNotFoundError:
            return "missing"
        except (OSError, AppError):
            return "unreadable"
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            return "corrupted"
        actual_sha = hashlib.sha256(data).hexdigest()
        return "available" if hmac.compare_digest(actual_sha, expected_sha) else "corrupted"

    @staticmethod
    def _validate_acknowledgment_paths(paths: object) -> list[str]:
        if paths is None:
            return []
        if not isinstance(paths, list):
            raise AppError(400, "workspace_recovery_invalid_acknowledgment", "Acknowledgment paths must be provided as a list.")
        seen: set[str] = set()
        validated: list[str] = []
        for path in paths:
            if not isinstance(path, str):
                raise AppError(400, "workspace_recovery_invalid_acknowledgment", "An acknowledgment path must be a string.")
            try:
                parts = relative_parts(path, 4096)
            except AppError as exc:
                raise AppError(400, "workspace_recovery_invalid_acknowledgment", "An acknowledgment path is malformed.") from exc
            if not parts or "/".join(parts) != path:
                raise AppError(400, "workspace_recovery_invalid_acknowledgment", "An acknowledgment path is malformed.")
            if path in seen:
                raise AppError(400, "workspace_recovery_invalid_acknowledgment", "An acknowledgment path was repeated.")
            seen.add(path)
            validated.append(path)
        return validated

    def _write_journal_during_finalization(self, run_fd: int, journal: dict[str, object]) -> None:
        try:
            self._write_private_json(run_fd, "apply-journal.json", journal)
        except (OSError, AppError) as exc:
            raise AppError(
                500, "workspace_finalization_failed",
                "Finalization progress could not be recorded durably. Remaining recovery data was preserved.",
            ) from exc

    def _ensure_absent_during_finalization(self, run_fd: int, name: str, message: str) -> None:
        try:
            present = self._file_exists_at(run_fd, name)
        except AppError as exc:
            raise AppError(500, "workspace_finalization_failed", message) from exc
        if present:
            raise AppError(500, "workspace_finalization_failed", message)

    def inspect_recovery(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        with self._workspace_lock(project_id, run_id, shared=True):
            run_fd = self._open_workspace_project_run(project_id, run_id)
            try:
                return self._inspect_recovery_locked(project_id, run_id, run_fd)
            finally:
                os.close(run_fd)

    def _inspect_recovery_locked(
        self,
        project_id: str,
        run_id: str,
        run_fd: int,
        *,
        journal: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        if journal is None:
            if not self._file_exists_at(run_fd, "apply-journal.json"):
                return {
                    "project_id": project_id, "run_id": run_id, "state": "none",
                    "paths_applied": [], "paths_not_applied": [], "paths_uncertain": [],
                    "paths_backup_issues": [],
                    "backups": {}, "outcomes": {}, "temporary_files": {},
                    "manual_recovery_required": False,
                }
            journal = self._load_and_verify_journal(run_fd, project_id, run_id)
        state = journal.get("state")
        ack_loss_set = (
            set(journal["finalization"]["acknowledged_backup_loss"])
            if state == "finalizing" else set()
        )
        applied: list[str] = []
        not_applied: list[str] = []
        uncertain: list[str] = []
        backup_issues: list[str] = []
        backups: dict[str, dict[str, object]] = {}
        outcomes: dict[str, dict[str, object]] = {}
        temporary_files: dict[str, bool | None] = {}
        manual = state != "completed"
        project = self.projects.require(project_id)
        for item in journal["entries"]:
            path = item["path"]
            temp_name = item.get("temp_name")
            try:
                temp_status = self._project_entry_exists(project, path, temp_name)
                temporary_files[path] = temp_status
                if temp_status:
                    manual = True
            except (OSError, AppError):
                temp_status = None
                temporary_files[path] = None
                manual = True

            try:
                actual = self._read_project_snapshot(project, path)
            except (OSError, AppError):
                actual = {"kind": "unknown"}
            expected_before = item.get("before")
            after_sha = item.get("after_sha256")
            is_after = (actual is None if item.get("action") == "deleted" else
                        actual is not None and actual.get("kind") == "file"
                        and actual.get("sha256") == after_sha
                        and actual.get("mode") == item.get("after_mode")
                        and actual.get("uid") == os.geteuid() and actual.get("links") == 1
                        and actual.get("special_mode") == 0 and actual.get("has_xattrs") is False)
            is_before = self._project_state_matches(expected_before, actual)
            status = item.get("status")
            if temp_status is None:
                uncertain.append(path)
                manual = True
                observed = "uncertain"
            elif is_after:
                applied.append(path)
                observed = "applied"
            elif status == "applied":
                uncertain.append(path)
                manual = True
                observed = "uncertain"
            elif is_before:
                not_applied.append(path)
                observed = "not_applied"
            else:
                uncertain.append(path)
                manual = True
                observed = "uncertain"

            backup_name = item.get("backup_name")
            if backup_name is not None:
                bcleanup = item.get("backup_cleanup_status") if state == "finalizing" else None
                if bcleanup == "removed":
                    try:
                        still_present = self._file_exists_at(run_fd, backup_name)
                    except AppError:
                        still_present = True
                    if still_present:
                        manual = True
                        backup_issues.append(path)
                        backups[path] = {
                            "available": False, "sha256": item.get("backup_sha256"),
                            "name": backup_name, "status": "unexpectedly_present",
                        }
                    else:
                        backups[path] = {
                            "available": False, "sha256": item.get("backup_sha256"),
                            "name": backup_name, "status": "removed_during_finalization",
                        }
                elif bcleanup == "removing":
                    if path in ack_loss_set:
                        backup_issues.append(path)
                    backups[path] = {
                        "available": False, "sha256": item.get("backup_sha256"),
                        "name": backup_name, "status": "removing",
                    }
                else:
                    bstatus = self._verify_backup_file(run_fd, backup_name, item.get("backup_sha256"))
                    available = bstatus == "available"
                    if not available or path in ack_loss_set:
                        manual = True
                        backup_issues.append(path)
                    backups[path] = {
                        "available": available, "sha256": item.get("backup_sha256"),
                        "name": backup_name, "status": bstatus,
                    }
            else:
                backups[path] = {"available": False, "required": False, "status": "not_required"}

            outcomes[path] = {
                "status": status if status in {"pending", "applied", "failed", "recovery_required"} else "recovery_required",
                "observed": observed,
                "error": item.get("error"),
            }
        return {
            "project_id": project_id, "run_id": run_id, "state": state,
            "paths_applied": sorted(applied), "paths_not_applied": sorted(not_applied),
            "paths_uncertain": sorted(uncertain),
            "paths_backup_issues": sorted(backup_issues),
            "backups": backups,
            "outcomes": outcomes, "temporary_files": temporary_files,
            "manual_recovery_required": manual,
        }

    def finalize_recovery(
        self,
        project_id: str,
        run_id: str,
        *,
        acknowledge_uncertain: list[str] | None = None,
        acknowledge_backup_loss: list[str] | None = None,
    ) -> dict[str, object]:
        """Remove recovery data after verified inspection and explicit acknowledgment.

        Never writes to the project directory.  Removes only workspace-internal
        journal, backup, and review files.  Cleanup progress is durably recorded
        before and after each destructive step so interrupted retries remain safe.
        """
        self._require_association(project_id, run_id)
        ack_uncertain_in = self._validate_acknowledgment_paths(acknowledge_uncertain)
        ack_backup_in = self._validate_acknowledgment_paths(acknowledge_backup_loss)
        ack_uncertain_set = set(ack_uncertain_in)
        ack_backup_set = set(ack_backup_in)

        with self._workspace_lock(project_id, run_id):
            run_fd = self._open_workspace_project_run(project_id, run_id)
            try:
                if not self._file_exists_at(run_fd, "apply-journal.json"):
                    raise AppError(404, "no_recovery_data", "No apply journal exists for this workspace.")
                journal = self._load_and_verify_journal(run_fd, project_id, run_id)
                state = journal.get("state")
                if state not in {"completed", "recovery_required", "finalizing"}:
                    raise AppError(409, "workspace_journal_not_finalizable",
                                   "Only completed or recovery-required journals can be finalized.")
                review_id = journal["review_id"]
                entries = journal["entries"]

                if state == "finalizing":
                    fin = journal["finalization"]
                    result_applied = fin["paths_applied"]
                    result_not_applied = fin["paths_not_applied"]
                    result_ack_uncertain = fin["acknowledged_uncertain"]
                    expected_uncertain = set(result_ack_uncertain)
                    self._require_exact_acknowledgments(
                        ack_uncertain_set, expected_uncertain,
                        "workspace_recovery_uncertain_paths",
                        "Uncertain paths must be explicitly acknowledged.",
                        "Acknowledged uncertain paths are not actually uncertain.",
                    )
                    # Check any remaining unstarted ("verified") backups for newly discovered loss.
                    newly_lost_entries: list[dict[str, Any]] = []
                    newly_lost_paths: set[str] = set()
                    for item in entries:
                        backup_name = item.get("backup_name")
                        if backup_name is not None and item.get("backup_cleanup_status") == "verified":
                            if self._verify_backup_file(run_fd, backup_name, item.get("backup_sha256")) != "available":
                                newly_lost_entries.append(item)
                                newly_lost_paths.add(item["path"])
                    expected_backup_loss = set(fin["acknowledged_backup_loss"]) | newly_lost_paths
                    self._require_exact_acknowledgments(
                        ack_backup_set, expected_backup_loss,
                        "workspace_recovery_backup_loss",
                        "Paths with unavailable backups must be explicitly acknowledged.",
                        "Acknowledged backup-loss paths do not have backup problems.",
                    )
                    result_ack_backup = sorted(expected_backup_loss)
                    if newly_lost_entries:
                        for item in newly_lost_entries:
                            item["backup_cleanup_status"] = "acknowledged_loss"
                        fin["acknowledged_backup_loss"] = result_ack_backup
                        self._write_journal_during_finalization(run_fd, journal)
                else:
                    inspection = self._inspect_recovery_locked(
                        project_id, run_id, run_fd, journal=journal
                    )
                    for path, temp_status in inspection.get("temporary_files", {}).items():
                        if temp_status is True:
                            raise AppError(409, "workspace_recovery_temp_files_remain",
                                           "Temporary apply files remain in the project directory.",
                                           {"path": path})
                    uncertain_set: set[str] = set(inspection.get("paths_uncertain", []))
                    backup_loss_set: set[str] = set(inspection.get("paths_backup_issues", []))

                    self._require_exact_acknowledgments(
                        ack_uncertain_set, uncertain_set,
                        "workspace_recovery_uncertain_paths",
                        "Uncertain paths must be explicitly acknowledged.",
                        "Acknowledged uncertain paths are not actually uncertain.",
                    )
                    self._require_exact_acknowledgments(
                        ack_backup_set, backup_loss_set,
                        "workspace_recovery_backup_loss",
                        "Paths with unavailable backups must be explicitly acknowledged.",
                        "Acknowledged backup-loss paths do not have backup problems.",
                    )

                    result_applied = inspection["paths_applied"]
                    result_not_applied = inspection["paths_not_applied"]
                    result_ack_uncertain = sorted(uncertain_set)
                    result_ack_backup = sorted(backup_loss_set)
                    for item in entries:
                        if item.get("backup_name") is None:
                            item["backup_cleanup_status"] = "not_required"
                        elif item["path"] in backup_loss_set:
                            item["backup_cleanup_status"] = "acknowledged_loss"
                        else:
                            item["backup_cleanup_status"] = "verified"
                    journal["state"] = "finalizing"
                    journal["finalization"] = {
                        "started_at": _utc_now(),
                        "acknowledged_uncertain": result_ack_uncertain,
                        "acknowledged_backup_loss": result_ack_backup,
                        "paths_applied": result_applied,
                        "paths_not_applied": result_not_applied,
                        "review_cleanup_status": "pending",
                    }
                    self._write_journal_during_finalization(run_fd, journal)

                # === Stage 1: Crash-safe backup removal ===
                backups_removed: list[str] = []
                for item in entries:
                    backup_name = item.get("backup_name")
                    if backup_name is None:
                        continue
                    bstatus = item.get("backup_cleanup_status")
                    if bstatus == "removed":
                        self._ensure_absent_during_finalization(
                            run_fd, backup_name,
                            "A previously finalized backup file still exists. Remaining recovery data was preserved.",
                        )
                        backups_removed.append(backup_name)
                        continue
                    if bstatus == "verified":
                        # Distinguish backups never verified/started for removal from already-removed ones.
                        if self._verify_backup_file(run_fd, backup_name, item.get("backup_sha256")) != "available":
                            raise AppError(
                                409, "workspace_recovery_backup_loss",
                                "A previously verified backup is missing or corrupted before removal. Remaining recovery data was preserved.",
                                {"path": item["path"]},
                            )
                        item["backup_cleanup_status"] = "removing"
                        self._write_journal_during_finalization(run_fd, journal)
                    elif bstatus == "acknowledged_loss":
                        item["backup_cleanup_status"] = "removing"
                        self._write_journal_during_finalization(run_fd, journal)
                    elif bstatus != "removing":
                        raise AppError(409, "workspace_journal_invalid",
                                       "Backup cleanup state cannot guarantee safe retry. Remaining recovery data was preserved.")

                    # bstatus is now "removing": safe to unlink (FileNotFoundError only allowed here).
                    try:
                        os.unlink(backup_name, dir_fd=run_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise AppError(500, "workspace_finalization_failed",
                                       "A backup file could not be removed. Retry finalization.") from exc
                    self._ensure_absent_during_finalization(
                        run_fd, backup_name,
                        "A backup file persists after removal. Retry finalization.",
                    )
                    item["backup_cleanup_status"] = "removed"
                    backups_removed.append(backup_name)
                    self._write_journal_during_finalization(run_fd, journal)

                # === Stage 2: Crash-safe review removal ===
                fin = journal["finalization"]
                review_name = f"review-{review_id}.json"
                rstatus = fin.get("review_cleanup_status")
                if rstatus == "pending":
                    fin["review_cleanup_status"] = "removing"
                    self._write_journal_during_finalization(run_fd, journal)
                    rstatus = "removing"
                if rstatus == "removing":
                    try:
                        os.unlink(review_name, dir_fd=run_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        raise AppError(500, "workspace_finalization_failed",
                                       "The review file could not be removed. Retry finalization.") from exc
                    self._ensure_absent_during_finalization(
                        run_fd, review_name,
                        "The review file persists after removal. Retry finalization.",
                    )
                    fin["review_cleanup_status"] = "removed"
                    self._write_journal_during_finalization(run_fd, journal)
                elif rstatus == "removed":
                    self._ensure_absent_during_finalization(
                        run_fd, review_name,
                        "The review file persists after finalized state. Retry finalization.",
                    )
                else:
                    raise AppError(409, "workspace_journal_invalid",
                                   "Review cleanup state cannot guarantee safe retry. Remaining recovery data was preserved.")

                # === Stage 3: Verify all required cleanup completed before removing journal ===
                for item in entries:
                    backup_name = item.get("backup_name")
                    if backup_name is not None:
                        if item.get("backup_cleanup_status") != "removed":
                            raise AppError(500, "workspace_finalization_failed",
                                           "Backup cleanup could not be verified before removing the journal.")
                        self._ensure_absent_during_finalization(
                            run_fd, backup_name,
                            "Backup cleanup could not be verified before removing the journal.",
                        )
                if fin.get("review_cleanup_status") != "removed":
                    raise AppError(500, "workspace_finalization_failed",
                                   "Review cleanup could not be verified before removing the journal.")
                self._ensure_absent_during_finalization(
                    run_fd, review_name,
                    "Review cleanup could not be verified before removing the journal.",
                )

                # === Stage 4: Remove journal ===
                os.fsync(run_fd)
                try:
                    os.unlink("apply-journal.json", dir_fd=run_fd)
                except OSError as exc:
                    raise AppError(500, "workspace_finalization_failed",
                                   "The apply journal could not be removed. Retry finalization.") from exc
                os.fsync(run_fd)
                self._ensure_absent_during_finalization(
                    run_fd, "apply-journal.json",
                    "The apply journal persists after removal.",
                )

                return {
                    "project_id": project_id,
                    "run_id": run_id,
                    "status": "finalized",
                    "paths_applied": result_applied,
                    "paths_not_applied": result_not_applied,
                    "paths_acknowledged_uncertain": result_ack_uncertain,
                    "paths_acknowledged_backup_loss": result_ack_backup,
                    "backups_removed": backups_removed,
                    "review_removed": True,
                }
            finally:
                os.close(run_fd)

    @staticmethod
    def _require_exact_acknowledgments(
        provided: set[str],
        required: set[str],
        missing_code: str,
        missing_message: str,
        extra_message: str,
    ) -> None:
        extra = provided - required
        if extra:
            raise AppError(400, "workspace_recovery_invalid_acknowledgment", extra_message, {"paths": sorted(extra)})
        missing = required - provided
        if missing:
            raise AppError(409, missing_code, missing_message, {"paths": sorted(missing)})

    def discard_workspace(self, project_id: str, run_id: str) -> dict[str, object]:
        self._require_association(project_id, run_id)
        with self._workspace_lock(project_id, run_id):
            root_fd = self._open_workspace_root(create=False)
            project_fd = -1
            try:
                project_fd = self._open_project_directory(root_fd, project_id, create=False)
                verify_fd = self._open_run_directory(project_fd, run_id)
                if verify_fd is None:
                    raise AppError(404, "workspace_not_found", "No workspace exists for this run.")
                try:
                    if self._file_exists_at(verify_fd, "apply-journal.json"):
                        raise AppError(
                            409, "workspace_recovery_required",
                            "Workspace recovery data must be explicitly finalized before discard.",
                        )
                finally:
                    os.close(verify_fd)
                self._mark_recovery_required(project_fd, run_id)
                self._remove_reserved_workspace(project_fd, run_id)
            except FileNotFoundError as exc:
                raise AppError(404, "workspace_not_found", "No workspace exists for this run.") from exc
            except OSError as exc:
                if project_fd >= 0:
                    try:
                        self._mark_recovery_required(project_fd, run_id)
                    except OSError:
                        pass
                raise AppError(
                    500, "workspace_recovery_required", "Workspace removal could not be confirmed.",
                    {"project_id": project_id, "run_id": run_id},
                ) from exc
            finally:
                for fd in (project_fd, root_fd):
                    if isinstance(fd, int) and fd >= 0:
                        os.close(fd)
            return {"project_id": project_id, "run_id": run_id, "status": "discarded"}

    @staticmethod
    def _open_locks_directory(root_fd: int) -> int:
        fd = -1
        success = False
        try:
            while True:
                try:
                    fd = os.open(".locks", _DIRECTORY_FLAGS, dir_fd=root_fd)
                    break
                except FileNotFoundError:
                    try:
                        os.mkdir(".locks", 0o700, dir_fd=root_fd)
                    except FileExistsError:
                        pass
                    except OSError as exc:
                        raise AppError(
                            500, "workspace_storage_unavailable",
                            "The workspace lock directory could not be created."
                        ) from exc
                except OSError as exc:
                    if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                        raise AppError(
                            403, "workspace_path_unsafe",
                            "The workspace lock directory is not safe."
                        ) from exc
                    raise
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
                raise AppError(403, "workspace_path_unsafe", "The workspace lock directory is not safe.")
            mode = stat.S_IMODE(info.st_mode)
            if mode != 0o700:
                try:
                    os.fchmod(fd, 0o700)
                except OSError as exc:
                    raise AppError(
                        500, "workspace_storage_unavailable",
                        "The workspace lock directory permissions could not be fixed."
                    ) from exc
                info = os.fstat(fd)
                if stat.S_IMODE(info.st_mode) != 0o700:
                    raise AppError(403, "workspace_path_unsafe", "The workspace lock directory is not safe.")
            success = True
            return fd
        finally:
            if not success and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    @contextmanager
    def _workspace_lock(
        self,
        project_id: str,
        run_id: str,
        *,
        create_root: bool = False,
        shared: bool = False,
    ):
        root_fd = self._open_workspace_root(create=create_root)
        locks_fd = -1
        lock_fd = -1
        try:
            try:
                locks_fd = self._open_locks_directory(root_fd)
                lock_fd = os.open(
                    f"{project_id}-{run_id}.lock",
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=locks_fd,
                )
                info = os.fstat(lock_fd)
                if (not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.geteuid()
                        or info.st_nlink != 1):
                    raise AppError(403, "workspace_path_unsafe", "The workspace lock file is not safe.")
                if info.st_mode & 0o077:
                    os.fchmod(lock_fd, 0o600)
            except AppError:
                raise
            except OSError as exc:
                raise AppError(409, "workspace_path_unsafe", "The workspace lock file could not be opened safely.") from exc
            finally:
                if locks_fd >= 0:
                    os.close(locks_fd)
                    locks_fd = -1
                os.close(root_fd)
                root_fd = -1
            fcntl.flock(lock_fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(lock_fd)
            if locks_fd >= 0:
                os.close(locks_fd)
            if root_fd >= 0:
                os.close(root_fd)

    def _require_association(self, project_id: str, run_id: str):
        if not isinstance(project_id, str) or not _ID.fullmatch(project_id):
            raise AppError(400, "invalid_project_id", "The project identifier is invalid.")
        if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
            raise AppError(400, "invalid_run_id", "The run identifier is invalid.")
        project = self.projects.require(project_id)
        run = self.tasks.get_run(run_id)
        if run["project_id"] != project_id:
            raise AppError(409, "workspace_run_project_mismatch", "The run does not belong to this project.")
        return project

    def _open_workspace_root(self, *, create: bool) -> int:
        try:
            data_fd = _open_absolute_directory(self.platform_data_dir)
        except OSError as exc:
            if not create and exc.errno == errno.ENOENT:
                raise AppError(404, "workspace_not_found", "No workspace exists for this run.") from exc
            raise AppError(500, "workspace_storage_unavailable", "The platform data directory is unavailable.") from exc
        try:
            data_info = os.fstat(data_fd)
            if data_info.st_uid != os.geteuid() or data_info.st_mode & 0o077:
                raise AppError(403, "workspace_storage_not_private", "The platform data directory is not private.")
            try:
                root_fd = os.open("workspaces", _DIRECTORY_FLAGS, dir_fd=data_fd)
            except FileNotFoundError:
                if not create:
                    raise AppError(404, "workspace_not_found", "No workspace exists for this run.")
                try:
                    os.mkdir("workspaces", 0o700, dir_fd=data_fd)
                except FileExistsError:
                    pass
                root_fd = os.open("workspaces", _DIRECTORY_FLAGS, dir_fd=data_fd)
            root_info = os.fstat(root_fd)
            if root_info.st_uid != os.geteuid() or not stat.S_ISDIR(root_info.st_mode):
                os.close(root_fd)
                raise AppError(403, "workspace_storage_not_private", "The workspace directory is not private.")
            if root_info.st_mode & 0o077:
                os.fchmod(root_fd, 0o700)
            return root_fd
        finally:
            os.close(data_fd)

    @staticmethod
    def _open_project_directory(root_fd: int, project_id: str, *, create: bool) -> int:
        try:
            fd = os.open(project_id, _DIRECTORY_FLAGS, dir_fd=root_fd)
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(project_id, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
            fd = os.open(project_id, _DIRECTORY_FLAGS, dir_fd=root_fd)
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
            os.close(fd)
            raise AppError(403, "workspace_path_unsafe", "The workspace project directory is not safe.")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o700)
        return fd

    @staticmethod
    def _open_run_directory(project_fd: int, run_id: str) -> int | None:
        try:
            fd = os.open(run_id, _DIRECTORY_FLAGS, dir_fd=project_fd)
        except FileNotFoundError:
            return None
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or not stat.S_ISDIR(info.st_mode):
            os.close(fd)
            raise AppError(403, "workspace_path_unsafe", "The workspace run directory is not safe.")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o700)
        return fd

    def _open_workspace_project_run(self, project_id: str, run_id: str) -> int:
        root_fd = self._open_workspace_root(create=False)
        try:
            project_fd = self._open_project_directory(root_fd, project_id, create=False)
        finally:
            os.close(root_fd)
        run_fd = self._open_run_directory(project_fd, run_id)
        if run_fd is None:
            os.close(project_fd)
            raise AppError(404, "workspace_not_found", "No workspace exists for this run.")
        os.close(project_fd)
        return run_fd

    @staticmethod
    def _identity(info: os.stat_result) -> dict[str, int]:
        return {
            "device": info.st_dev, "inode": info.st_ino, "ctime_ns": info.st_ctime_ns,
            "uid": info.st_uid, "gid": info.st_gid, "links": info.st_nlink,
        }

    def _review_signature(self, review: dict[str, object]) -> str:
        unsigned = {key: value for key, value in review.items() if key != "signature"}
        data = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return hmac.new(self._review_secret, data, hashlib.sha256).hexdigest()

    @staticmethod
    def _root_identity(info: os.stat_result) -> dict[str, int]:
        return {
            "device": info.st_dev, "inode": info.st_ino,
            "uid": info.st_uid, "gid": info.st_gid,
            "mode": stat.S_IMODE(info.st_mode),
        }

    @staticmethod
    def _entry_fingerprint(entry: dict[str, object] | None) -> str:
        data = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _regular_or_absent(entry: dict[str, object] | None) -> bool:
        return entry is None or entry.get("kind") == "file" and entry.get("copied", True) is not False

    @staticmethod
    def _change_action(old: dict[str, object] | None, new: dict[str, object] | None) -> str | None:
        if old is None and new is None:
            return None
        if old is None:
            return "added"
        if new is None:
            return "deleted"
        return "modified" if WorkspaceService._entry_changed(old, new) else None

    @staticmethod
    def _project_state_matches(old: dict[str, object] | None, new: dict[str, object] | None) -> bool:
        if old is None or new is None:
            return old is None and new is None
        if old.get("kind") != new.get("kind"):
            return False
        keys = {
            "file": ("mode", "special_mode", "size", "mtime_ns", "sha256", "device", "inode", "ctime_ns", "uid", "gid", "links", "has_xattrs"),
            "directory": ("mode", "device", "inode", "uid", "gid"),
            "symlink": ("size", "mtime_ns", "target", "device", "inode", "ctime_ns", "uid", "gid", "links"),
        }.get(old.get("kind"), ("mode", "device", "inode", "ctime_ns", "uid", "gid", "links"))
        return all(old.get(key) == new.get(key) for key in keys)

    @staticmethod
    def _parent_paths(path: str) -> tuple[str, ...]:
        parts = path.split("/")
        return tuple("/".join(parts[:index]) for index in range(1, len(parts)))

    @staticmethod
    def _review_entries(review: dict[str, object]) -> dict[str, dict[str, object]]:
        changes = review.get("changes")
        if not isinstance(changes, dict):
            raise AppError(409, "workspace_review_stale", "The saved workspace review is invalid.")
        entries: dict[str, dict[str, object]] = {}
        for group in changes.values():
            if not isinstance(group, list):
                raise AppError(409, "workspace_review_stale", "The saved workspace review is invalid.")
            for entry in group:
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    raise AppError(409, "workspace_review_stale", "The saved workspace review is invalid.")
                entries[entry["path"]] = entry
        return entries

    def _open_project_root(self, project) -> tuple[int, Path]:
        source_path = canonical_project_path(project.path)
        if source_path.as_posix() != project.path:
            raise self._source_changed()
        try:
            return _open_absolute_directory(source_path, preserve_atime=True), source_path
        except OSError as exc:
            raise self._source_changed() from exc

    @staticmethod
    def _open_parent(
        root_fd: int, parts: tuple[str, ...], expected: dict[str, dict[str, object]] | None = None
    ) -> int:
        fd = os.dup(root_fd)
        prefix: list[str] = []
        try:
            for part in parts[:-1]:
                prefix.append(part)
                path = "/".join(prefix)
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise AppError(409, "workspace_path_unsafe", "A parent path is not a safe directory.")
                next_fd = os.open(part, _SOURCE_DIRECTORY_FLAGS, dir_fd=fd)
                opened = os.fstat(next_fd)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    os.close(next_fd)
                    raise AppError(409, "workspace_path_unsafe", "A parent directory changed during access.")
                if expected is not None:
                    current = {
                        "kind": "directory", "mode": stat.S_IMODE(opened.st_mode) & 0o777,
                        "copied": True, **WorkspaceService._identity(opened),
                    }
                    if not WorkspaceService._project_state_matches(expected.get(path), current):
                        os.close(next_fd)
                        raise AppError(409, "workspace_review_stale", "A parent directory changed after review.", {"path": path})
                os.close(fd)
                fd = next_fd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _scan_one(self, parent_fd: int, name: str) -> dict[str, object] | None:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        mode = stat.S_IMODE(info.st_mode) & 0o777
        if stat.S_ISREG(info.st_mode):
            fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
            try:
                before = os.fstat(fd)
                if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino) or before.st_nlink != 1:
                    raise AppError(409, "workspace_path_unsafe", "The file identity or hardlink count is unsafe.")
                has_xattrs = self._has_xattrs(fd)
                data = _read_fd(fd, self.max_bytes)
                after = os.fstat(fd)
            finally:
                os.close(fd)
            path_after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if _stat_snapshot(before) != _stat_snapshot(after) or _stat_snapshot(before) != _stat_snapshot(path_after) or len(data) != before.st_size:
                raise AppError(409, "workspace_path_changed", "The file changed during inspection.")
            return {
                "kind": "file", "mode": mode, "size": len(data), "mtime_ns": before.st_mtime_ns,
                "sha256": hashlib.sha256(data).hexdigest(), "copied": True,
                "special_mode": before.st_mode & _SPECIAL_MODE_BITS,
                "has_xattrs": has_xattrs, **self._identity(before),
            }
        if stat.S_ISDIR(info.st_mode):
            return {"kind": "directory", "mode": mode, "copied": True, **self._identity(info)}
        if stat.S_ISLNK(info.st_mode):
            after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if _stat_snapshot(info) != _stat_snapshot(after):
                raise AppError(409, "workspace_path_changed", "The path changed during inspection.")
            return {"kind": "symlink", "size": info.st_size,
                    "mtime_ns": info.st_mtime_ns, "copied": True, **self._identity(info)}
        return {"kind": "special", "mode": mode, "copied": True, **self._identity(info)}

    def _read_regular_at(self, parent_fd: int, name: str) -> bytes:
        current = self._scan_one(parent_fd, name)
        if current is None or current.get("kind") != "file" or current.get("links") != 1:
            raise AppError(409, "workspace_path_unsafe", "Only a regular unlinked file can be read for apply.")
        fd = os.open(name, _FILE_FLAGS, dir_fd=parent_fd)
        try:
            before = os.fstat(fd)
            data = _read_fd(fd, self.max_bytes)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        path_after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if _stat_snapshot(before) != _stat_snapshot(after) or _stat_snapshot(before) != _stat_snapshot(path_after) or len(data) != before.st_size:
            raise AppError(409, "workspace_path_changed", "The file changed during apply preparation.")
        return data

    @staticmethod
    def _has_xattrs(fd: int) -> bool:
        try:
            return bool(os.listxattr(fd))
        except OSError as exc:
            if exc.errno in _UNSUPPORTED_XATTR_ERRNOS:
                return False
            raise AppError(409, "workspace_xattr_inspection_failed", "File metadata could not be checked safely.") from exc

    def _read_workspace_change(self, run_fd: int, path: str, review_entry: dict[str, object]) -> bytes | None:
        if review_entry.get("workspace") is None:
            return None
        content_fd = os.open("content", _DIRECTORY_FLAGS, dir_fd=run_fd)
        try:
            parts = tuple(path.split("/"))
            parent_fd = self._open_parent(content_fd, parts)
            try:
                current = self._scan_one(parent_fd, parts[-1])
                if self._entry_fingerprint(current) != review_entry.get("workspace_fingerprint"):
                    raise AppError(409, "workspace_review_stale", "The workspace file changed after review.", {"path": path})
                if current is None or current.get("kind") != "file" or current.get("links") != 1:
                    raise AppError(409, "workspace_path_unsafe", "The workspace change is not a safe regular file.")
                return self._read_regular_at(parent_fd, parts[-1])
            finally:
                os.close(parent_fd)
        finally:
            os.close(content_fd)

    def _read_project_change(self, project, path: str, expected: dict[str, object]) -> bytes:
        root_fd, _ = self._open_project_root(project)
        try:
            parts = tuple(path.split("/"))
            parent_fd = self._open_parent(root_fd, parts)
            try:
                current = self._scan_one(parent_fd, parts[-1])
                if not self._project_state_matches(expected, current):
                    raise AppError(409, "workspace_review_stale", "The original file changed after review.", {"path": path})
                return self._read_regular_at(parent_fd, parts[-1])
            finally:
                os.close(parent_fd)
        finally:
            os.close(root_fd)

    def _read_project_snapshot(self, project, path: str) -> dict[str, object] | None:
        root_fd, _ = self._open_project_root(project)
        try:
            parts = tuple(path.split("/"))
            parent_fd = self._open_parent(root_fd, parts)
            try:
                return self._scan_one(parent_fd, parts[-1])
            finally:
                os.close(parent_fd)
        except FileNotFoundError:
            return None
        finally:
            os.close(root_fd)

    def _project_entry_exists(self, project, path: str, name: str) -> bool:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name):
            raise AppError(409, "workspace_journal_invalid", "The apply journal contains an invalid temporary filename.")
        root_fd, _ = self._open_project_root(project)
        try:
            parent_fd = self._open_parent(root_fd, tuple(path.split("/")))
            try:
                return self._file_exists_at(parent_fd, name)
            finally:
                os.close(parent_fd)
        finally:
            os.close(root_fd)

    @staticmethod
    def _file_exists_at(directory_fd: int, name: str) -> bool:
        try:
            os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise AppError(
                500, "workspace_storage_unavailable",
                "Workspace filesystem metadata could not be inspected safely.",
            ) from exc

    @staticmethod
    def _write_all(fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "workspace write made no progress")
            view = view[written:]

    def _write_private_bytes(self, directory_fd: int, name: str, data: bytes) -> None:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=directory_fd)
        try:
            self._write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(directory_fd)

    def _write_private_json(
        self, directory_fd: int, name: str, value: dict[str, object], *, replace: bool = True
    ) -> None:
        if name == "apply-journal.json":
            unsigned = {key: item for key, item in value.items() if key != "integrity_sha256"}
            value["integrity_sha256"] = hashlib.sha256(
                json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            ).hexdigest()
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
        if len(data) > _MANIFEST_LIMIT:
            raise AppError(413, "workspace_journal_too_large", "Workspace review or recovery data exceeds its safety limit.")
        temp = f".metadata-{secrets.token_hex(16)}.tmp"
        try:
            self._write_private_bytes(directory_fd, temp, data)
            if replace:
                os.replace(temp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            else:
                os.link(temp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
                os.unlink(temp, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            try:
                os.unlink(temp, dir_fd=directory_fd)
            except FileNotFoundError:
                pass

    def _read_private_bytes(self, directory_fd: int, name: str) -> bytes:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name):
            raise AppError(409, "workspace_journal_invalid", "A recovery data filename is invalid.")
        fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise AppError(409, "workspace_journal_invalid", "Recovery data is not a private regular file.")
            return _read_fd(fd, max(_MANIFEST_LIMIT, self.max_bytes))
        finally:
            os.close(fd)

    def _read_private_json(self, directory_fd: int, name: str) -> dict[str, object]:
        try:
            value = json.loads(self._read_private_bytes(directory_fd, name).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(409, "workspace_journal_invalid", "Workspace review or recovery data is missing or corrupt.") from exc
        if not isinstance(value, dict):
            raise AppError(409, "workspace_journal_invalid", "Workspace review or recovery data is invalid.")
        return value

    def _verify_source_root(self, source_fd: int, source_path: Path) -> None:
        info = os.fstat(source_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise self._source_changed()
        try:
            current_path_info = os.stat(source_path, follow_symlinks=False)
        except OSError as exc:
            raise self._source_changed() from exc
        if stat.S_ISLNK(current_path_info.st_mode) or (current_path_info.st_dev, current_path_info.st_ino) != (info.st_dev, info.st_ino):
            raise self._source_changed()

    @staticmethod
    def _source_changed() -> AppError:
        return AppError(409, "workspace_source_changed", "The project changed during workspace preparation.")

    def _count_entry(self, budget: dict[str, int]) -> None:
        budget["files"] += 1
        if budget["files"] > self.max_files:
            raise AppError(413, "workspace_file_limit", "The project exceeds the workspace file-count limit.")

    def _copy_directory(
        self,
        source_fd: int,
        destination_fd: int,
        prefix: str,
        baseline: dict[str, dict[str, object]],
        unsupported: list[dict[str, object]],
        budget: dict[str, int],
    ) -> None:
        before = os.fstat(source_fd)
        with os.scandir(source_fd) as scanned:
            names = sorted(entry.name for entry in scanned)
        for name in names:
            self._count_entry(budget)
            path = f"{prefix}/{name}" if prefix else name
            info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode) & 0o777
            if stat.S_ISDIR(info.st_mode):
                os.mkdir(name, 0o700, dir_fd=destination_fd)
                try:
                    source_child = os.open(name, _SOURCE_DIRECTORY_FLAGS, dir_fd=source_fd)
                except PermissionError as exc:
                    raise AppError(
                        403, "workspace_source_unavailable",
                        "A project directory cannot be read without changing its access time.",
                    ) from exc
                destination_child = os.open(name, _DIRECTORY_FLAGS, dir_fd=destination_fd)
                try:
                    if _stat_snapshot(info) != _stat_snapshot(os.fstat(source_child)):
                        raise self._source_changed()
                    self._copy_directory(
                        source_child, destination_child, path, baseline, unsupported, budget
                    )
                    after = os.fstat(source_child)
                    path_after = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                    if (_stat_snapshot(info) != _stat_snapshot(after)
                            or _stat_snapshot(info) != _stat_snapshot(path_after)):
                        raise self._source_changed()
                    os.fchmod(destination_child, mode)
                    os.utime(destination_child, ns=(info.st_atime_ns, info.st_mtime_ns))
                finally:
                    os.close(destination_child)
                    os.close(source_child)
                baseline[path] = {"kind": "directory", "mode": mode, "copied": True,
                                  **self._identity(info)}
            elif stat.S_ISREG(info.st_mode):
                if budget["bytes"] + info.st_size > self.max_bytes:
                    raise AppError(413, "workspace_byte_limit", "The project exceeds the workspace byte limit.")
                try:
                    source_file = os.open(name, _FILE_FLAGS, dir_fd=source_fd)
                except PermissionError as exc:
                    raise AppError(
                        403, "workspace_source_unavailable",
                        "A project file cannot be read without changing its access time.",
                    ) from exc
                destination_file = -1
                try:
                    before_file = os.fstat(source_file)
                    if _stat_snapshot(info) != _stat_snapshot(before_file) or not stat.S_ISREG(before_file.st_mode):
                        raise self._source_changed()
                    has_xattrs = self._has_xattrs(source_file)
                    destination_file = os.open(
                        name,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                        dir_fd=destination_fd,
                    )
                    digest, copied_size = self._stream_file(source_file, destination_file, budget)
                    after_file = os.fstat(source_file)
                    path_after = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                    if (_stat_snapshot(before_file) != _stat_snapshot(after_file)
                            or _stat_snapshot(before_file) != _stat_snapshot(path_after)
                            or copied_size != before_file.st_size):
                        raise self._source_changed()
                    os.fchmod(destination_file, mode)
                    os.utime(destination_file, ns=(before_file.st_atime_ns, before_file.st_mtime_ns))
                finally:
                    if destination_file >= 0:
                        os.close(destination_file)
                    os.close(source_file)
                baseline[path] = {
                    "kind": "file", "mode": mode, "size": copied_size,
                    "mtime_ns": before_file.st_mtime_ns, "sha256": digest, "copied": True,
                    "special_mode": before_file.st_mode & _SPECIAL_MODE_BITS,
                    "has_xattrs": has_xattrs,
                    **self._identity(before_file),
                }
                if (before_file.st_nlink != 1 or before_file.st_uid != os.geteuid()
                        or before_file.st_mode & _SPECIAL_MODE_BITS or has_xattrs):
                    unsupported.append({
                        "path": path, "kind": "file",
                        "reason": "File ownership, links, mode, or extended attributes are unsupported for apply.",
                    })
            elif stat.S_ISLNK(info.st_mode):
                after = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                if _stat_snapshot(info) != _stat_snapshot(after):
                    raise self._source_changed()
                baseline[path] = {"kind": "symlink", "size": info.st_size,
                                  "mtime_ns": info.st_mtime_ns, "copied": False,
                                  **self._identity(info)}
                unsupported.append({"path": path, "kind": "symlink",
                                    "reason": "Symlinks are reported but never copied."})
            else:
                after = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
                if _stat_snapshot(info) != _stat_snapshot(after):
                    raise self._source_changed()
                baseline[path] = {"kind": "special", "mode": mode, "copied": False}
                unsupported.append({"path": path, "kind": "special", "mode": mode,
                                    "reason": "Special filesystem entries are not copied."})
        after = os.fstat(source_fd)
        if _stat_snapshot(before) != _stat_snapshot(after):
            raise self._source_changed()

    def _stream_file(self, source_fd: int, destination_fd: int, budget: dict[str, int]) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(source_fd, _CHUNK_SIZE)
            if not chunk:
                break
            size += len(chunk)
            budget["bytes"] += len(chunk)
            if budget["bytes"] > self.max_bytes:
                raise AppError(413, "workspace_byte_limit", "The project exceeds the workspace byte limit.")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                written = os.write(destination_fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "workspace copy made no progress")
                view = view[written:]
        return digest.hexdigest(), size

    def _write_manifest(self, run_fd: int, manifest: dict[str, object]) -> None:
        data = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(data) > _MANIFEST_LIMIT:
            raise AppError(413, "workspace_manifest_too_large", "Workspace metadata exceeds its safety limit.")
        fd = os.open(
            "manifest.json",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=run_fd,
        )
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "manifest write made no progress")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def _read_manifest(self, run_fd: int) -> dict[str, Any] | None:
        try:
            fd = os.open("manifest.json", _FILE_FLAGS, dir_fd=run_fd)
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            try:
                manifest = json.loads(_read_fd(fd, _MANIFEST_LIMIT).decode("utf-8"))
            except (AppError, UnicodeDecodeError, json.JSONDecodeError):
                return None
            if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1
                    or manifest.get("state") != "ready" or not isinstance(manifest.get("baseline"), dict)
                    or not isinstance(manifest.get("unsupported_entries"), list)):
                return None
            return manifest
        finally:
            os.close(fd)

    @staticmethod
    def _has_recovery_marker(run_fd: int) -> bool:
        try:
            fd = os.open("recovery_required", _FILE_FLAGS, dir_fd=run_fd)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        os.close(fd)
        return True

    @staticmethod
    def _mark_recovery_required(project_fd: int, run_id: str) -> None:
        run_fd = os.open(run_id, _DIRECTORY_FLAGS, dir_fd=project_fd)
        try:
            try:
                fd = os.open(
                    "recovery_required",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=run_fd,
                )
            except FileExistsError:
                return
            try:
                os.write(fd, b"Workspace cleanup was not confirmed.\n")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(run_fd)
        finally:
            os.close(run_fd)

    def _scan_directory(
        self,
        directory_fd: int,
        prefix: str,
        entries: dict[str, dict[str, object]],
        unsupported: list[dict[str, object]],
        budget: dict[str, int],
        *,
        preserve_atime: bool = False,
    ) -> None:
        before = os.fstat(directory_fd)
        with os.scandir(directory_fd) as scanned:
            names = sorted(entry.name for entry in scanned)
        for name in names:
            self._count_entry(budget)
            path = f"{prefix}/{name}" if prefix else name
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode) & 0o777
            if stat.S_ISDIR(info.st_mode):
                child_fd = os.open(
                    name, _SOURCE_DIRECTORY_FLAGS if preserve_atime else _DIRECTORY_FLAGS,
                    dir_fd=directory_fd,
                )
                try:
                    if _stat_snapshot(info) != _stat_snapshot(os.fstat(child_fd)):
                        raise self._source_changed()
                    self._scan_directory(
                        child_fd, path, entries, unsupported, budget,
                        preserve_atime=preserve_atime,
                    )
                    after = os.fstat(child_fd)
                finally:
                    os.close(child_fd)
                path_after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if (_stat_snapshot(info) != _stat_snapshot(after)
                        or _stat_snapshot(info) != _stat_snapshot(path_after)):
                    raise self._source_changed()
                entries[path] = {
                    "kind": "directory", "mode": mode, "copied": True,
                    **self._identity(info),
                }
            elif stat.S_ISREG(info.st_mode):
                fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
                try:
                    before_file = os.fstat(fd)
                    if _stat_snapshot(info) != _stat_snapshot(before_file) or not stat.S_ISREG(before_file.st_mode):
                        raise self._source_changed()
                    has_xattrs = self._has_xattrs(fd)
                    digest = hashlib.sha256()
                    size = 0
                    while True:
                        chunk = os.read(fd, _CHUNK_SIZE)
                        if not chunk:
                            break
                        size += len(chunk)
                        budget["bytes"] += len(chunk)
                        if budget["bytes"] > self.max_bytes:
                            raise AppError(413, "workspace_byte_limit", "The workspace exceeds the inspection byte limit.")
                        digest.update(chunk)
                    after_file = os.fstat(fd)
                finally:
                    os.close(fd)
                path_after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if (_stat_snapshot(before_file) != _stat_snapshot(after_file)
                        or _stat_snapshot(before_file) != _stat_snapshot(path_after)
                        or size != before_file.st_size):
                    raise self._source_changed()
                entries[path] = {
                    "kind": "file", "mode": mode, "size": size,
                    "mtime_ns": before_file.st_mtime_ns, "sha256": digest.hexdigest(), "copied": True,
                    "special_mode": before_file.st_mode & _SPECIAL_MODE_BITS,
                    "has_xattrs": has_xattrs,
                    **self._identity(before_file),
                }
                if (before_file.st_nlink != 1 or before_file.st_uid != os.geteuid()
                        or before_file.st_mode & _SPECIAL_MODE_BITS or has_xattrs):
                    unsupported.append({
                        "path": path, "kind": "file",
                        "reason": "File ownership, links, mode, or extended attributes are unsupported for apply.",
                    })
            elif stat.S_ISLNK(info.st_mode):
                target = None if preserve_atime else os.readlink(name, dir_fd=directory_fd)
                after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if _stat_snapshot(info) != _stat_snapshot(after):
                    raise self._source_changed()
                entries[path] = {"kind": "symlink", "copied": True, **self._identity(info)}
                unsupported_entry = {"path": path, "kind": "symlink",
                                     "reason": "Symlinks are never followed during inspection."}
                if target is not None:
                    entries[path]["target"] = target
                    unsupported_entry["target"] = target
                unsupported.append(unsupported_entry)
            else:
                after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if _stat_snapshot(info) != _stat_snapshot(after):
                    raise self._source_changed()
                entries[path] = {
                    "kind": "special", "mode": mode, "copied": True,
                    **self._identity(info),
                }
                unsupported.append({"path": path, "kind": "special", "mode": mode,
                                    "reason": "Special filesystem entries are not inspected."})
        if _stat_snapshot(before) != _stat_snapshot(os.fstat(directory_fd)):
            raise self._source_changed()

    @staticmethod
    def _entry_changed(old: dict[str, object], new: dict[str, object]) -> bool:
        if old["kind"] != new["kind"]:
            return True
        kind = new["kind"]
        if kind == "file":
            return any(old.get(key) != new.get(key) for key in ("mode", "size", "mtime_ns", "sha256"))
        if kind == "directory":
            return old.get("mode") != new.get("mode")
        if kind == "symlink":
            return old.get("target") != new.get("target")
        return old != new

    def _remove_reserved_workspace(self, project_fd: int, run_id: str) -> None:
        info = os.stat(run_id, dir_fd=project_fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, "workspace reservation is not a directory")
        run_fd = os.open(run_id, _DIRECTORY_FLAGS, dir_fd=project_fd)
        try:
            opened = os.fstat(run_fd)
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise OSError(errno.ESTALE, "workspace reservation changed")
            self._remove_contents(run_fd)
        finally:
            os.close(run_fd)
        current = os.stat(run_id, dir_fd=project_fd, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            raise OSError(errno.ESTALE, "workspace reservation changed")
        os.rmdir(run_id, dir_fd=project_fd)

    def _remove_contents(self, directory_fd: int) -> None:
        with os.scandir(directory_fd) as scanned:
            names = [entry.name for entry in scanned]
        for name in names:
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                try:
                    opened = os.fstat(child_fd)
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        raise OSError(errno.ESTALE, "workspace entry changed")
                    self._remove_contents(child_fd)
                finally:
                    os.close(child_fd)
                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise OSError(errno.ESTALE, "workspace entry changed")
                os.rmdir(name, dir_fd=directory_fd)
            else:
                os.unlink(name, dir_fd=directory_fd)

