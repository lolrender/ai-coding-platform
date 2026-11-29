from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from ai_platform import files as files_module
from ai_platform.files import (
    _TEMP_PREFIX,
    _identity,
    ProjectFiles,
)
from ai_platform.security import AppError


class EditorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "project"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_bytes(b"outside\n")
        (self.root / "text.txt").write_bytes(b"alpha\nbeta\n")
        (self.root / "hard.txt").write_bytes(b"hard\n")
        (self.root / "binary.bin").write_bytes(b"bin\x00ary")
        (self.root / "invalid.txt").write_bytes(b"\xff\xfe")
        (self.root / "large.txt").write_bytes(b"x" * 1025)
        (self.root / "subdir").mkdir()
        (self.root / "subdir" / "inner.txt").write_bytes(b"inner\n")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_bytes(b"[core]\n")
        (self.root / "link.txt").symlink_to(self.outside / "secret.txt")
        (self.root / "linkdir").symlink_to(self.outside)
        self.browser = ProjectFiles(self.root, 1024, 100, 1024)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _sha256(self, data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _base(self, name: str = "text.txt") -> str:
        info = self.browser.stat_text_file(name)
        sha = info["sha256"]
        self.assertIsInstance(sha, str)
        return str(sha)

    def _assert_app_error(self, status: int, code: str, func, *args, **kwargs) -> AppError:
        with self.assertRaises(AppError) as caught:
            func(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def _assert_no_temp(self, root: Path | None = None) -> None:
        directory = root or self.root
        leftovers = [path for path in directory.rglob("*") if path.name.startswith(_TEMP_PREFIX)]
        self.assertEqual(leftovers, [])

    @contextlib.contextmanager
    def _fail_fstat(self, predicate):
        real_fstat = os.fstat
        calls: dict[int, int] = {}

        def failing(fd: int):
            calls[fd] = calls.get(fd, 0) + 1
            if predicate(fd, calls[fd]):
                raise OSError(errno.EIO, "fstat failed")
            return real_fstat(fd)

        with mock.patch("ai_platform.files.os.fstat", new=failing):
            yield calls

    @contextlib.contextmanager
    def _fail_close(self, predicate):
        real_close = os.close
        attempts: dict[int, int] = {}

        def failing(fd: int):
            attempts[fd] = attempts.get(fd, 0) + 1
            if predicate(fd):
                raise OSError(errno.EIO, "close failed")
            return real_close(fd)

        with mock.patch("ai_platform.files.os.close", new=failing):
            yield attempts

    @contextlib.contextmanager
    def _fail_unlink(self, predicate):
        real_unlink = os.unlink
        attempts: list[tuple[str | bytes, int | None]] = []

        def failing(path, *, dir_fd=None):
            attempts.append((path, dir_fd))
            if predicate(path, dir_fd):
                raise OSError(errno.EIO, "unlink failed")
            return real_unlink(path, dir_fd=dir_fd)

        with mock.patch("ai_platform.files.os.unlink", new=failing):
            yield attempts

    @contextlib.contextmanager
    def _record_open_target(self):
        original = ProjectFiles._open_target
        fds: list[int] = []

        def tracking(browser: ProjectFiles, parent_fd: int, name: str) -> int:
            fd = original(browser, parent_fd, name)
            fds.append(fd)
            return fd

        with mock.patch.object(ProjectFiles, "_open_target", new=tracking):
            yield fds

    @contextlib.contextmanager
    def _record_create_temp(self):
        original = ProjectFiles._create_temp
        records: list[tuple[int, str]] = []

        def tracking(browser: ProjectFiles, parent_fd: int) -> tuple[int, str]:
            fd, name = original(browser, parent_fd)
            records.append((fd, name))
            return fd, name

        with mock.patch.object(ProjectFiles, "_create_temp", new=tracking):
            yield records

    @contextlib.contextmanager
    def _record_dir_open(self):
        real_open = os.open
        directory_flag = getattr(os, "O_DIRECTORY", 0)
        fds: list[int] = []

        def tracking(path, flags, mode=0o777, *, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if directory_flag and flags & directory_flag:
                fds.append(fd)
            return fd

        with mock.patch("ai_platform.files.os.open", new=tracking):
            yield fds

    @contextlib.contextmanager
    def _record_temp_open(self):
        real_open = os.open
        records: list[tuple[int, str]] = []

        def tracking(path, flags, mode=0o777, *, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if isinstance(path, str) and path.startswith(_TEMP_PREFIX):
                records.append((fd, path))
            return fd

        with mock.patch("ai_platform.files.os.open", new=tracking):
            yield records

    @contextlib.contextmanager
    def _record_open_dir_tracked(self):
        original = ProjectFiles._open_dir_tracked
        fds: list[int] = []

        def tracking(browser: ProjectFiles, parts, *, expected=None):
            fd, snapshots = original(browser, parts, expected=expected)
            fds.append(fd)
            return fd, snapshots

        with mock.patch.object(ProjectFiles, "_open_dir_tracked", new=tracking):
            yield fds

    @contextlib.contextmanager
    def _record_open_dir(self):
        original = ProjectFiles._open_dir
        fds: list[int] = []

        def tracking(browser: ProjectFiles, parts) -> int:
            fd = original(browser, parts)
            fds.append(fd)
            return fd

        with mock.patch.object(ProjectFiles, "_open_dir", new=tracking):
            yield fds

    @contextlib.contextmanager
    def _track_recheck(self):
        original = ProjectFiles._recheck_target
        active = [False]

        def tracking(browser: ProjectFiles, *args, **kwargs):
            active[0] = True
            try:
                return original(browser, *args, **kwargs)
            finally:
                active[0] = False

        with mock.patch.object(ProjectFiles, "_recheck_target", new=tracking):
            yield active

    def _dir_snapshots(self, parts: tuple[str, ...]):
        fd, snapshots = self.browser._open_dir_tracked(parts)
        os.close(fd)
        return snapshots

    def test_stat_text_metadata_and_hash_stability(self) -> None:
        data = (self.root / "text.txt").read_bytes()
        info = self.browser.stat_text_file("text.txt")
        expected_mtime = os.stat(self.root / "text.txt").st_mtime_ns

        self.assertEqual(info["path"], "text.txt")
        self.assertEqual(info["size"], len(data))
        self.assertEqual(info["mtime_ns"], expected_mtime)
        self.assertEqual(info["sha256"], self._sha256(data))
        self.assertEqual(info["kind"], "text")
        self.assertIs(info["editable"], True)
        self.assertEqual(self.browser.stat_text_file("text.txt"), info)

        (self.root / "text.txt").write_bytes(b"changed\n")
        changed = self.browser.stat_text_file("text.txt")
        self.assertNotEqual(changed["sha256"], info["sha256"])
        self.assertEqual(changed["size"], len(b"changed\n"))
        self.assertEqual(changed["mtime_ns"], os.stat(self.root / "text.txt").st_mtime_ns)

    def test_stat_binary_invalid_and_oversized(self) -> None:
        binary = self.browser.stat_text_file("binary.bin")
        self.assertEqual(binary["kind"], "binary")
        self.assertIsNone(binary["sha256"])
        self.assertIs(binary["editable"], False)
        self.assertEqual(binary["size"], len(b"bin\x00ary"))

        invalid = self.browser.stat_text_file("invalid.txt")
        self.assertEqual(invalid["kind"], "binary")
        self.assertIsNone(invalid["sha256"])
        self.assertIs(invalid["editable"], False)

        with mock.patch(
            "ai_platform.files._read_bounded",
            side_effect=AssertionError("oversized files must not be read"),
        ):
            oversized = self.browser.stat_text_file("large.txt")
        self.assertEqual(oversized["kind"], "oversized")
        self.assertIsNone(oversized["sha256"])
        self.assertIs(oversized["editable"], False)
        self.assertEqual(oversized["size"], 1025)

    def test_stat_rejects_unsafe_paths(self) -> None:
        cases = [
            ("", 400, "file_path_required"),
            ("missing.txt", 404, "not_found"),
            ("link.txt", 403, "symlink_rejected"),
            ("linkdir", 403, "symlink_rejected"),
            (".git/config", 403, "git_internals_blocked"),
            ("../outside/secret.txt", 400, "invalid_path"),
            ("/etc/passwd", 400, "invalid_path"),
            ("subdir", 400, "not_a_file"),
        ]
        for path, status, code in cases:
            with self.subTest(path=path):
                self._assert_app_error(status, code, self.browser.stat_text_file, path)

    def test_stat_changed_root_is_rejected(self) -> None:
        root = self.base / "other"
        root.mkdir()
        (root / "a.txt").write_bytes(b"a\n")
        browser = ProjectFiles(root, 1024, 100, 1024)
        moved = self.base / "moved"
        root.rename(moved)
        root.symlink_to(self.outside)

        self._assert_app_error(403, "project_root_changed", browser.stat_text_file, "a.txt")
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"outside\n")

    def test_stat_opens_stable_target_once(self) -> None:
        original = ProjectFiles._open_target
        calls: list[str] = []

        def counting_open(browser: ProjectFiles, parent_fd: int, name: str) -> int:
            calls.append(name)
            return original(browser, parent_fd, name)

        with mock.patch.object(ProjectFiles, "_open_target", new=counting_open):
            self.browser.stat_text_file("text.txt")
        self.assertEqual(calls, ["text.txt"])

    def test_save_updates_content_and_preserves_metadata(self) -> None:
        target = self.root / "text.txt"
        target.chmod(0o640)
        before = os.stat(target)
        base = self._base()
        content = "new\ncontent\n"
        result = self.browser.save_text_file("text.txt", content, base)
        after = os.stat(target)

        self.assertEqual(target.read_bytes(), content.encode("utf-8"))
        self.assertEqual(set(result), {"path", "size", "sha256", "mtime_ns"})
        self.assertEqual(result["path"], "text.txt")
        self.assertEqual(result["size"], len(content.encode("utf-8")))
        self.assertEqual(result["sha256"], self._sha256(content.encode("utf-8")))
        self.assertEqual(result["mtime_ns"], after.st_mtime_ns)
        self.assertEqual(stat.S_IMODE(after.st_mode), stat.S_IMODE(before.st_mode))
        self.assertEqual(after.st_uid, before.st_uid)
        self.assertEqual(after.st_gid, before.st_gid)
        self._assert_no_temp()

        read_result = self.browser.read_text_file("text.txt")
        self.assertEqual(set(read_result), {"path", "content", "size"})
        self.assertEqual(read_result["content"], content)

    def test_save_preserves_read_only_mode(self) -> None:
        target = self.root / "text.txt"
        target.chmod(0o444)
        result = self.browser.save_text_file("text.txt", "read-only\n", self._base())
        self.assertEqual(target.read_bytes(), b"read-only\n")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o444)
        self.assertEqual(result["sha256"], self._sha256(b"read-only\n"))
        self._assert_no_temp()

    def test_save_preserves_exact_utf8_and_allows_empty_content(self) -> None:
        content = "héllo\nλ\n"
        result = self.browser.save_text_file("text.txt", content, self._base())
        self.assertEqual((self.root / "text.txt").read_bytes(), content.encode("utf-8"))
        self.assertEqual(result["sha256"], self._sha256(content.encode("utf-8")))

        empty = self.browser.save_text_file("text.txt", "", result["sha256"])
        self.assertEqual((self.root / "text.txt").read_bytes(), b"")
        self.assertEqual(empty["size"], 0)
        self.assertEqual(empty["sha256"], self._sha256(b""))
        self._assert_no_temp()

    def test_stale_base_conflict_does_not_write(self) -> None:
        target = self.root / "text.txt"
        before = os.stat(target)
        original = target.read_bytes()
        current = self.browser.stat_text_file("text.txt")

        error = self._assert_app_error(
            409,
            "file_conflict",
            self.browser.save_text_file,
            "text.txt",
            "replacement\n",
            "0" * 64,
        )
        self.assertEqual(
            error.details,
            {
                "current_sha256": current["sha256"],
                "current_mtime_ns": current["mtime_ns"],
                "current_size": current["size"],
            },
        )
        after = os.stat(target)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(after.st_size, before.st_size)
        self._assert_no_temp()

    def test_overwrite_resolves_stale_base(self) -> None:
        result = self.browser.save_text_file(
            "text.txt",
            "overwritten\n",
            "0" * 64,
            resolution="overwrite",
        )
        self.assertEqual((self.root / "text.txt").read_bytes(), b"overwritten\n")
        self.assertEqual(result["sha256"], self._sha256(b"overwritten\n"))
        self._assert_no_temp()

    def test_invalid_inputs_do_not_write(self) -> None:
        target = self.root / "text.txt"
        before = os.stat(target)
        original = target.read_bytes()
        base = self._base()

        cases = [
            ({"content": b"bytes"}, 400, "invalid_content"),
            ({"content": "nul\x00byte"}, 400, "invalid_content"),
            ({"content": "\ud800"}, 400, "invalid_content"),
            ({"content": "x" * 1025}, 413, "file_too_large"),
            ({"content": "ok", "base_sha256": "0" * 63}, 400, "invalid_base_sha256"),
            ({"content": "ok", "base_sha256": "A" * 64}, 400, "invalid_base_sha256"),
            ({"content": "ok", "base_sha256": None}, 400, "invalid_base_sha256"),
            ({"content": "ok", "resolution": "merge"}, 400, "invalid_content"),
        ]
        for overrides, status, code in cases:
            payload = {"content": "valid\n", "base_sha256": base, **overrides}
            with self.subTest(overrides=overrides):
                self._assert_app_error(
                    status,
                    code,
                    self.browser.save_text_file,
                    "text.txt",
                    **payload,
                )

        after = os.stat(target)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self._assert_no_temp()

    def test_save_rejects_non_editable_targets(self) -> None:
        cases = [
            ("binary.bin", 415, "binary_file"),
            ("invalid.txt", 415, "unsupported_encoding"),
            ("large.txt", 413, "file_too_large"),
            ("missing.txt", 404, "not_found"),
            ("link.txt", 403, "symlink_rejected"),
            (".git/config", 403, "git_internals_blocked"),
            ("subdir", 400, "not_a_file"),
            ("../outside/secret.txt", 400, "invalid_path"),
        ]
        for path, status, code in cases:
            with self.subTest(path=path):
                self._assert_app_error(
                    status,
                    code,
                    self.browser.save_text_file,
                    path,
                    "replacement\n",
                    "0" * 64,
                )
        self._assert_no_temp()

    def test_save_rejects_fifo_target(self) -> None:
        fifo = self.root / "pipe"
        try:
            os.mkfifo(fifo)
        except (AttributeError, OSError) as exc:
            self.skipTest(f"FIFOs are unavailable: {exc}")
        self._assert_app_error(
            400,
            "not_a_file",
            self.browser.save_text_file,
            "pipe",
            "replacement\n",
            "0" * 64,
        )
        self._assert_no_temp()

    def test_save_rejects_hardlinks(self) -> None:
        target = self.root / "hard.txt"
        os.link(target, self.root / "hard-link.txt")
        base = self._base("hard.txt")
        original = target.read_bytes()

        self._assert_app_error(
            409,
            "file_identity_changed",
            self.browser.save_text_file,
            "hard.txt",
            "replacement\n",
            base,
        )
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual((self.root / "hard-link.txt").read_bytes(), original)
        self._assert_no_temp()

    def test_save_rejects_hardlink_added_to_temp_before_verification(self) -> None:
        target = self.root / "text.txt"
        attacker = self.root / "attacker-link.txt"
        base = self._base()
        real_create_temp = ProjectFiles._create_temp
        real_apply_metadata = ProjectFiles._apply_temp_metadata
        temp_names: list[str] = []

        def tracking_create_temp(browser, parent_fd):
            fd, name = real_create_temp(browser, parent_fd)
            temp_names.append(name)
            return fd, name

        def apply_then_link(browser, fd, snapshot):
            real_apply_metadata(browser, fd, snapshot)
            os.link(self.root / temp_names[0], attacker)

        with (
            mock.patch.object(ProjectFiles, "_create_temp", new=tracking_create_temp),
            mock.patch.object(ProjectFiles, "_apply_temp_metadata", new=apply_then_link),
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )

        target_info = os.stat(target)
        attacker_info = os.stat(attacker)
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self.assertEqual(attacker.read_bytes(), b"replacement\n")
        self.assertEqual(target_info.st_ino, attacker_info.st_ino)
        self.assertEqual(target_info.st_nlink, 2)
        self.assertEqual(attacker_info.st_nlink, 2)
        self._assert_no_temp()

    def test_save_rejects_special_mode_bits(self) -> None:
        target = self.root / "text.txt"
        os.chmod(target, 0o4755)
        try:
            if not os.stat(target).st_mode & stat.S_ISUID:
                self.skipTest("The filesystem did not preserve the setuid bit")
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        finally:
            os.chmod(target, 0o644)
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_save_rejects_extended_attributes(self) -> None:
        target = self.root / "text.txt"
        try:
            os.setxattr(target, b"user.ai_test", b"1")
        except (AttributeError, OSError) as exc:
            self.skipTest(f"Extended attributes are unavailable: {exc}")
        try:
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        finally:
            try:
                os.removexattr(target, b"user.ai_test")
            except OSError:
                pass
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_save_rejects_foreign_ownership(self) -> None:
        base = self._base()
        with mock.patch("ai_platform.files.os.geteuid", return_value=os.geteuid() + 1):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )
        self.assertEqual((self.root / "text.txt").read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_save_uses_secure_unique_temp_and_dir_fds(self) -> None:
        real_open = os.open
        real_fsync = os.fsync
        real_replace = os.replace
        temp_calls: list[dict[str, object]] = []
        fsync_calls: list[bool] = []
        replace_calls: list[
            tuple[object, object, int | None, int | None, tuple[int, int], tuple[int, int]]
        ] = []

        def dir_identity(fd: int) -> tuple[int, int]:
            info = os.fstat(fd)
            return info.st_dev, info.st_ino

        def tracking_open(path, flags, mode=0o777, *, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if isinstance(path, str) and path.startswith(_TEMP_PREFIX):
                temp_calls.append(
                    {
                        "name": path,
                        "flags": flags,
                        "mode": mode,
                        "dir_fd": dir_fd,
                        "dir_identity": dir_identity(dir_fd),
                    }
                )
            return fd

        def tracking_fsync(fd: int) -> None:
            fsync_calls.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            return real_fsync(fd)

        def tracking_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None) -> None:
            replace_calls.append(
                (
                    src,
                    dst,
                    src_dir_fd,
                    dst_dir_fd,
                    dir_identity(src_dir_fd),
                    dir_identity(dst_dir_fd),
                )
            )
            return real_replace(
                src,
                dst,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
            )

        with (
            mock.patch("ai_platform.files.os.open", new=tracking_open),
            mock.patch("ai_platform.files.os.fsync", new=tracking_fsync),
            mock.patch("ai_platform.files.os.replace", new=tracking_replace),
        ):
            first = self.browser.save_text_file("text.txt", "one\n", self._base())
            second = self.browser.save_text_file(
                "text.txt",
                "two\n",
                str(first["sha256"]),
            )

        self.assertEqual(len(temp_calls), 2)
        names: list[str] = []
        for call in temp_calls:
            name = str(call["name"])
            names.append(name)
            self.assertRegex(name, rf"^{re.escape(_TEMP_PREFIX)}[0-9a-f]{{32}}\.tmp$")
            flags = int(call["flags"])
            self.assertTrue(flags & os.O_CREAT)
            self.assertTrue(flags & os.O_EXCL)
            if hasattr(os, "O_NOFOLLOW"):
                self.assertTrue(flags & os.O_NOFOLLOW)
            self.assertEqual(call["mode"], 0o600)
            self.assertIsInstance(call["dir_fd"], int)
        self.assertEqual(len(set(names)), 2)
        self.assertIn(True, fsync_calls)
        self.assertIn(False, fsync_calls)
        self.assertEqual(len(replace_calls), 2)
        for call, temp_call in zip(replace_calls, temp_calls, strict=True):
            src, dst, src_dir_fd, dst_dir_fd, src_identity, dst_identity = call
            self.assertEqual(src, temp_call["name"])
            self.assertEqual(dst, "text.txt")
            self.assertEqual(src_dir_fd, dst_dir_fd)
            self.assertEqual(src_identity, temp_call["dir_identity"])
            self.assertEqual(dst_identity, temp_call["dir_identity"])
        self.assertEqual((self.root / "text.txt").read_bytes(), b"two\n")
        self.assertEqual(second["sha256"], self._sha256(b"two\n"))
        self._assert_no_temp()

    def test_content_change_before_final_check_is_a_conflict(self) -> None:
        target = self.root / "text.txt"
        real_write_all = files_module._write_all

        def write_then_change(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            target.write_bytes(b"changed-by-other\n")

        with mock.patch("ai_platform.files._write_all", new=write_then_change):
            error = self._assert_app_error(
                409,
                "file_conflict",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(error.details["current_sha256"], self._sha256(b"changed-by-other\n"))
        self.assertEqual(target.read_bytes(), b"changed-by-other\n")
        self._assert_no_temp()

    def test_overwrite_still_rechecks_content(self) -> None:
        target = self.root / "text.txt"
        real_write_all = files_module._write_all

        def write_then_change(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            target.write_bytes(b"changed-by-other\n")

        with mock.patch("ai_platform.files._write_all", new=write_then_change):
            self._assert_app_error(
                409,
                "file_conflict",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                "0" * 64,
                "overwrite",
            )
        self.assertEqual(target.read_bytes(), b"changed-by-other\n")
        self._assert_no_temp()

    def test_symlink_substitution_before_final_check_is_identity_change(self) -> None:
        target = self.root / "text.txt"
        old = self.root / "old.txt"
        real_write_all = files_module._write_all

        def write_then_symlink(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            target.rename(old)
            target.symlink_to(self.outside / "secret.txt")

        with mock.patch("ai_platform.files._write_all", new=write_then_symlink):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertTrue(target.is_symlink())
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"outside\n")
        self.assertEqual(old.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_inode_substitution_before_final_check_is_identity_change(self) -> None:
        target = self.root / "text.txt"
        old = self.root / "old.txt"
        real_write_all = files_module._write_all

        def write_then_replace(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            target.rename(old)
            target.write_bytes(b"alpha\nbeta\n")

        with mock.patch("ai_platform.files._write_all", new=write_then_replace):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self.assertEqual(old.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_mode_change_before_final_check_is_identity_change(self) -> None:
        target = self.root / "text.txt"
        real_write_all = files_module._write_all

        def write_then_chmod(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            target.chmod(0o600)

        with mock.patch("ai_platform.files._write_all", new=write_then_chmod):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_changed_root_is_rejected_before_save(self) -> None:
        root = self.base / "other"
        root.mkdir()
        (root / "a.txt").write_bytes(b"a\n")
        browser = ProjectFiles(root, 1024, 100, 1024)
        base = browser.stat_text_file("a.txt")["sha256"]
        moved = self.base / "moved"
        root.rename(moved)
        root.symlink_to(self.outside)

        self._assert_app_error(
            403,
            "project_root_changed",
            browser.save_text_file,
            "a.txt",
            "replacement\n",
            base,
        )
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"outside\n")
        self._assert_no_temp(moved)

    def test_changed_root_during_save_aborts_before_replacement(self) -> None:
        target = self.root / "text.txt"
        moved = self.base / "moved"
        real_write_all = files_module._write_all

        def write_then_move_root(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            self.root.rename(moved)
            self.root.symlink_to(self.outside)

        with mock.patch("ai_platform.files._write_all", new=write_then_move_root):
            self._assert_app_error(
                403,
                "project_root_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual((moved / "text.txt").read_bytes(), b"alpha\nbeta\n")
        self.assertEqual((self.outside / "secret.txt").read_bytes(), b"outside\n")
        self._assert_no_temp(moved)

    def test_root_replacement_with_real_directory_is_rejected_before_replacement(self) -> None:
        moved = self.base / "moved-root"
        base = self._base()
        real_write_all = files_module._write_all

        def write_then_replace_root(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            self.root.rename(moved)
            self.root.mkdir()
            (self.root / "text.txt").write_bytes(b"decoy\n")

        with mock.patch("ai_platform.files._write_all", new=write_then_replace_root):
            self._assert_app_error(
                403,
                "project_root_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )

        self.assertEqual((moved / "text.txt").read_bytes(), b"alpha\nbeta\n")
        self.assertEqual((self.root / "text.txt").read_bytes(), b"decoy\n")
        self._assert_no_temp(moved)
        self._assert_no_temp(self.root)

    def test_nested_parent_relocation_is_rejected_before_replacement(self) -> None:
        moved = self.base / "moved-subdir"
        base = self._base("subdir/inner.txt")
        real_write_all = files_module._write_all

        def write_then_move_parent(fd: int, data: bytes) -> None:
            real_write_all(fd, data)
            (self.root / "subdir").rename(moved)

        with mock.patch("ai_platform.files._write_all", new=write_then_move_parent):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "subdir/inner.txt",
                "replacement\n",
                base,
            )

        self.assertEqual((moved / "inner.txt").read_bytes(), b"inner\n")
        self.assertFalse((self.root / "subdir").exists())
        self._assert_no_temp(moved)
        self._assert_no_temp(self.root)

    def test_write_failure_leaves_original_and_cleans_temp(self) -> None:
        target = self.root / "text.txt"
        base = self._base()
        with mock.patch(
            "ai_platform.files.os.write",
            side_effect=OSError(errno.ENOSPC, "write failed"),
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_mode_application_failure_leaves_original_and_cleans_temp(self) -> None:
        target = self.root / "text.txt"
        target.chmod(0o640)
        base = self._base()
        real_fchmod = os.fchmod

        def fail_target_mode(fd: int, mode: int) -> None:
            if mode != 0o600:
                raise OSError(errno.EPERM, "chmod failed")
            return real_fchmod(fd, mode)

        with mock.patch("ai_platform.files.os.fchmod", new=fail_target_mode):
            self._assert_app_error(
                409,
                "file_identity_changed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o640)
        self._assert_no_temp()

    def test_replace_failure_leaves_original_and_cleans_temp(self) -> None:
        target = self.root / "text.txt"
        base = self._base()
        with mock.patch(
            "ai_platform.files.os.replace",
            side_effect=OSError(errno.EIO, "replace failed"),
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_file_fsync_failure_leaves_original_and_cleans_temp(self) -> None:
        target = self.root / "text.txt"
        base = self._base()
        with mock.patch(
            "ai_platform.files.os.fsync",
            side_effect=OSError(errno.EIO, "fsync failed"),
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                base,
            )
        self.assertEqual(target.read_bytes(), b"alpha\nbeta\n")
        self._assert_no_temp()

    def test_directory_fsync_failure_is_reported_after_replacement(self) -> None:
        target = self.root / "text.txt"
        real_fsync = os.fsync

        def fail_directory(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "directory fsync failed")
            return real_fsync(fd)

        with mock.patch("ai_platform.files.os.fsync", new=fail_directory):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self._assert_no_temp()

    def test_unsupported_directory_fsync_is_ignored(self) -> None:
        target = self.root / "text.txt"
        real_fsync = os.fsync

        def unsupported_directory(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "directory fsync unsupported")
            return real_fsync(fd)

        with mock.patch("ai_platform.files.os.fsync", new=unsupported_directory):
            result = self.browser.save_text_file(
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self.assertEqual(result["sha256"], self._sha256(b"replacement\n"))
        self._assert_no_temp()

    def test_post_replace_verification_failure_is_reported(self) -> None:
        target = self.root / "text.txt"
        original_verify = ProjectFiles._verify_replacement

        def verify_wrong_hash(
            browser: ProjectFiles,
            parent_fd: int,
            name: str,
            temp_identity,
            expected_size: int,
            expected_sha256: str,
        ) -> int:
            return original_verify(
                browser,
                parent_fd,
                name,
                temp_identity,
                expected_size,
                "0" * 64,
            )

        with mock.patch.object(
            ProjectFiles,
            "_verify_replacement",
            new=verify_wrong_hash,
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "replacement\n",
                self._base(),
            )
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self._assert_no_temp()

    def test_verification_detects_identity_mismatch(self) -> None:
        result = self.browser.save_text_file("text.txt", "replacement\n", self._base())
        target = self.root / "text.txt"
        parent_fd = self.browser._open_dir(())
        try:
            identity = _identity(os.stat(target))
            wrong = replace(identity, mode=identity.mode ^ 0o100)
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser._verify_replacement,
                parent_fd,
                "text.txt",
                wrong,
                result["size"],
                result["sha256"],
            )
        finally:
            os.close(parent_fd)

    def test_stat_metadata_fstat_failures_are_mapped(self) -> None:
        cases = [
            ("text.txt", 1),
            ("large.txt", 2),
            ("text.txt", 2),
        ]
        for name, call in cases:
            with self.subTest(name=name, call=call):
                before = (self.root / name).read_bytes()
                parent_fd = self.browser._open_dir(())
                fd = self.browser._open_target(parent_fd, name)
                try:
                    with self._fail_fstat(lambda _fd, count: count == call):
                        self._assert_app_error(
                            400,
                            "file_operation_failed",
                            self.browser._metadata_from_fd,
                            fd,
                        )
                finally:
                    os.close(fd)
                    os.close(parent_fd)
                self.assertEqual((self.root / name).read_bytes(), before)

    def test_stat_cleanup_close_failures_do_not_mask_result(self) -> None:
        expected = self.browser.stat_text_file("text.txt")

        with self._record_open_target() as targets:
            with self._fail_close(lambda fd: fd == targets[0]) as attempts:
                result = self.browser.stat_text_file("text.txt")
        self.assertEqual(result, expected)
        self.assertEqual(attempts[targets[0]], 1)

        with self._record_open_target() as targets:
            with self._fail_close(lambda fd: fd == targets[0]) as attempts:
                self._assert_app_error(
                    400,
                    "not_a_file",
                    self.browser.stat_text_file,
                    "subdir",
                )
        self.assertEqual(attempts[targets[0]], 1)

        with self._record_open_dir() as parents:
            with self._fail_close(lambda fd: fd == parents[0]) as attempts:
                result = self.browser.stat_text_file("text.txt")
        self.assertEqual(result, expected)
        self.assertEqual(attempts[parents[0]], 1)

        with self._record_open_dir() as parents:
            with self._fail_close(lambda fd: fd == parents[0]) as attempts:
                self._assert_app_error(
                    403,
                    "symlink_rejected",
                    self.browser.stat_text_file,
                    "link.txt",
                )
        self.assertEqual(attempts[parents[0]], 1)

    def test_open_dir_cleanup_preserves_error(self) -> None:
        snapshots = self._dir_snapshots(("subdir",))

        for use_expected in (False, True):
            with self.subTest(case=6, expected=use_expected):
                with self._record_dir_open() as dirs:
                    with self._fail_close(lambda fd: fd == dirs[0]) as attempts:
                        with self._fail_fstat(lambda _fd, count: count == 1):
                            self._assert_app_error(
                                403 if use_expected else 400,
                                "project_root_changed" if use_expected else "file_operation_failed",
                                self.browser._open_dir_tracked,
                                ("subdir",),
                                expected=snapshots if use_expected else None,
                            )
                self.assertEqual(attempts[dirs[0]], 1)

        wrong_root = replace(
            snapshots[0],
            identity=replace(
                snapshots[0].identity,
                inode=snapshots[0].identity.inode + 1,
            ),
        )
        with self.subTest(case=7):
            with self._record_dir_open() as dirs:
                with self._fail_close(lambda fd: fd == dirs[0]) as attempts:
                    self._assert_app_error(
                        403,
                        "project_root_changed",
                        self.browser._open_dir_tracked,
                        ("subdir",),
                        expected=(wrong_root, *snapshots[1:]),
                    )
            self.assertEqual(attempts[dirs[0]], 1)

        for use_expected in (False, True):
            with self.subTest(case=8, expected=use_expected):
                with self._record_dir_open() as dirs:
                    with self._fail_close(
                        lambda fd: len(dirs) >= 2 and fd == dirs[1]
                    ) as attempts:
                        with self._fail_fstat(
                            lambda fd, count: len(dirs) >= 2
                            and fd == dirs[1]
                            and count == 1
                        ):
                            self._assert_app_error(
                                409 if use_expected else 400,
                                "file_identity_changed"
                                if use_expected
                                else "file_operation_failed",
                                self.browser._open_dir_tracked,
                                ("subdir",),
                                expected=snapshots if use_expected else None,
                            )
                self.assertEqual(attempts[dirs[0]], 1)
                self.assertEqual(attempts[dirs[1]], 1)

        wrong_nested = replace(
            snapshots[1],
            identity=replace(
                snapshots[1].identity,
                inode=snapshots[1].identity.inode + 1,
            ),
        )
        with self.subTest(case=9):
            with self._record_dir_open() as dirs:
                with self._fail_close(
                    lambda fd: len(dirs) >= 2 and fd == dirs[1]
                ) as attempts:
                    self._assert_app_error(
                        409,
                        "file_identity_changed",
                        self.browser._open_dir_tracked,
                        ("subdir",),
                        expected=(snapshots[0], wrong_nested),
                    )
            self.assertEqual(attempts[dirs[0]], 1)
            self.assertEqual(attempts[dirs[1]], 1)

        real_stat = os.stat

        def fail_nested_stat(path, *, dir_fd=None, follow_symlinks=True):
            if dir_fd is not None:
                raise OSError(errno.EIO, "stat failed")
            return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        with self.subTest(case=11):
            with self._record_dir_open() as dirs:
                with self._fail_close(lambda fd: fd == dirs[0]) as attempts:
                    with mock.patch("ai_platform.files.os.stat", new=fail_nested_stat):
                        self._assert_app_error(
                            400,
                            "file_operation_failed",
                            self.browser._open_dir_tracked,
                            ("subdir",),
                        )
            self.assertEqual(attempts[dirs[0]], 1)

        with self.subTest(case=12):
            with self._record_dir_open() as dirs:
                with self._fail_close(lambda fd: fd == dirs[0]) as attempts:
                    self._assert_app_error(
                        403,
                        "symlink_rejected",
                        self.browser._open_dir_tracked,
                        ("linkdir",),
                    )
            self.assertEqual(attempts[dirs[0]], 1)

    def test_open_dir_previous_close_failure_is_operation_failure(self) -> None:
        with self._record_dir_open() as dirs:
            with self._fail_close(lambda fd: fd == dirs[0]) as attempts:
                self._assert_app_error(
                    400,
                    "file_operation_failed",
                    self.browser._open_dir_tracked,
                    ("subdir",),
                )
        self.assertEqual(len(dirs), 2)
        self.assertEqual(attempts[dirs[0]], 1)
        self.assertEqual(attempts[dirs[1]], 1)

    def test_save_inspect_fstat_failures_are_identity_changes(self) -> None:
        target = self.root / "text.txt"
        for call in (1, 2):
            with self.subTest(call=call):
                before = target.read_bytes()
                base = self._base()
                with self._record_open_target() as targets:
                    with self._fail_fstat(
                        lambda fd, count: bool(targets)
                        and fd == targets[0]
                        and count == call
                    ):
                        self._assert_app_error(
                            409,
                            "file_identity_changed",
                            self.browser.save_text_file,
                            "text.txt",
                            "replacement\n",
                            base,
                        )
                self.assertEqual(target.read_bytes(), before)
                self._assert_no_temp()

    def test_save_temp_fstat_failures_are_write_failed(self) -> None:
        target = self.root / "text.txt"
        for call in (1, 2, 3):
            with self.subTest(call=call):
                before = target.read_bytes()
                base = self._base()
                with self._record_create_temp() as records:
                    with self._fail_fstat(
                        lambda fd, count: bool(records)
                        and fd == records[0][0]
                        and count == call
                    ):
                        self._assert_app_error(
                            500,
                            "file_write_failed",
                            self.browser.save_text_file,
                            "text.txt",
                            "replacement\n",
                            base,
                        )
                self.assertEqual(target.read_bytes(), before)
                self._assert_no_temp()

    def test_create_temp_cleanup_close_failure_still_unlinks(self) -> None:
        target = self.root / "text.txt"
        before = target.read_bytes()
        base = self._base()
        real_fchmod = os.fchmod
        chmod_attempts: list[tuple[int, int]] = []

        def fail_temp_mode(fd: int, mode: int) -> None:
            if mode == 0o600:
                chmod_attempts.append((fd, mode))
                raise OSError(errno.EPERM, "chmod failed")
            return real_fchmod(fd, mode)

        with self._record_temp_open() as records:
            with self._fail_close(
                lambda fd: bool(records) and fd == records[0][0]
            ) as attempts:
                with self._fail_unlink(
                    lambda _path, _dir_fd: False
                ) as unlinks:
                    with mock.patch("ai_platform.files.os.fchmod", new=fail_temp_mode):
                        self._assert_app_error(
                            500,
                            "file_write_failed",
                            self.browser.save_text_file,
                            "text.txt",
                            "replacement\n",
                            base,
                        )
        self.assertEqual(chmod_attempts, [(records[0][0], 0o600)])
        self.assertEqual(attempts[records[0][0]], 1)
        self.assertEqual(len(unlinks), 1)
        self.assertEqual(unlinks[0][0], records[0][1])
        self.assertEqual(target.read_bytes(), before)
        self._assert_no_temp()

    def test_create_temp_cleanup_close_and_unlink_failure(self) -> None:
        target = self.root / "text.txt"
        before = target.read_bytes()
        base = self._base()
        real_fchmod = os.fchmod
        temp_path: Path | None = None
        chmod_attempts: list[tuple[int, int]] = []

        def fail_temp_mode(fd: int, mode: int) -> None:
            if mode == 0o600:
                chmod_attempts.append((fd, mode))
                raise OSError(errno.EPERM, "chmod failed")
            return real_fchmod(fd, mode)

        try:
            with self._record_temp_open() as records:
                with self._fail_close(
                    lambda fd: bool(records) and fd == records[0][0]
                ) as attempts:
                    with self._fail_unlink(
                        lambda path, _dir_fd: bool(records) and path == records[0][1]
                    ) as unlinks:
                        with mock.patch("ai_platform.files.os.fchmod", new=fail_temp_mode):
                            self._assert_app_error(
                                500,
                                "file_write_failed",
                                self.browser.save_text_file,
                                "text.txt",
                                "replacement\n",
                                base,
                            )
            self.assertEqual(chmod_attempts, [(records[0][0], 0o600)])
            self.assertEqual(attempts[records[0][0]], 1)
            self.assertEqual(len(unlinks), 1)
            self.assertEqual(unlinks[0][0], records[0][1])
            self.assertEqual(target.read_bytes(), before)
            temp_path = self.root / records[0][1]
            self.assertTrue(temp_path.exists())
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    def test_temp_close_failure_is_write_failed_without_retry(self) -> None:
        target = self.root / "text.txt"
        before = target.read_bytes()
        base = self._base()
        replace_calls: list[object] = []
        real_replace = os.replace

        def tracking_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None) -> None:
            replace_calls.append((src, dst, src_dir_fd, dst_dir_fd))
            return real_replace(
                src,
                dst,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
            )

        with self._record_create_temp() as records:
            with self._fail_close(
                lambda fd: bool(records) and fd == records[0][0]
            ) as attempts:
                with mock.patch("ai_platform.files.os.replace", new=tracking_replace):
                    self._assert_app_error(
                        500,
                        "file_write_failed",
                        self.browser.save_text_file,
                        "text.txt",
                        "replacement\n",
                        base,
                    )
        self.assertEqual(attempts[records[0][0]], 1)
        self.assertEqual(replace_calls, [])
        self.assertEqual(target.read_bytes(), before)
        self._assert_no_temp()

    def test_save_recheck_fstat_failures_are_identity_changes(self) -> None:
        target = self.root / "text.txt"
        for call in (1, 2):
            with self.subTest(call=call):
                before = target.read_bytes()
                base = self._base()
                recheck_calls = [0]

                def fail_recheck(fd, _count):
                    if len(targets) == 2 and fd == targets[1]:
                        recheck_calls[0] += 1
                        return recheck_calls[0] == call
                    return False

                with self._record_open_target() as targets:
                    with self._fail_fstat(fail_recheck):
                        self._assert_app_error(
                            409,
                            "file_identity_changed",
                            self.browser.save_text_file,
                            "text.txt",
                            "replacement\n",
                            base,
                        )
                self.assertEqual(target.read_bytes(), before)
                self._assert_no_temp()

    def test_save_recheck_close_failure_preserves_outcome(self) -> None:
        target = self.root / "text.txt"
        before = target.read_bytes()
        base = self._base()

        with self._track_recheck() as active:
            with self._record_open_target() as targets:
                recheck_closes = [0]

                def fail_recheck_close(fd):
                    if active[0] and len(targets) == 2 and fd == targets[1]:
                        recheck_closes[0] += 1
                        return True
                    return False

                with self._fail_close(fail_recheck_close):
                    result = self.browser.save_text_file(
                        "text.txt",
                        "replacement\n",
                        base,
                    )
        self.assertEqual(recheck_closes[0], 1)
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self.assertEqual(result["sha256"], self._sha256(b"replacement\n"))
        self._assert_no_temp()

        parent_fd = self.browser._open_dir(())
        target_fd = self.browser._open_target(parent_fd, "text.txt")
        try:
            initial = self.browser._inspect_save_target(target_fd)
        finally:
            os.close(target_fd)
        wrong = replace(
            initial,
            identity=replace(
                initial.identity,
                inode=initial.identity.inode + 1,
            ),
        )
        try:
            with self._track_recheck() as active:
                with self._record_open_target() as targets:
                    recheck_closes = [0]

                    def fail_recheck_close(fd):
                        if active[0] and bool(targets) and fd == targets[0]:
                            recheck_closes[0] += 1
                            return True
                        return False

                    with self._fail_close(fail_recheck_close):
                        self._assert_app_error(
                            409,
                            "file_identity_changed",
                            self.browser._recheck_target,
                            parent_fd,
                            "text.txt",
                            wrong,
                        )
            self.assertEqual(recheck_closes[0], 1)
            self.assertEqual(target.read_bytes(), b"replacement\n")
        finally:
            os.close(parent_fd)

    def test_save_verification_fstat_failure_reports_after_replacement(self) -> None:
        target = self.root / "text.txt"
        base = self._base()

        with self._record_open_target() as targets:
            with self._fail_fstat(
                lambda fd, count: len(targets) >= 3
                and fd == targets[2]
                and count == 1
            ):
                self._assert_app_error(
                    500,
                    "file_write_failed",
                    self.browser.save_text_file,
                    "text.txt",
                    "replacement\n",
                    base,
                )
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self._assert_no_temp()

    def test_save_verification_close_failure_preserves_outcome(self) -> None:
        target = self.root / "text.txt"
        base = self._base()

        with self._record_open_target() as targets:
            with self._fail_close(
                lambda fd: len(targets) >= 3 and fd == targets[2]
            ) as attempts:
                result = self.browser.save_text_file(
                    "text.txt",
                    "replacement\n",
                    base,
                )
        self.assertEqual(attempts[targets[2]], 1)
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self.assertEqual(result["sha256"], self._sha256(b"replacement\n"))
        self._assert_no_temp()

        parent_fd = self.browser._open_dir(())
        try:
            identity = _identity(os.stat(target))
            with self._record_open_target() as targets:
                with self._fail_close(
                    lambda fd: bool(targets) and fd == targets[0]
                ) as attempts:
                    self._assert_app_error(
                        500,
                        "file_write_failed",
                        self.browser._verify_replacement,
                        parent_fd,
                        "text.txt",
                        identity,
                        len(b"replacement\n"),
                        "0" * 64,
                    )
            self.assertEqual(attempts[targets[0]], 1)
            self.assertEqual(target.read_bytes(), b"replacement\n")
        finally:
            os.close(parent_fd)

    def test_save_final_parent_close_failure_preserves_result(self) -> None:
        target = self.root / "text.txt"
        base = self._base()

        with self._record_open_dir_tracked() as dirs:
            with self._fail_close(
                lambda fd: bool(dirs) and fd == dirs[0]
            ) as attempts:
                result = self.browser.save_text_file(
                    "text.txt",
                    "replacement\n",
                    base,
                )
        self.assertEqual(attempts[dirs[0]], 1)
        self.assertEqual(target.read_bytes(), b"replacement\n")
        self.assertEqual(result["sha256"], self._sha256(b"replacement\n"))
        self._assert_no_temp()

        before = target.read_bytes()
        with self._record_open_dir_tracked() as dirs:
            with self._fail_close(
                lambda fd: bool(dirs) and fd == dirs[0]
            ) as attempts:
                self._assert_app_error(
                    409,
                    "file_conflict",
                    self.browser.save_text_file,
                    "text.txt",
                    "replacement\n",
                    "0" * 64,
                )
        self.assertEqual(attempts[dirs[0]], 1)
        self.assertEqual(target.read_bytes(), before)
        self._assert_no_temp()

    def test_git_metadata_is_not_modified(self) -> None:
        git_dir = self.root / ".git"
        (git_dir / "index").write_bytes(b"index-data")
        (git_dir / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        before = {
            path.relative_to(git_dir): path.read_bytes()
            for path in git_dir.rglob("*")
            if path.is_file()
        }
        self.browser.save_text_file("text.txt", "replacement\n", self._base())
        after = {
            path.relative_to(git_dir): path.read_bytes()
            for path in git_dir.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "Requires /proc/self/fd")
    def test_descriptors_are_cleaned_up(self) -> None:
        before = len(os.listdir("/proc/self/fd"))
        base = self._base()
        self.browser.stat_text_file("text.txt")
        result = self.browser.save_text_file("text.txt", "saved\n", base)
        self._assert_app_error(
            409,
            "file_conflict",
            self.browser.save_text_file,
            "text.txt",
            "stale\n",
            "0" * 64,
        )
        with mock.patch(
            "ai_platform.files.os.replace",
            side_effect=OSError(errno.EIO, "replace failed"),
        ):
            self._assert_app_error(
                500,
                "file_write_failed",
                self.browser.save_text_file,
                "text.txt",
                "failed\n",
                str(result["sha256"]),
            )
        after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
