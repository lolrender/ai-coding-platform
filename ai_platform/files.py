from __future__ import annotations

import errno
import hashlib
import os
import secrets
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .security import AppError, map_os_error, relative_parts

_READ_CHUNK = 65536
_NUL_CHECK_BYTES = 8192
_TEMP_PREFIX = ".ai-platform-save-"
_TEMP_ATTEMPTS = 32
_SPECIAL_MODE_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX
_UNSUPPORTED_FSYNC_ERRNOS = {
    errno.EINVAL,
    getattr(errno, "ENOSYS", errno.EINVAL),
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}
_UNSUPPORTED_XATTR_ERRNOS = {
    getattr(errno, "ENOSYS", errno.EINVAL),
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}


@dataclass(frozen=True, slots=True)
class _Identity:
    device: int
    inode: int
    uid: int
    gid: int
    mode: int
    links: int


@dataclass(frozen=True, slots=True)
class _TargetSnapshot:
    identity: _Identity
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _DirIdentity:
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class _DirSnapshot:
    relative_parts: tuple[str, ...]
    identity: _DirIdentity


def _directory_snapshot(fd: int, relative_parts: tuple[str, ...]) -> _DirSnapshot:
    info = os.fstat(fd)
    return _DirSnapshot(
        relative_parts=relative_parts,
        identity=_DirIdentity(device=info.st_dev, inode=info.st_ino),
    )


def _identity(info: os.stat_result) -> _Identity:
    return _Identity(
        device=info.st_dev,
        inode=info.st_ino,
        uid=info.st_uid,
        gid=info.st_gid,
        mode=stat.S_IMODE(info.st_mode),
        links=info.st_nlink,
    )


def _read_bounded(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit + 1
    try:
        while remaining > 0:
            chunk = os.read(fd, min(_READ_CHUNK, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        raise map_os_error(exc) from exc
    return b"".join(chunks)


def _classify(data: bytes, limit: int) -> tuple[str, str | None, str | None]:
    if len(data) > limit:
        return "oversized", None, None
    if b"\x00" in data[:_NUL_CHECK_BYTES]:
        return "binary", "nul", None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "binary", "encoding", None
    return "text", None, hashlib.sha256(data).hexdigest()


def _same_file_state(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        _identity(before) == _identity(after)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
    )


def _has_extended_attributes(fd: int) -> bool:
    try:
        return bool(os.listxattr(fd))
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_XATTR_ERRNOS:
            return False
        raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    try:
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write")
            view = view[written:]
    except OSError as exc:
        raise _write_failed() from exc


def _root_revalidation_error(exc: OSError) -> AppError:
    if exc.errno == errno.ENOENT:
        return AppError(404, "project_root_not_found", "The project directory no longer exists.")
    if exc.errno == errno.EACCES:
        return AppError(403, "project_root_denied", "The project directory is not accessible.")
    return AppError(403, "project_root_changed", "The registered project root has changed.")


def _identity_changed() -> AppError:
    return AppError(409, "file_identity_changed", "The target file identity or metadata changed.")


def _write_failed() -> AppError:
    return AppError(500, "file_write_failed", "The file could not be saved safely.")


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


class ProjectFiles:
    def __init__(
        self,
        root: Path,
        max_file_bytes: int,
        max_dir_entries: int,
        max_path_length: int,
    ) -> None:
        self.root = root
        self.root_text = str(root)
        self.max_file_bytes = max_file_bytes
        self.max_dir_entries = max_dir_entries
        self.max_path_length = max_path_length

    def _check_root(self) -> None:
        try:
            resolved = self.root.resolve(strict=True)
        except FileNotFoundError as exc:
            raise AppError(404, "project_root_not_found", "The project directory no longer exists.") from exc
        except PermissionError as exc:
            raise AppError(403, "project_root_denied", "The project directory is not accessible.") from exc
        except OSError as exc:
            raise AppError(400, "project_root_invalid", "The project directory cannot be resolved.") from exc
        if resolved.as_posix() != self.root_text or not resolved.is_dir():
            raise AppError(403, "project_root_changed", "The registered project root has changed.")

    def _dir_flags(self) -> int:
        return os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

    def _open_dir(self, parts: tuple[str, ...]) -> int:
        fd, _ = self._open_dir_tracked(parts)
        return fd

    def _open_dir_tracked(
        self,
        parts: tuple[str, ...],
        *,
        expected: tuple[_DirSnapshot, ...] | None = None,
    ) -> tuple[int, tuple[_DirSnapshot, ...]]:
        self._check_root()
        try:
            fd = os.open(self.root_text, self._dir_flags())
        except OSError as exc:
            if expected is not None:
                raise _root_revalidation_error(exc) from exc
            raise map_os_error(exc) from exc
        try:
            root_snapshot = _directory_snapshot(fd, ())
        except OSError as exc:
            _close_quietly(fd)
            if expected is not None:
                raise _root_revalidation_error(exc) from exc
            raise map_os_error(exc) from exc
        if expected is not None and (not expected or root_snapshot != expected[0]):
            _close_quietly(fd)
            raise AppError(
                403,
                "project_root_changed",
                "The registered project root has changed.",
            )

        snapshots = [root_snapshot]
        try:
            for index, part in enumerate(parts, 1):
                info = os.stat(part, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    if expected is not None:
                        raise _identity_changed()
                    raise AppError(403, "symlink_rejected", "Symlinks are not allowed.")
                if not stat.S_ISDIR(info.st_mode):
                    if expected is not None:
                        raise _identity_changed()
                    raise AppError(400, "invalid_path", "A path component is not a directory.")
                next_fd = os.open(part, self._dir_flags(), dir_fd=fd)
                try:
                    next_snapshot = _directory_snapshot(next_fd, parts[:index])
                except BaseException:
                    _close_quietly(next_fd)
                    raise
                if expected is not None:
                    if index >= len(expected) or next_snapshot != expected[index]:
                        _close_quietly(next_fd)
                        raise _identity_changed()
                previous_fd = fd
                fd = next_fd
                try:
                    os.close(previous_fd)
                except OSError as exc:
                    raise map_os_error(exc) from exc
                snapshots.append(next_snapshot)
            if expected is not None and len(snapshots) != len(expected):
                raise _identity_changed()
            return fd, tuple(snapshots)
        except OSError as exc:
            _close_quietly(fd)
            if expected is not None:
                raise _identity_changed() from exc
            raise map_os_error(exc) from exc
        except AppError:
            _close_quietly(fd)
            raise

    def _open_file(self, parts: tuple[str, ...]) -> int:
        dir_fd = self._open_dir(parts[:-1])
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            return os.open(parts[-1], flags, dir_fd=dir_fd)
        except OSError as exc:
            raise map_os_error(exc) from exc
        finally:
            os.close(dir_fd)

    def list_directory(self, relative_path: str) -> dict[str, object]:
        parts = relative_parts(relative_path, self.max_path_length)
        fd = self._open_dir(parts)
        entries: list[dict[str, object]] = []
        truncated = False
        try:
            with os.scandir(fd) as scanned:
                for entry in scanned:
                    if entry.name == ".git":
                        continue
                    try:
                        entry.name.encode("utf-8")
                        info = entry.stat(follow_symlinks=False)
                    except (UnicodeEncodeError, OSError):
                        continue
                    if stat.S_ISLNK(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        entry_type = "directory"
                        size = None
                    elif stat.S_ISREG(info.st_mode):
                        entry_type = "file"
                        size = info.st_size
                    else:
                        continue
                    if len(entries) >= self.max_dir_entries:
                        truncated = True
                        break
                    entries.append(
                        {
                            "name": entry.name,
                            "path": "/".join((*parts, entry.name)),
                            "type": entry_type,
                            "size": size,
                            "modified_at": datetime.fromtimestamp(
                                info.st_mtime, timezone.utc
                            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
                        }
                    )
        finally:
            os.close(fd)
        entries.sort(key=lambda item: (item["type"] != "directory", str(item["name"]).casefold()))
        return {
            "path": "/".join(parts),
            "entries": entries,
            "truncated": truncated,
        }

    def read_text_file(self, relative_path: str) -> dict[str, object]:
        parts = relative_parts(relative_path, self.max_path_length)
        if not parts:
            raise AppError(400, "file_path_required", "A file path is required.")
        fd = self._open_file(parts)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise AppError(400, "not_a_file", "The requested path is not a regular file.")
            if info.st_size > self.max_file_bytes:
                raise AppError(413, "file_too_large", "The requested file is too large to display.")
            chunks: list[bytes] = []
            remaining = self.max_file_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        finally:
            os.close(fd)
        if len(data) > self.max_file_bytes:
            raise AppError(413, "file_too_large", "The requested file is too large to display.")
        if b"\x00" in data[:8192]:
            raise AppError(415, "binary_file", "Binary files cannot be displayed.")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AppError(415, "unsupported_encoding", "The file is not valid UTF-8 text.") from exc
        return {
            "path": "/".join(parts),
            "content": content,
            "size": len(data),
        }

    def _open_target(self, parent_fd: int, name: str) -> int:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            raise map_os_error(exc) from exc

    def _metadata_from_fd(self, fd: int) -> tuple[dict[str, object], bool]:
        try:
            before = os.fstat(fd)
        except OSError as exc:
            raise map_os_error(exc) from exc
        if not stat.S_ISREG(before.st_mode):
            raise AppError(400, "not_a_file", "The requested path is not a regular file.")
        limit = self.max_file_bytes
        if before.st_size > limit:
            try:
                after = os.fstat(fd)
            except OSError as exc:
                raise map_os_error(exc) from exc
            return (
                {
                    "size": after.st_size,
                    "mtime_ns": after.st_mtime_ns,
                    "sha256": None,
                    "kind": "oversized",
                    "editable": False,
                },
                _same_file_state(before, after),
            )
        data = _read_bounded(fd, limit)
        try:
            after = os.fstat(fd)
        except OSError as exc:
            raise map_os_error(exc) from exc
        if len(data) > limit or after.st_size > limit:
            return (
                {
                    "size": max(after.st_size, len(data)),
                    "mtime_ns": after.st_mtime_ns,
                    "sha256": None,
                    "kind": "oversized",
                    "editable": False,
                },
                _same_file_state(before, after) and len(data) == after.st_size,
            )
        kind, _, digest = _classify(data, limit)
        stable = _same_file_state(before, after) and len(data) == after.st_size
        return (
            {
                "size": after.st_size,
                "mtime_ns": after.st_mtime_ns,
                "sha256": digest,
                "kind": kind,
                "editable": kind == "text",
            },
            stable,
        )

    def stat_text_file(self, relative_path: str) -> dict[str, object]:
        parts = relative_parts(relative_path, self.max_path_length)
        if not parts:
            raise AppError(400, "file_path_required", "A file path is required.")
        parent_fd = self._open_dir(parts[:-1])
        try:
            metadata: dict[str, object] | None = None
            for _ in range(2):
                fd = self._open_target(parent_fd, parts[-1])
                try:
                    metadata, stable = self._metadata_from_fd(fd)
                finally:
                    _close_quietly(fd)
                if stable:
                    break
            if metadata is None:
                raise AppError(400, "file_operation_failed", "The requested file operation failed.")
            return {"path": "/".join(parts), **metadata}
        finally:
            _close_quietly(parent_fd)

    def _reject_extended_attributes(self, fd: int) -> None:
        try:
            if _has_extended_attributes(fd):
                raise _identity_changed()
        except OSError as exc:
            raise _identity_changed() from exc

    def _inspect_save_target(self, fd: int) -> _TargetSnapshot:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise _identity_changed() from exc
        if not stat.S_ISREG(info.st_mode):
            raise AppError(400, "not_a_file", "The requested path is not a regular file.")
        if info.st_uid != os.geteuid():
            raise _identity_changed()
        if info.st_nlink != 1:
            raise _identity_changed()
        if stat.S_IMODE(info.st_mode) & _SPECIAL_MODE_BITS:
            raise _identity_changed()
        self._reject_extended_attributes(fd)
        limit = self.max_file_bytes
        if info.st_size > limit:
            raise AppError(413, "file_too_large", "The requested file is too large to edit.")
        data = _read_bounded(fd, limit)
        if len(data) > limit:
            raise AppError(413, "file_too_large", "The requested file is too large to edit.")
        kind, reason, digest = _classify(data, limit)
        if kind == "oversized":
            raise AppError(413, "file_too_large", "The requested file is too large to edit.")
        if kind != "text":
            if reason == "nul":
                raise AppError(415, "binary_file", "Binary files cannot be edited.")
            raise AppError(415, "unsupported_encoding", "The file is not valid UTF-8 text.")
        if digest is None:
            raise AppError(500, "file_operation_failed", "The file could not be read safely.")
        try:
            after = os.fstat(fd)
        except OSError as exc:
            raise _identity_changed() from exc
        if after.st_size > limit:
            raise AppError(413, "file_too_large", "The requested file is too large to edit.")
        return _TargetSnapshot(
            identity=_identity(info),
            size=after.st_size,
            mtime_ns=after.st_mtime_ns,
            sha256=digest,
        )

    def _conflict(self, snapshot: _TargetSnapshot) -> AppError:
        return AppError(
            409,
            "file_conflict",
            "The file changed on disk since it was loaded.",
            {
                "current_sha256": snapshot.sha256,
                "current_mtime_ns": snapshot.mtime_ns,
                "current_size": snapshot.size,
            },
        )

    def _create_temp(self, parent_fd: int) -> tuple[int, str]:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        for _ in range(_TEMP_ATTEMPTS):
            name = f"{_TEMP_PREFIX}{secrets.token_hex(16)}.tmp"
            try:
                fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
            except FileExistsError:
                continue
            except OSError as exc:
                raise _write_failed() from exc
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                _close_quietly(fd)
                try:
                    os.unlink(name, dir_fd=parent_fd)
                except OSError:
                    pass
                raise _write_failed() from exc
            return fd, name
        raise _write_failed()

    def _apply_temp_metadata(self, fd: int, snapshot: _TargetSnapshot) -> None:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise _write_failed() from exc
        if info.st_gid != snapshot.identity.gid:
            try:
                os.fchown(fd, -1, snapshot.identity.gid)
            except OSError as exc:
                raise _identity_changed() from exc
        if info.st_uid != snapshot.identity.uid:
            try:
                os.fchown(fd, snapshot.identity.uid, -1)
            except OSError as exc:
                raise _identity_changed() from exc
        try:
            os.fchmod(fd, snapshot.identity.mode)
        except OSError as exc:
            raise _identity_changed() from exc
        self._reject_extended_attributes(fd)
        try:
            final_info = os.fstat(fd)
        except OSError as exc:
            raise _write_failed() from exc
        if (
            final_info.st_uid != snapshot.identity.uid
            or final_info.st_gid != snapshot.identity.gid
            or stat.S_IMODE(final_info.st_mode) != snapshot.identity.mode
            or final_info.st_nlink != 1
        ):
            raise _identity_changed()

    def _recheck_target(
        self, parent_fd: int, name: str, initial: _TargetSnapshot
    ) -> _TargetSnapshot:
        try:
            fd = self._open_target(parent_fd, name)
        except AppError as exc:
            raise _identity_changed() from exc
        try:
            try:
                info = os.fstat(fd)
            except OSError as exc:
                raise _identity_changed() from exc
            if not stat.S_ISREG(info.st_mode) or _identity(info) != initial.identity:
                raise _identity_changed()
            self._reject_extended_attributes(fd)
            limit = self.max_file_bytes
            if info.st_size > limit:
                raise AppError(413, "file_too_large", "The requested file is too large to edit.")
            data = _read_bounded(fd, limit)
            if len(data) > limit:
                raise AppError(413, "file_too_large", "The requested file is too large to edit.")
            kind, reason, digest = _classify(data, limit)
            if kind == "oversized":
                raise AppError(413, "file_too_large", "The requested file is too large to edit.")
            if kind != "text":
                if reason == "nul":
                    raise AppError(415, "binary_file", "Binary files cannot be edited.")
                raise AppError(415, "unsupported_encoding", "The file is not valid UTF-8 text.")
            try:
                after = os.fstat(fd)
            except OSError as exc:
                raise _identity_changed() from exc
            if _identity(after) != initial.identity:
                raise _identity_changed()
            if after.st_size > limit:
                raise AppError(413, "file_too_large", "The requested file is too large to edit.")
            if digest is None:
                raise AppError(500, "file_operation_failed", "The file could not be read safely.")
            if len(data) != after.st_size:
                raise self._conflict(
                    _TargetSnapshot(
                        identity=initial.identity,
                        size=after.st_size,
                        mtime_ns=after.st_mtime_ns,
                        sha256=digest,
                    )
                )
            return _TargetSnapshot(
                identity=initial.identity,
                size=len(data),
                mtime_ns=after.st_mtime_ns,
                sha256=digest,
            )
        finally:
            _close_quietly(fd)

    def _fsync_directory(self, fd: int) -> None:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno in _UNSUPPORTED_FSYNC_ERRNOS:
                return
            raise _write_failed() from exc

    def _verify_replacement(
        self,
        parent_fd: int,
        name: str,
        temp_identity: _Identity,
        expected_size: int,
        expected_sha256: str,
    ) -> int:
        try:
            fd = self._open_target(parent_fd, name)
        except AppError as exc:
            raise _write_failed() from exc
        try:
            try:
                info = os.fstat(fd)
            except OSError as exc:
                raise _write_failed() from exc
            if info.st_nlink != 1:
                raise _write_failed()
            if (
                not stat.S_ISREG(info.st_mode)
                or _identity(info) != temp_identity
                or info.st_size != expected_size
            ):
                raise _write_failed()
            self._reject_extended_attributes(fd)
            data = _read_bounded(fd, expected_size)
            if len(data) != expected_size or hashlib.sha256(data).hexdigest() != expected_sha256:
                raise _write_failed()
            return info.st_mtime_ns
        except AppError as exc:
            if exc.code == "file_write_failed":
                raise
            raise _write_failed() from exc
        finally:
            _close_quietly(fd)

    def save_text_file(
        self,
        relative_path: str,
        content: str,
        base_sha256: str,
        resolution: str | None = None,
    ) -> dict[str, object]:
        """Save an existing text file with a bounded final revalidation.

        The root and traversed directory identities are revalidated immediately
        before os.replace, and replacement and verification use the revalidated
        parent descriptor. This is not an atomic ancestry or content
        compare-and-swap: a hostile same-user writer can still relocate a
        validated directory after revalidation, or modify the target between
        replacement and verification. Failures before os.replace leave the
        target unreplaced. Failures after os.replace report file_write_failed
        or preserve verified success; no rollback is attempted.
        """
        parts = relative_parts(relative_path, self.max_path_length)
        if not parts:
            raise AppError(400, "file_path_required", "A file path is required.")
        if not isinstance(content, str):
            raise AppError(400, "invalid_content", "The file content must be a string.")
        if (
            not isinstance(base_sha256, str)
            or len(base_sha256) != 64
            or any(char not in "0123456789abcdef" for char in base_sha256)
        ):
            raise AppError(400, "invalid_base_sha256", "The base SHA-256 is invalid.")
        if resolution not in (None, "overwrite"):
            raise AppError(400, "invalid_content", "The conflict resolution is invalid.")
        if "\x00" in content:
            raise AppError(400, "invalid_content", "The file content contains a NUL byte.")
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise AppError(400, "invalid_content", "The file content is not valid UTF-8.") from exc
        if len(encoded) > self.max_file_bytes:
            raise AppError(413, "file_too_large", "The file content is too large to save.")
        encoded_sha256 = hashlib.sha256(encoded).hexdigest()

        parent_fd, ancestry = self._open_dir_tracked(parts[:-1])
        revalidated_parent_fd: int | None = None
        target_fd: int | None = None
        temp_fd: int | None = None
        temp_name: str | None = None
        error: BaseException | None = None
        try:
            target_fd = self._open_target(parent_fd, parts[-1])
            initial = self._inspect_save_target(target_fd)
            if initial.sha256 != base_sha256 and resolution != "overwrite":
                raise self._conflict(initial)

            temp_fd, temp_name = self._create_temp(parent_fd)
            _write_all(temp_fd, encoded)
            self._apply_temp_metadata(temp_fd, initial)
            try:
                os.fsync(temp_fd)
            except OSError as exc:
                raise _write_failed() from exc
            try:
                temp_identity = _identity(os.fstat(temp_fd))
            except OSError as exc:
                raise _write_failed() from exc
            closing_fd = temp_fd
            temp_fd = None
            try:
                os.close(closing_fd)
            except OSError as exc:
                raise _write_failed() from exc

            current = self._recheck_target(parent_fd, parts[-1], initial)
            if current.sha256 != initial.sha256:
                raise self._conflict(current)

            revalidated_parent_fd, _ = self._open_dir_tracked(
                parts[:-1],
                expected=ancestry,
            )
            try:
                os.replace(
                    temp_name,
                    parts[-1],
                    src_dir_fd=revalidated_parent_fd,
                    dst_dir_fd=revalidated_parent_fd,
                )
            except OSError as exc:
                raise _write_failed() from exc
            temp_name = None

            self._fsync_directory(revalidated_parent_fd)
            mtime_ns = self._verify_replacement(
                revalidated_parent_fd,
                parts[-1],
                temp_identity,
                len(encoded),
                encoded_sha256,
            )
            return {
                "path": "/".join(parts),
                "size": len(encoded),
                "sha256": encoded_sha256,
                "mtime_ns": mtime_ns,
            }
        except BaseException as exc:
            error = exc
            raise
        finally:
            if temp_fd is not None:
                _close_quietly(temp_fd)
            if target_fd is not None:
                _close_quietly(target_fd)
            if revalidated_parent_fd is not None:
                _close_quietly(revalidated_parent_fd)
            try:
                if temp_name is not None:
                    try:
                        os.unlink(temp_name, dir_fd=parent_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        if error is None:
                            raise _write_failed() from exc
            finally:
                _close_quietly(parent_fd)
