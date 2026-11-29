from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ai_platform.files import ProjectFiles
from ai_platform.security import AppError


class ProjectFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "project"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("secret", encoding="utf-8")
        (self.root / "readme.txt").write_text("hello", encoding="utf-8")
        (self.root / "empty.txt").write_text("", encoding="utf-8")
        (self.root / "binary.bin").write_bytes(b"abc\x00def")
        (self.root / "large.txt").write_bytes(b"a" * 1025)
        (self.root / "sub").mkdir()
        (self.root / "sub" / "nested.txt").write_text("nested", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]", encoding="utf-8")
        os.symlink(self.outside / "secret.txt", self.root / "link.txt")
        os.symlink(self.outside, self.root / "linkdir")
        os.mkfifo(self.root / "pipe")
        bad_name = os.path.join(os.fsencode(self.root), b"bad-\xff.txt")
        fd = os.open(bad_name, os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(fd, b"x")
        os.close(fd)
        self.browser = ProjectFiles(
            self.root.resolve(),
            max_file_bytes=1024,
            max_dir_entries=50,
            max_path_length=1024,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_listing_hides_symlinks_git_specials_and_bad_names(self) -> None:
        listing = self.browser.list_directory("")
        names = {entry["name"] for entry in listing["entries"]}
        self.assertIn("readme.txt", names)
        self.assertIn("sub", names)
        self.assertNotIn("link.txt", names)
        self.assertNotIn("linkdir", names)
        self.assertNotIn(".git", names)
        self.assertNotIn("pipe", names)
        self.assertFalse(any(name.startswith("bad-") for name in names))
        self.assertFalse(listing["truncated"])

    def test_nested_listing_and_file_read(self) -> None:
        listing = self.browser.list_directory("sub")
        self.assertEqual(listing["path"], "sub")
        self.assertEqual([entry["name"] for entry in listing["entries"]], ["nested.txt"])
        self.assertEqual(self.browser.read_text_file("sub/nested.txt")["content"], "nested")
        self.assertEqual(self.browser.read_text_file("empty.txt")["content"], "")
        self.assertEqual(self.browser.read_text_file("readme.txt")["size"], 5)

    def test_symlinks_and_git_internals_are_rejected(self) -> None:
        for value in ("link.txt", "linkdir"):
            with self.assertRaises(AppError) as caught:
                self.browser.read_text_file(value)
            self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(AppError) as caught:
            self.browser.list_directory("linkdir")
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaises(AppError) as caught:
            self.browser.read_text_file(".git/config")
        self.assertEqual(caught.exception.code, "git_internals_blocked")

    def test_traversal_and_invalid_paths_are_rejected(self) -> None:
        for value in ("../outside/secret.txt", "/etc/passwd", "sub/../../outside/secret.txt", ""):
            with self.assertRaises(AppError):
                self.browser.read_text_file(value)
        with self.assertRaises(AppError):
            self.browser.list_directory("../outside")
        with self.assertRaises(AppError):
            self.browser.list_directory("missing")
        with self.assertRaises(AppError):
            self.browser.read_text_file("missing.txt")

    def test_file_limits_and_binary_detection(self) -> None:
        with self.assertRaises(AppError) as caught:
            self.browser.read_text_file("large.txt")
        self.assertEqual(caught.exception.status, 413)
        with self.assertRaises(AppError) as caught:
            self.browser.read_text_file("binary.bin")
        self.assertEqual(caught.exception.status, 415)
        with self.assertRaises(AppError) as caught:
            self.browser.read_text_file("sub")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(AppError) as caught:
            self.browser.read_text_file("pipe")
        self.assertEqual(caught.exception.status, 400)

    def test_directory_entry_limit(self) -> None:
        limited = Path(self.base) / "limited"
        limited.mkdir()
        for index in range(8):
            (limited / f"file-{index}.txt").write_text("x", encoding="utf-8")
        browser = ProjectFiles(
            limited.resolve(),
            max_file_bytes=1024,
            max_dir_entries=3,
            max_path_length=1024,
        )
        listing = browser.list_directory("")
        self.assertTrue(listing["truncated"])
        self.assertEqual(len(listing["entries"]), 3)

    def test_changed_root_is_rejected(self) -> None:
        root = self.base / "changing"
        root.mkdir()
        (root / "file.txt").write_text("x", encoding="utf-8")
        browser = ProjectFiles(
            root.resolve(),
            max_file_bytes=1024,
            max_dir_entries=50,
            max_path_length=1024,
        )
        backup = self.base / "changing-backup"
        root.rename(backup)
        os.symlink(self.outside, root)
        with self.assertRaises(AppError) as caught:
            browser.list_directory("")
        self.assertEqual(caught.exception.code, "project_root_changed")


if __name__ == "__main__":
    unittest.main()
