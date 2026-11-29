from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_platform.db import Database
from ai_platform.events import EventHub, EventStore
from ai_platform.projects import ProjectStore
from ai_platform.security import AppError
from ai_platform.tasks import TaskStore
from ai_platform.workspaces import WorkspaceService


class WorkspaceServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "platform-data"
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.database = Database(self.data_dir / "platform.sqlite3")
        self.database.initialize()
        self.projects = ProjectStore(self.database)
        preview = self.projects.preview(str(self.project_root))
        self.project = self.projects.add(
            str(self.project_root), str(preview["canonical_path"]), True
        )
        self.events = EventStore(self.database)
        self.hub = EventHub(self.events, max_clients=4, heartbeat_seconds=0.05)
        self.tasks = TaskStore(self.database, self.events, self.hub)
        self.task, _ = self.tasks.create_task(
            self.project.id, "workspace-test", "Workspace test", "Inspect a disposable copy."
        )
        self.run = self.tasks.create_run(str(self.task["id"]))
        self.workspaces = WorkspaceService(
            self.projects, self.tasks, self.data_dir, max_bytes=1024 * 1024, max_files=100
        )

    def tearDown(self) -> None:
        self.hub.close()
        self.temp.cleanup()

    def create(self, *, max_bytes: int = 1024 * 1024, max_files: int = 100):
        return WorkspaceService(
            self.projects, self.tasks, self.data_dir,
            max_bytes=max_bytes, max_files=max_files,
        ).create_workspace(self.project.id, str(self.run["id"]))

    def test_non_git_copy_includes_untracked_and_modified_files_and_empty_dirs(self) -> None:
        (self.project_root / "modified.txt").write_text("local edit", encoding="utf-8")
        (self.project_root / "untracked.txt").write_text("new file", encoding="utf-8")
        (self.project_root / "empty").mkdir()
        os.chmod(self.project_root / "modified.txt", 0o751)
        os.utime(self.project_root / "modified.txt", ns=(1_500_000_000_000_000_000, 1_600_000_000_000_000_000))
        os.utime(self.project_root, ns=(1_500_000_000_000_000_000, 1_600_000_000_000_000_000))
        source_file_atime = (self.project_root / "modified.txt").stat().st_atime_ns
        source_dir_atime = self.project_root.stat().st_atime_ns

        workspace = self.create()
        content = Path(workspace["workspace_path"])
        self.assertEqual((content / "modified.txt").read_text(encoding="utf-8"), "local edit")
        self.assertEqual((content / "untracked.txt").read_text(encoding="utf-8"), "new file")
        self.assertTrue((content / "empty").is_dir())
        self.assertEqual(stat.S_IMODE((content / "modified.txt").stat().st_mode), 0o751)
        self.assertEqual((content / "modified.txt").stat().st_mtime_ns, 1_600_000_000_000_000_000)
        self.assertEqual((self.project_root / "modified.txt").stat().st_atime_ns, source_file_atime)
        self.assertEqual(self.project_root.stat().st_atime_ns, source_dir_atime)

    def test_git_directory_is_copied_without_git_commands(self) -> None:
        git_dir = self.project_root / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (self.project_root / "tracked.txt").write_text("modified working copy", encoding="utf-8")
        (self.project_root / "untracked.txt").write_text("untracked", encoding="utf-8")

        content = Path(self.create()["workspace_path"])
        self.assertEqual((content / ".git" / "HEAD").read_text(encoding="utf-8"), "ref: refs/heads/main\n")
        self.assertEqual((content / "tracked.txt").read_text(encoding="utf-8"), "modified working copy")
        self.assertEqual((content / "untracked.txt").read_text(encoding="utf-8"), "untracked")

    def test_source_hardlinks_become_independent_workspace_files(self) -> None:
        source = self.project_root / "one.txt"
        source.write_text("same inode at source", encoding="utf-8")
        os.link(source, self.project_root / "two.txt")
        content = Path(self.create()["workspace_path"])
        one = (content / "one.txt").stat()
        two = (content / "two.txt").stat()
        self.assertNotEqual(one.st_ino, two.st_ino)
        self.assertNotEqual(one.st_ino, source.stat().st_ino)

    def test_change_inspection_reports_added_modified_deleted_and_metadata(self) -> None:
        (self.project_root / "modify.txt").write_text("before", encoding="utf-8")
        (self.project_root / "delete.txt").write_text("remove", encoding="utf-8")
        workspace = self.create()
        content = Path(workspace["workspace_path"])
        (content / "modify.txt").write_text("after", encoding="utf-8")
        (content / "delete.txt").unlink()
        (content / "added.txt").write_text("added", encoding="utf-8")

        changes = self.workspaces.inspect_changes(self.project.id, str(self.run["id"]))
        self.assertEqual([item["path"] for item in changes["added"]], ["added.txt"])
        self.assertEqual([item["path"] for item in changes["deleted"]], ["delete.txt"])
        modified = {item["path"]: item for item in changes["modified"]}
        self.assertIn("modify.txt", modified)
        self.assertIn("sha256", modified["modify.txt"]["workspace"])
        self.assertIn("mode", modified["modify.txt"]["baseline"])

    def test_symlinks_are_reported_and_never_copied_or_followed(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text("outside stays private", encoding="utf-8")
        link = self.project_root / "outside-link"
        link.symlink_to(outside)
        os.utime(link, ns=(1_500_000_000_000_000_000, 1_600_000_000_000_000_000), follow_symlinks=False)
        source_link_atime = link.lstat().st_atime_ns
        workspace = self.create()
        content = Path(workspace["workspace_path"])
        self.assertFalse((content / "outside-link").exists())
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside stays private")
        self.assertEqual(link.lstat().st_atime_ns, source_link_atime)
        metadata = self.workspaces.get_workspace(self.project.id, str(self.run["id"]))
        self.assertIn("outside-link", [item["path"] for item in metadata["unsupported_entries"]])

        (content / "new-link").symlink_to(outside)
        changes = self.workspaces.inspect_changes(self.project.id, str(self.run["id"]))
        self.assertIn("new-link", [item["path"] for item in changes["added"]])
        self.assertIn("new-link", [item["path"] for item in changes["unsupported_entries"]])
        self.assertEqual(outside.read_text(encoding="utf-8"), "outside stays private")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO creation is not supported")
    def test_special_files_are_reported_not_copied(self) -> None:
        os.mkfifo(self.project_root / "pipe")
        content = Path(self.create()["workspace_path"])
        self.assertFalse((content / "pipe").exists())
        metadata = self.workspaces.get_workspace(self.project.id, str(self.run["id"]))
        entries = {item["path"]: item for item in metadata["unsupported_entries"]}
        self.assertEqual(entries["pipe"]["kind"], "special")

    def test_byte_and_file_limits_fail_and_remove_only_partial_workspace(self) -> None:
        (self.project_root / "large.txt").write_text("four", encoding="utf-8")
        with self.assertRaises(AppError) as caught:
            self.create(max_bytes=3)
        self.assertEqual(caught.exception.code, "workspace_byte_limit")
        with self.assertRaises(AppError) as missing:
            self.workspaces.get_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(missing.exception.code, "workspace_not_found")

        (self.project_root / "large.txt").unlink()
        (self.project_root / "one.txt").write_text("1", encoding="utf-8")
        (self.project_root / "two.txt").write_text("2", encoding="utf-8")
        with self.assertRaises(AppError) as caught:
            self.create(max_files=1)
        self.assertEqual(caught.exception.code, "workspace_file_limit")
        self.assertEqual(sorted(path.name for path in self.project_root.iterdir()), ["one.txt", "two.txt"])

    def test_source_mutation_during_copy_fails_without_claiming_snapshot(self) -> None:
        source = self.project_root / "changing.txt"
        source.write_text("before", encoding="utf-8")
        service = self.workspaces
        real_stream = WorkspaceService._stream_file

        def mutate_after_read(source_fd, destination_fd, budget):
            result = real_stream(service, source_fd, destination_fd, budget)
            source.write_text("changed during copy", encoding="utf-8")
            return result

        with patch.object(service, "_stream_file", side_effect=mutate_after_read):
            with self.assertRaises(AppError) as caught:
                service.create_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_source_changed")
        self.assertEqual(source.read_text(encoding="utf-8"), "changed during copy")
        with self.assertRaises(AppError):
            self.workspaces.get_workspace(self.project.id, str(self.run["id"]))

    def test_duplicate_creation_and_existing_path_collision_are_rejected(self) -> None:
        self.create()
        with self.assertRaises(AppError) as caught:
            self.create()
        self.assertEqual(caught.exception.code, "workspace_exists")

        other_root = self.root / "other-project"
        other_root.mkdir()
        preview = self.projects.preview(str(other_root))
        other_project = self.projects.add(str(other_root), str(preview["canonical_path"]), True)
        other_task, _ = self.tasks.create_task(other_project.id, "collision", "Collision", "Task")
        other_run = self.tasks.create_run(str(other_task["id"]))
        collision = self.workspaces.workspace_root / other_project.id / str(other_run["id"])
        collision.parent.mkdir(parents=True, exist_ok=True)
        collision.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(AppError) as caught:
            self.workspaces.create_workspace(other_project.id, str(other_run["id"]))
        self.assertEqual(caught.exception.code, "workspace_exists")
        self.assertTrue(collision.is_symlink())

    def test_concurrent_creation_reserves_exactly_one_workspace(self) -> None:
        (self.project_root / "source.txt").write_text("copy", encoding="utf-8")
        barrier = threading.Barrier(2)
        results: list[object] = []
        lock = threading.Lock()

        def create() -> None:
            service = WorkspaceService(self.projects, self.tasks, self.data_dir)
            barrier.wait(timeout=3)
            try:
                result: object = service.create_workspace(self.project.id, str(self.run["id"]))
            except AppError as exc:
                result = exc.code
            with lock:
                results.append(result)

        threads = [threading.Thread(target=create) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertEqual(results.count("workspace_exists"), 1)

    def test_invalid_project_run_association_and_traversal_ids_are_rejected(self) -> None:
        other_root = self.root / "other-project"
        other_root.mkdir()
        preview = self.projects.preview(str(other_root))
        other_project = self.projects.add(str(other_root), str(preview["canonical_path"]), True)
        with self.assertRaises(AppError) as caught:
            self.workspaces.create_workspace(other_project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_run_project_mismatch")
        for project_id, run_id in (("../outside", str(self.run["id"])), (self.project.id, "../outside")):
            with self.assertRaises(AppError):
                self.workspaces.create_workspace(project_id, run_id)

    def test_platform_workspace_root_cannot_be_inside_registered_project(self) -> None:
        preview = self.projects.preview(str(self.root))
        parent_project = self.projects.add(str(self.root), str(preview["canonical_path"]), True)
        task, _ = self.tasks.create_task(parent_project.id, "parent-project", "Parent", "Task")
        run = self.tasks.create_run(str(task["id"]))
        with self.assertRaises(AppError) as caught:
            self.workspaces.create_workspace(parent_project.id, str(run["id"]))
        self.assertEqual(caught.exception.code, "workspace_storage_inside_project")

    def test_discard_is_confined_and_original_project_remains_unchanged(self) -> None:
        original = self.project_root / "keep.txt"
        original.write_text("original", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("do not delete", encoding="utf-8")
        workspace = self.create()
        content = Path(workspace["workspace_path"])
        (content / "link").symlink_to(outside)
        (content / "keep.txt").write_text("workspace edit", encoding="utf-8")

        result = self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "discarded")
        self.assertFalse(Path(workspace["workspace_root_path"]).exists())
        self.assertEqual(original.read_text(encoding="utf-8"), "original")
        self.assertEqual(outside.read_text(encoding="utf-8"), "do not delete")

    def test_failed_cleanup_reports_recovery_and_keeps_incomplete_workspace(self) -> None:
        (self.project_root / "large.txt").write_text("too many bytes", encoding="utf-8")
        service = WorkspaceService(self.projects, self.tasks, self.data_dir, max_bytes=2, max_files=10)
        with patch.object(service, "_remove_reserved_workspace", side_effect=OSError("forced cleanup failure")):
            with self.assertRaises(AppError) as caught:
                service.create_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_required")
        metadata = service.get_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(metadata["state"], "recovery_required")
        self.assertEqual(metadata["issue"], "cleanup_unconfirmed")
        self.assertTrue(Path(metadata["workspace_root_path"]).is_dir())
        self.assertEqual((self.project_root / "large.txt").read_text(encoding="utf-8"), "too many bytes")
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_failed_discard_keeps_workspace_marked_for_recovery(self) -> None:
        self.create()
        with patch.object(self.workspaces, "_remove_reserved_workspace", side_effect=OSError("forced")):
            with self.assertRaises(AppError) as caught:
                self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_required")
        self.assertEqual(
            self.workspaces.get_workspace(self.project.id, str(self.run["id"]))["state"],
            "recovery_required",
        )
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_no_schema_change_and_original_inventory_is_unchanged(self) -> None:
        (self.project_root / "one.txt").write_text("one", encoding="utf-8")
        before = {path.relative_to(self.project_root).as_posix(): path.read_bytes()
                  for path in self.project_root.rglob("*") if path.is_file()}
        version_before = self.database.connect()
        with version_before as connection:
            schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
        workspace = self.create()
        self.workspaces.inspect_changes(self.project.id, str(self.run["id"]))
        self.assertEqual({path.relative_to(self.project_root).as_posix(): path.read_bytes()
                          for path in self.project_root.rglob("*") if path.is_file()}, before)
        with self.database.connect() as connection:
            schema_version_after = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(schema_version_after, schema_version)
        self.assertFalse(Path(workspace["workspace_path"]).is_relative_to(self.project_root))

    def test_review_detects_workspace_changes_and_original_conflicts(self) -> None:
        (self.project_root / "modify.txt").write_text("baseline", encoding="utf-8")
        (self.project_root / "delete.txt").write_text("remove", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "modify.txt").write_text("workspace", encoding="utf-8")
        (content / "delete.txt").unlink()
        (content / "added.txt").write_text("new", encoding="utf-8")

        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.assertEqual([x["path"] for x in review["changes"]["added"]], ["added.txt"])
        self.assertEqual([x["path"] for x in review["changes"]["modified"]], ["modify.txt"])
        self.assertEqual([x["path"] for x in review["changes"]["deleted"]], ["delete.txt"])
        self.assertIn("baseline_fingerprint", review["changes"]["modified"][0])
        self.assertIn("original_fingerprint", review["changes"]["modified"][0])
        self.assertIn("workspace_fingerprint", review["changes"]["modified"][0])

        (self.project_root / "modify.txt").write_text("external", encoding="utf-8")
        conflicted = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.assertEqual([x["path"] for x in conflicted["changes"]["conflicted"]], ["modify.txt"])

    def test_apply_selected_review_changes_and_keep_unselected_paths(self) -> None:
        (self.project_root / "edit.txt").write_text("old", encoding="utf-8")
        (self.project_root / "remove.txt").write_text("remove", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "edit.txt").write_text("new", encoding="utf-8")
        (content / "remove.txt").unlink()
        (content / "add.txt").write_text("added", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))

        result = self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["edit.txt", "add.txt"]
        )
        self.assertEqual((self.project_root / "edit.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual((self.project_root / "add.txt").read_text(encoding="utf-8"), "added")
        self.assertTrue((self.project_root / "remove.txt").exists())
        self.assertEqual(result["outcomes"]["edit.txt"]["status"], "applied")
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["state"], "completed")
        self.assertIn("edit.txt", recovery["paths_applied"])
        self.assertTrue(recovery["backups"]["edit.txt"]["available"])

    def test_apply_rejects_stale_review_and_unselected_paths(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("workspace", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        with self.assertRaises(AppError) as unselected:
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["elsewhere.txt"]
            )
        self.assertEqual(unselected.exception.code, "workspace_path_not_reviewed")
        (self.project_root / "file.txt").write_text("concurrent", encoding="utf-8")
        with self.assertRaises(AppError) as stale:
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
            )
        self.assertEqual(stale.exception.code, "workspace_review_stale")
        self.assertEqual((self.project_root / "file.txt").read_text(encoding="utf-8"), "concurrent")

    def test_recovery_journal_survives_partial_apply_and_reports_pending_paths(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def fail_after_uncertain_write(project, plan):
            real_apply(project, plan)
            if plan["path"] == "b.txt":
                (self.project_root / "b.txt").write_text("concurrent", encoding="utf-8")
                raise OSError("verification lost after concurrent write")

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=fail_after_uncertain_write):
            result = self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
            )
        self.assertEqual(result["state"], "recovery_required")
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["paths_applied"], ["a.txt"])
        self.assertEqual(recovery["paths_uncertain"], ["b.txt"])
        self.assertTrue(recovery["manual_recovery_required"])
        self.assertEqual((self.project_root / "a.txt").read_text(encoding="utf-8"), "a1")
        self.assertEqual((self.project_root / "b.txt").read_text(encoding="utf-8"), "concurrent")

    def test_review_conflicts_when_original_path_appears_disappears_or_changes_type(self) -> None:
        (self.project_root / "vanish.txt").write_text("old", encoding="utf-8")
        (self.project_root / "becomes-link.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "vanish.txt").write_text("workspace", encoding="utf-8")
        (content / "becomes-link.txt").write_text("workspace", encoding="utf-8")
        (content / "appears.txt").write_text("workspace", encoding="utf-8")

        (self.project_root / "vanish.txt").unlink()
        (self.project_root / "appears.txt").write_text("external", encoding="utf-8")
        (self.project_root / "becomes-link.txt").unlink()
        (self.project_root / "becomes-link.txt").symlink_to(self.root / "outside")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        conflicted = {item["path"] for item in review["changes"]["conflicted"]}
        self.assertEqual(conflicted, {"appears.txt", "becomes-link.txt", "vanish.txt"})
        self.assertEqual(review["changes"]["added"], [])
        self.assertEqual(review["changes"]["modified"], [])
        self.assertEqual(review["changes"]["deleted"], [])

    def test_workspace_tampering_and_review_file_tampering_are_rejected(self) -> None:
        (self.project_root / "file.txt").write_text("original", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("reviewed", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        (content / "file.txt").write_text("tampered", encoding="utf-8")
        with self.assertRaises(AppError) as stale_workspace:
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
            )
        self.assertEqual(stale_workspace.exception.code, "workspace_review_stale")
        self.assertEqual((self.project_root / "file.txt").read_text(encoding="utf-8"), "original")

        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        review_file = Path(self.workspaces.workspace_root) / self.project.id / str(self.run["id"]) / f"review-{review['review_id']}.json"
        review_file.write_text("{}", encoding="utf-8")
        with self.assertRaises(AppError) as corrupt:
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
            )
        self.assertEqual(corrupt.exception.code, "workspace_review_stale")

    def test_duplicate_traversal_and_unsupported_paths_cannot_be_applied(self) -> None:
        (self.project_root / "edit.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "edit.txt").write_text("new", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("untouched", encoding="utf-8")
        (content / "link.txt").symlink_to(outside)
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.assertEqual([x["path"] for x in review["changes"]["unsupported"]], ["link.txt"])
        for paths, code in ((["edit.txt", "edit.txt"], "duplicate_workspace_path"),
                            (["../outside.txt"], "invalid_path"),
                            (["link.txt"], "workspace_path_not_applicable")):
            with self.assertRaises(AppError) as caught:
                self.workspaces.apply_changes(self.project.id, str(self.run["id"]), review["review_id"], paths)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")
        self.assertEqual((self.project_root / "edit.txt").read_text(encoding="utf-8"), "old")

    def test_apply_deletes_only_selected_file_and_preserves_backup(self) -> None:
        (self.project_root / "delete.txt").write_text("delete", encoding="utf-8")
        (self.project_root / "keep.txt").write_text("keep", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "delete.txt").unlink()
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        result = self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["delete.txt"]
        )
        self.assertFalse((self.project_root / "delete.txt").exists())
        self.assertEqual((self.project_root / "keep.txt").read_text(encoding="utf-8"), "keep")
        self.assertTrue(result["backups"]["delete.txt"]["available"])
        self.assertFalse(result["manual_recovery_required"])
        with self.assertRaises(AppError) as discard:
            self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))
        self.assertEqual(discard.exception.code, "workspace_recovery_required")

    def test_parent_directory_metadata_change_conflicts_with_nested_apply(self) -> None:
        nested = self.project_root / "nested"
        nested.mkdir()
        (nested / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "nested" / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        os.chmod(nested, 0o700)
        with self.assertRaises(AppError) as caught:
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["nested/file.txt"]
            )
        self.assertEqual(caught.exception.code, "workspace_review_stale")
        self.assertEqual((nested / "file.txt").read_text(encoding="utf-8"), "old")

    def test_parent_symlink_swap_during_apply_never_writes_outside_project(self) -> None:
        nested = self.project_root / "nested"
        nested.mkdir()
        (nested / "file.txt").write_text("old", encoding="utf-8")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "file.txt").write_text("outside", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "nested" / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def swap_parent_then_apply(project, plan):
            nested.rename(self.project_root / "nested-original")
            nested.symlink_to(outside, target_is_directory=True)
            return real_apply(project, plan)

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=swap_parent_then_apply):
            result = self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["nested/file.txt"]
            )
        self.assertEqual((outside / "file.txt").read_text(encoding="utf-8"), "outside")
        self.assertEqual((self.project_root / "nested-original" / "file.txt").read_text(encoding="utf-8"), "old")
        self.assertEqual(result["paths_uncertain"], ["nested/file.txt"])
        self.assertTrue(result["manual_recovery_required"])

    @unittest.skipUnless(hasattr(os, "setxattr") and hasattr(os, "listxattr"), "extended attributes are not supported")
    def test_files_with_extended_attributes_are_not_applicable(self) -> None:
        file_path = self.project_root / "metadata.txt"
        file_path.write_text("old", encoding="utf-8")
        try:
            os.setxattr(file_path, "user.ai-platform-test", b"keep")
        except OSError as exc:
            self.skipTest(f"extended attributes are unavailable: {exc}")
        content = Path(self.create()["workspace_path"])
        (content / "metadata.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.assertEqual([x["path"] for x in review["changes"]["unsupported"]], ["metadata.txt"])
        self.assertEqual(os.getxattr(file_path, "user.ai-platform-test"), b"keep")

    def test_journal_corruption_and_backup_corruption_are_reported(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_path = Path(self.workspaces.workspace_root) / self.project.id / str(self.run["id"])
        backup = next(run_path.glob("apply-backup-*.bin"))
        backup.write_bytes(b"corrupted backup")
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertFalse(recovery["backups"]["file.txt"]["available"])
        self.assertTrue(recovery["manual_recovery_required"])

        journal_path = run_path / "apply-journal.json"
        journal_path.write_text("{}", encoding="utf-8")
        with self.assertRaises(AppError) as corrupt:
            self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(corrupt.exception.code, "workspace_journal_invalid")

    # --- M2.4B: Recovery finalization tests ---

    def _rewrite_journal_state(self, new_state):
        """Rewrite the apply journal with a new state and valid integrity hash."""
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        jp = run_path / "apply-journal.json"
        raw = json.loads(jp.read_text(encoding="utf-8"))
        raw.pop("integrity_sha256", None)
        raw["state"] = new_state
        unsigned = {k: v for k, v in raw.items() if k != "integrity_sha256"}
        raw["integrity_sha256"] = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True).encode("ascii")
        ).hexdigest()
        jp.write_text(json.dumps(raw, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=True), encoding="utf-8")

    def test_finalize_completed_apply_removes_recovery_data(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")
        self.assertIn("file.txt", result["paths_applied"])
        self.assertEqual(result["paths_acknowledged_uncertain"], [])
        self.assertEqual(result["paths_acknowledged_backup_loss"], [])
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        self.assertFalse((run_path / "apply-journal.json").exists())
        self.assertEqual(list(run_path.glob("apply-backup-*.bin")), [])
        self.assertEqual(list(run_path.glob("review-*.json")), [])
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_finalize_add_only_has_no_backup_to_acknowledge(self) -> None:
        content = Path(self.create()["workspace_path"])
        (content / "new.txt").write_text("added", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["new.txt"]
        )
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_backup_loss"], [])
        self.assertEqual((self.project_root / "new.txt").read_text(encoding="utf-8"), "added")

    def test_finalize_partial_deterministic_needs_no_acknowledgment(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def fail_on_b(project, plan):
            if plan["path"] == "b.txt":
                raise AppError(409, "workspace_review_stale", "forced")
            return real_apply(project, plan)

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=fail_on_b):
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
            )
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")
        self.assertIn("a.txt", result["paths_applied"])
        self.assertIn("b.txt", result["paths_not_applied"])

    def test_finalize_uncertain_paths_require_acknowledgment(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def make_uncertain(project, plan):
            real_apply(project, plan)
            if plan["path"] == "b.txt":
                (self.project_root / "b.txt").write_text("concurrent", encoding="utf-8")
                raise OSError("lost after concurrent write")

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=make_uncertain):
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
            )
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_uncertain_paths")
        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]),
            acknowledge_uncertain=["b.txt"],
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_uncertain"], ["b.txt"])

    def test_finalize_backup_loss_requires_separate_acknowledgment(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        self.assertEqual((self.project_root / "file.txt").read_text(encoding="utf-8"), "new")
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        backup = next(run_path.glob("apply-backup-*.bin"))
        backup.write_bytes(b"corrupted")
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_backup_loss")
        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]),
            acknowledge_backup_loss=["file.txt"],
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_backup_loss"], ["file.txt"])

    def test_finalize_rejects_bad_acknowledgment_paths(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        for kwargs, code in (
            ({"acknowledge_uncertain": ["nonexistent.txt"]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_backup_loss": ["file.txt"]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": ["a.txt", "a.txt"]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": ["../outside"]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": "file.txt"}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": [123]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": [""]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_uncertain": ["file.txt/"]}, "workspace_recovery_invalid_acknowledgment"),
            ({"acknowledge_backup_loss": [".git/config"]}, "workspace_recovery_invalid_acknowledgment"),
        ):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(
                    self.project.id, str(self.run["id"]), **kwargs
                )
            self.assertEqual(caught.exception.code, code)

    def test_finalize_missing_and_corrupted_backups_reported_individually(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        (run_path / f"apply-backup-{review['review_id']}-0.bin").unlink()
        (run_path / f"apply-backup-{review['review_id']}-1.bin").write_bytes(b"corrupted")

        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["paths_applied"], ["a.txt", "b.txt"])
        self.assertEqual(recovery["paths_uncertain"], [])
        self.assertEqual(recovery["paths_backup_issues"], ["a.txt", "b.txt"])
        self.assertEqual(recovery["backups"]["a.txt"]["status"], "missing")
        self.assertEqual(recovery["backups"]["b.txt"]["status"], "corrupted")
        self.assertTrue(recovery["manual_recovery_required"])

        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_backup_loss")

        with self.assertRaises(AppError) as partial_ack:
            self.workspaces.finalize_recovery(
                self.project.id, str(self.run["id"]), acknowledge_backup_loss=["a.txt"]
            )
        self.assertEqual(partial_ack.exception.code, "workspace_recovery_backup_loss")

        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]), acknowledge_backup_loss=["a.txt", "b.txt"]
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_uncertain"], [])
        self.assertEqual(result["paths_acknowledged_backup_loss"], ["a.txt", "b.txt"])

    def test_finalize_combined_uncertain_and_backup_loss_acknowledgment(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def make_b_uncertain(project, plan):
            real_apply(project, plan)
            if plan["path"] == "b.txt":
                (self.project_root / "b.txt").write_text("concurrent", encoding="utf-8")
                raise OSError("lost after concurrent write")

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=make_b_uncertain):
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
            )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        (run_path / f"apply-backup-{review['review_id']}-0.bin").write_bytes(b"bad")

        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["paths_uncertain"], ["b.txt"])
        self.assertEqual(recovery["paths_backup_issues"], ["a.txt"])

        with self.assertRaises(AppError) as swapped:
            self.workspaces.finalize_recovery(
                self.project.id, str(self.run["id"]),
                acknowledge_uncertain=["a.txt"], acknowledge_backup_loss=["b.txt"],
            )
        self.assertEqual(swapped.exception.code, "workspace_recovery_invalid_acknowledgment")

        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]),
            acknowledge_uncertain=["b.txt"], acknowledge_backup_loss=["a.txt"],
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_uncertain"], ["b.txt"])
        self.assertEqual(result["paths_acknowledged_backup_loss"], ["a.txt"])

    def test_finalize_no_journal_returns_error(self) -> None:
        self.create()
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "no_recovery_data")

    def test_finalize_corrupt_journal_returns_error(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        (run_path / "apply-journal.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_journal_invalid")

    def test_finalize_rejects_preparing_and_applying_states(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        for bad_state in ("preparing", "applying"):
            self._rewrite_journal_state(bad_state)
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_journal_not_finalizable")

    def test_finalize_rejects_when_temp_files_remain(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        temp_name = f".ai-platform-apply-{review['review_id']}-0.tmp"
        (self.project_root / temp_name).write_text("leftover", encoding="utf-8")
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_temp_files_remain")
        (self.project_root / temp_name).unlink()
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")

    def test_finalize_crash_safe_retry_at_each_cleanup_stage(self) -> None:
        """Verify safe retry after interruption before/during/after every cleanup stage."""
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        real_write_json = self.workspaces._write_private_json
        real_unlink = os.unlink

        # Stage 0: fail writing initial finalizing checkpoint
        with patch.object(self.workspaces, "_write_private_json", side_effect=OSError("checkpoint fail")):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(json.loads((run_path / "apply-journal.json").read_text())["state"], "completed")
        self.assertEqual(len(list(run_path.glob("apply-backup-*.bin"))), 2)

        # Stage 1a: allow checkpoint + backup 1 removal, fail when writing "removing" for backup 2
        write_count = [0]
        def fail_on_write_4(directory_fd, name, value, *, replace=True):
            write_count[0] += 1
            if write_count[0] == 4:
                raise OSError("stage 1a fail")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_on_write_4):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(len(list(run_path.glob("apply-backup-*.bin"))), 1)
        mid_inspection = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(mid_inspection["state"], "finalizing")
        self.assertEqual(mid_inspection["backups"]["a.txt"]["status"], "removed_during_finalization")
        self.assertEqual(mid_inspection["backups"]["b.txt"]["status"], "available")
        self.assertEqual(mid_inspection["paths_backup_issues"], [])

        # Stage 1b: retry, fail os.unlink on backup 2 (after "removing" recorded)
        def fail_backup2_unlink(*args, **kwargs):
            if args and isinstance(args[0], str) and args[0].endswith("-1.bin"):
                raise PermissionError("stage 1b fail")
            return real_unlink(*args, **kwargs)

        with patch("os.unlink", side_effect=fail_backup2_unlink):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(len(list(run_path.glob("apply-backup-*.bin"))), 1)
        self.assertEqual(
            json.loads((run_path / "apply-journal.json").read_text())["entries"][1]["backup_cleanup_status"],
            "removing",
        )

        # Stage 1c: retry, backup 2 unlink succeeds, fail writing "removed" right after!
        def fail_after_backup2_unlink(directory_fd, name, value, *, replace=True):
            if name == "apply-journal.json" and value["entries"][1].get("backup_cleanup_status") == "removed":
                raise OSError("stage 1c fail")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_after_backup2_unlink):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(list(run_path.glob("apply-backup-*.bin")), [])
        self.assertEqual(
            json.loads((run_path / "apply-journal.json").read_text())["entries"][1]["backup_cleanup_status"],
            "removing",
        )

        # Stage 2a: retry, fail writing review "removing"
        def fail_review_removing(directory_fd, name, value, *, replace=True):
            if name == "apply-journal.json" and value.get("finalization", {}).get("review_cleanup_status") == "removing":
                raise OSError("stage 2a fail")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_review_removing):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(len(list(run_path.glob("review-*.json"))), 1)

        # Stage 2b: retry, fail os.unlink on review file
        def fail_review_unlink(*args, **kwargs):
            if args and isinstance(args[0], str) and args[0].startswith("review-"):
                raise PermissionError("stage 2b fail")
            return real_unlink(*args, **kwargs)

        with patch("os.unlink", side_effect=fail_review_unlink):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(len(list(run_path.glob("review-*.json"))), 1)

        # Stage 2c: retry, review unlink succeeds, fail writing review "removed"
        def fail_review_removed(directory_fd, name, value, *, replace=True):
            if name == "apply-journal.json" and value.get("finalization", {}).get("review_cleanup_status") == "removed":
                raise OSError("stage 2c fail")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_review_removed):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertEqual(list(run_path.glob("review-*.json")), [])
        self.assertTrue((run_path / "apply-journal.json").exists())

        # Stage 3/4: retry, fail os.unlink on apply-journal.json
        def fail_journal_unlink(*args, **kwargs):
            if args and args[0] == "apply-journal.json":
                raise PermissionError("stage 4 fail")
            return real_unlink(*args, **kwargs)

        with patch("os.unlink", side_effect=fail_journal_unlink):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        self.assertTrue((run_path / "apply-journal.json").exists())

        # Final retry completes finalization and allows discard
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")
        self.assertFalse((run_path / "apply-journal.json").exists())
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_finalize_retry_distinguishes_unverified_missing_backup_and_preserves_journal(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        real_write_json = self.workspaces._write_private_json

        # Interrupt right after checkpoint, BEFORE backup 0 is marked "removing".
        write_count = [0]
        def fail_before_first_removing(directory_fd, name, value, *, replace=True):
            write_count[0] += 1
            if write_count[0] == 2:
                raise OSError("interrupted before removing")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_before_first_removing):
            with self.assertRaises(AppError):
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))

        # Externally delete backup 0 while journal still records it as "verified" (never started removal).
        (run_path / f"apply-backup-{review['review_id']}-0.bin").unlink()
        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_backup_loss")
        self.assertTrue((run_path / "apply-journal.json").exists())
        self.assertTrue((run_path / f"apply-backup-{review['review_id']}-1.bin").exists())

    def test_finalize_retry_with_acknowledgments_enforces_exact_match(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        real_apply = self.workspaces._apply_reviewed_path

        def make_b_uncertain(project, plan):
            real_apply(project, plan)
            if plan["path"] == "b.txt":
                (self.project_root / "b.txt").write_text("concurrent", encoding="utf-8")
                raise OSError("lost after concurrent write")

        with patch.object(self.workspaces, "_apply_reviewed_path", side_effect=make_b_uncertain):
            self.workspaces.apply_changes(
                self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
            )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        real_unlink = os.unlink

        def fail_journal(*args, **kwargs):
            if args and args[0] == "apply-journal.json":
                raise PermissionError("interrupted")
            return real_unlink(*args, **kwargs)

        with patch("os.unlink", side_effect=fail_journal):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(
                    self.project.id, str(self.run["id"]), acknowledge_uncertain=["b.txt"]
                )
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")

        with self.assertRaises(AppError) as missing_ack:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(missing_ack.exception.code, "workspace_recovery_uncertain_paths")

        with self.assertRaises(AppError) as wrong_ack:
            self.workspaces.finalize_recovery(
                self.project.id, str(self.run["id"]), acknowledge_uncertain=["a.txt"]
            )
        self.assertEqual(wrong_ack.exception.code, "workspace_recovery_invalid_acknowledgment")

        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]), acknowledge_uncertain=["b.txt"]
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_uncertain"], ["b.txt"])
        self.assertFalse((run_path / "apply-journal.json").exists())

    def test_finalize_backup_removal_failure_preserves_all_recovery_data(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        real_unlink = os.unlink
        def fail_all_backups(*args, **kwargs):
            name = args[0] if args else ""
            if isinstance(name, str) and name.startswith("apply-backup-"):
                raise PermissionError("disk protected")
            return real_unlink(*args, **kwargs)
        with patch("os.unlink", side_effect=fail_all_backups):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_finalization_failed")
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        self.assertTrue((run_path / "apply-journal.json").exists())
        self.assertTrue(any(run_path.glob("apply-backup-*.bin")))
        # Retry succeeds once disk is accessible
        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")

    def _write_hashed_journal(self, raw: dict) -> None:
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        jp = run_path / "apply-journal.json"
        unsigned = {k: v for k, v in raw.items() if k != "integrity_sha256"}
        signed = dict(unsigned)
        signed["integrity_sha256"] = hashlib.sha256(
            json.dumps(unsigned, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=True).encode("ascii")
        ).hexdigest()
        jp.write_text(json.dumps(signed, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=True), encoding="utf-8")

    def test_finalize_retry_allows_acknowledging_newly_missing_and_corrupted_backups(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["a.txt", "b.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        real_write_json = self.workspaces._write_private_json

        # Interrupt after backup 0 ("a.txt") is removed, before backup 1 ("b.txt") starts removing.
        write_count = [0]
        def fail_before_second_removing(directory_fd, name, value, *, replace=True):
            write_count[0] += 1
            if write_count[0] == 4:
                raise OSError("interrupted")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_before_second_removing):
            with self.assertRaises(AppError):
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))

        # Corrupt backup 1 while journal still records it as "verified".
        backup1 = run_path / f"apply-backup-{review['review_id']}-1.bin"
        backup1.write_bytes(b"corrupted after stage 0")

        # Retrying without acknowledgment refuses (never silently converts to acknowledged_loss).
        with self.assertRaises(AppError) as missing_ack:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(missing_ack.exception.code, "workspace_recovery_backup_loss")
        self.assertEqual(missing_ack.exception.details, {"paths": ["b.txt"]})

        # Unrelated or already-removed path acknowledgments are rejected.
        for bad_ack in (["a.txt"], ["a.txt", "b.txt"], ["nonexistent.txt"]):
            with self.assertRaises(AppError) as invalid_ack:
                self.workspaces.finalize_recovery(
                    self.project.id, str(self.run["id"]), acknowledge_backup_loss=bad_ack
                )
            self.assertEqual(invalid_ack.exception.code, "workspace_recovery_invalid_acknowledgment")

        # Interrupt right after persisting the newly accepted acknowledgment, before Stage 1 unlinks backup1.
        def fail_after_ack_persist(directory_fd, name, value, *, replace=True):
            if (name == "apply-journal.json"
                    and value["entries"][1].get("backup_cleanup_status") == "removing"):
                raise OSError("crash after persisting ack")
            return real_write_json(directory_fd, name, value, replace=replace)

        with patch.object(self.workspaces, "_write_private_json", side_effect=fail_after_ack_persist):
            with self.assertRaises(AppError) as stage_fail:
                self.workspaces.finalize_recovery(
                    self.project.id, str(self.run["id"]), acknowledge_backup_loss=["b.txt"]
                )
            self.assertEqual(stage_fail.exception.code, "workspace_finalization_failed")

        # Verify acknowledgment was durably persisted before Stage 1 cleanup continued.
        persisted = json.loads((run_path / "apply-journal.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["entries"][1]["backup_cleanup_status"], "acknowledged_loss")
        self.assertEqual(persisted["finalization"]["acknowledged_backup_loss"], ["b.txt"])

        # Now delete backup1 completely too, and retry with exact acknowledgment.
        backup1.unlink()
        with self.assertRaises(AppError) as still_requires_ack:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(still_requires_ack.exception.code, "workspace_recovery_backup_loss")

        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]), acknowledge_backup_loss=["b.txt"]
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_backup_loss"], ["b.txt"])
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_malformed_but_validly_hashed_journals_raise_app_error(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        valid_journal = json.loads((run_path / "apply-journal.json").read_text(encoding="utf-8"))
        valid_entry = dict(valid_journal["entries"][0])

        def make_finalizing_base():
            j = json.loads(json.dumps(valid_journal))
            j["state"] = "finalizing"
            j["entries"][0]["backup_cleanup_status"] = "verified"
            j["finalization"] = {
                "started_at": "2026-01-01T00:00:00Z",
                "acknowledged_uncertain": [],
                "acknowledged_backup_loss": [],
                "paths_applied": ["file.txt"],
                "paths_not_applied": [],
                "review_cleanup_status": "pending",
            }
            return j

        mutations = []
        # 1. schema_version bool True == 1
        j = json.loads(json.dumps(valid_journal)); j["schema_version"] = True; mutations.append(j)
        # 2. non-string created_at
        j = json.loads(json.dumps(valid_journal)); j["created_at"] = 123; mutations.append(j)
        # 3. non-dict before state
        j = json.loads(json.dumps(valid_journal)); j["entries"][0]["before"] = "bad"; mutations.append(j)
        # 4. wrong kind in before state
        j = json.loads(json.dumps(valid_journal)); j["entries"][0]["before"]["kind"] = "symlink"; mutations.append(j)
        # 5. added action with non-None before
        j = json.loads(json.dumps(valid_journal)); j["entries"][0]["action"] = "added"; mutations.append(j)
        # 6. deleted action with non-None after_sha256
        j = json.loads(json.dumps(valid_journal)); j["entries"][0]["action"] = "deleted"; mutations.append(j)
        # 7. traversal path
        j = json.loads(json.dumps(valid_journal)); j["entries"][0]["path"] = "../escape"; mutations.append(j)
        # 8. non-finalizing journal carrying finalization dict
        j = make_finalizing_base(); j["state"] = "completed"; mutations.append(j)
        # 9. unhashable dict inside finalization list
        j = make_finalizing_base(); j["finalization"]["acknowledged_backup_loss"] = [{"bad": 1}]; mutations.append(j)
        # 10. path not in journal entries inside acknowledged_uncertain
        j = make_finalizing_base(); j["finalization"]["acknowledged_uncertain"] = ["other.txt"]; mutations.append(j)
        # 11. overlapping paths_applied and paths_not_applied
        j = make_finalizing_base(); j["finalization"]["paths_not_applied"] = ["file.txt"]; mutations.append(j)
        # 12. backup_cleanup_status verified while path in acknowledged_backup_loss
        j = make_finalizing_base(); j["finalization"]["acknowledged_backup_loss"] = ["file.txt"]; mutations.append(j)
        # 13. backup_cleanup_status acknowledged_loss without path in acknowledged_backup_loss
        j = make_finalizing_base(); j["entries"][0]["backup_cleanup_status"] = "acknowledged_loss"; mutations.append(j)
        # 14. invalid review_cleanup_status
        j = make_finalizing_base(); j["finalization"]["review_cleanup_status"] = "bogus"; mutations.append(j)
        # 15. missing backup_cleanup_status in finalizing
        j = make_finalizing_base(); del j["entries"][0]["backup_cleanup_status"]; mutations.append(j)
        # 16. invalid entry non-dict
        j = json.loads(json.dumps(valid_journal)); j["entries"] = [valid_entry, "bad"]; mutations.append(j)

        for malformed in mutations:
            self._write_hashed_journal(malformed)
            with self.assertRaises(AppError) as inspect_err:
                self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(inspect_err.exception.code, "workspace_journal_invalid")
            with self.assertRaises(AppError) as finalize_err:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(finalize_err.exception.code, "workspace_journal_invalid")

    def test_finalize_deleted_action_verifies_and_removes_backup(self) -> None:
        (self.project_root / "delete.txt").write_text("do not lose", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "delete.txt").unlink()
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["delete.txt"]
        )
        self.assertFalse((self.project_root / "delete.txt").exists())
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["paths_applied"], ["delete.txt"])
        self.assertEqual(recovery["backups"]["delete.txt"]["status"], "available")

        result = self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_applied"], ["delete.txt"])
        self.assertEqual(len(result["backups_removed"]), 1)
        self.workspaces.discard_workspace(self.project.id, str(self.run["id"]))

    def test_inspect_and_finalize_agree_when_temp_check_uncertain(self) -> None:
        nested = self.project_root / "nested"
        nested.mkdir()
        (nested / "delete.txt").write_text("gone", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "nested" / "delete.txt").unlink()
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["nested/delete.txt"]
        )
        nested.rmdir()

        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertIsNone(recovery["temporary_files"]["nested/delete.txt"])
        self.assertEqual(recovery["paths_uncertain"], ["nested/delete.txt"])
        self.assertEqual(recovery["paths_applied"], [])
        self.assertTrue(recovery["manual_recovery_required"])

        with self.assertRaises(AppError) as caught:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(caught.exception.code, "workspace_recovery_uncertain_paths")

        result = self.workspaces.finalize_recovery(
            self.project.id, str(self.run["id"]), acknowledge_uncertain=["nested/delete.txt"]
        )
        self.assertEqual(result["status"], "finalized")
        self.assertEqual(result["paths_acknowledged_uncertain"], ["nested/delete.txt"])

    def test_hardlinked_and_symlinked_recovery_files_rejected_safely(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_path = self.workspaces.workspace_root / self.project.id / str(self.run["id"])
        backup_path = next(run_path.glob("apply-backup-*.bin"))
        outside = self.root / "outside-target.bin"
        outside.write_text("old", encoding="utf-8")

        # Hardlinked backup file -> unreadable, requires explicit backup-loss acknowledgment.
        hardlink_backup = run_path / "extra-link.bin"
        os.link(backup_path, hardlink_backup)
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["backups"]["file.txt"]["status"], "unreadable")
        self.assertEqual(recovery["paths_backup_issues"], ["file.txt"])
        with self.assertRaises(AppError) as hard_err:
            self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(hard_err.exception.code, "workspace_recovery_backup_loss")
        hardlink_backup.unlink()

        # Symlinked backup file -> unreadable, requires explicit backup-loss acknowledgment.
        backup_bytes = backup_path.read_bytes()
        backup_path.unlink()
        backup_path.symlink_to(outside)
        recovery = self.workspaces.inspect_recovery(self.project.id, str(self.run["id"]))
        self.assertEqual(recovery["backups"]["file.txt"]["status"], "unreadable")
        backup_path.unlink()
        backup_path.write_bytes(backup_bytes)

        # Hardlinked journal file -> rejected by both inspect and finalize.
        journal_path = run_path / "apply-journal.json"
        journal_link = run_path / "journal-link.json"
        os.link(journal_path, journal_link)
        for op in (self.workspaces.inspect_recovery, self.workspaces.finalize_recovery):
            with self.assertRaises(AppError) as j_err:
                op(self.project.id, str(self.run["id"]))
            self.assertEqual(j_err.exception.code, "workspace_journal_invalid")
        journal_link.unlink()

        # Symlinked journal file -> rejected by both inspect and finalize.
        journal_copy = self.root / "journal-outside.json"
        journal_copy.write_bytes(journal_path.read_bytes())
        journal_path.unlink()
        journal_path.symlink_to(journal_copy)
        for op in (self.workspaces.inspect_recovery, self.workspaces.finalize_recovery):
            with self.assertRaises(AppError) as s_err:
                op(self.project.id, str(self.run["id"]))
            self.assertEqual(s_err.exception.code, "workspace_journal_invalid")

    def test_file_exists_at_oserror_produces_controlled_app_error(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        real_stat = os.stat
        def fail_journal_stat(path, *args, **kwargs):
            if path == "apply-journal.json":
                raise OSError(errno.EIO, "simulated stat error")
            return real_stat(path, *args, **kwargs)

        with patch("os.stat", side_effect=fail_journal_stat):
            with self.assertRaises(AppError) as caught:
                self.workspaces.finalize_recovery(self.project.id, str(self.run["id"]))
            self.assertEqual(caught.exception.code, "workspace_storage_unavailable")

    def test_concurrent_finalize_calls_serialize_without_journal_resurrection(self) -> None:
        for iteration in range(3):
            iter_root = self.root / f"conc-proj-{iteration}"
            iter_root.mkdir()
            (iter_root / "file.txt").write_text(f"v{iteration}", encoding="utf-8")
            preview = self.projects.preview(str(iter_root))
            iter_project = self.projects.add(
                str(iter_root), str(preview["canonical_path"]), True
            )
            task, _ = self.tasks.create_task(
                iter_project.id, f"conc-fin-{iteration}", "Concurrent", "Test"
            )
            run = self.tasks.create_run(str(task["id"]))
            run_id = str(run["id"])
            svc = WorkspaceService(self.projects, self.tasks, self.data_dir)
            content = Path(svc.create_workspace(iter_project.id, run_id)["workspace_path"])
            (content / "file.txt").write_text(f"next{iteration}", encoding="utf-8")
            review = svc.review_changes(iter_project.id, run_id)
            svc.apply_changes(iter_project.id, run_id, review["review_id"], ["file.txt"])

            barrier = threading.Barrier(2)
            outcomes: list[object] = []
            lock = threading.Lock()

            def run_finalize() -> None:
                worker = WorkspaceService(self.projects, self.tasks, self.data_dir)
                barrier.wait(timeout=5)
                try:
                    res: object = worker.finalize_recovery(iter_project.id, run_id)["status"]
                except AppError as exc:
                    res = exc.code
                with lock:
                    outcomes.append(res)

            threads = [threading.Thread(target=run_finalize) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
            self.assertEqual(sorted(outcomes), ["finalized", "no_recovery_data"])
            run_path = self.workspaces.workspace_root / iter_project.id / run_id
            self.assertFalse((run_path / "apply-journal.json").exists())
            svc.discard_workspace(iter_project.id, run_id)

    def test_concurrent_finalize_and_discard_serialize_cleanly(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_id = str(self.run["id"])
        run_path = self.workspaces.workspace_root / self.project.id / run_id
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}
        lock = threading.Lock()

        def call_finalize() -> None:
            worker = WorkspaceService(self.projects, self.tasks, self.data_dir)
            barrier.wait(timeout=5)
            res: object = worker.finalize_recovery(self.project.id, run_id)["status"]
            with lock:
                results["finalize"] = res

        def call_discard() -> None:
            worker = WorkspaceService(self.projects, self.tasks, self.data_dir)
            barrier.wait(timeout=5)
            try:
                res: object = worker.discard_workspace(self.project.id, run_id)["status"]
            except AppError as exc:
                res = exc.code
            with lock:
                results["discard"] = res

        t1 = threading.Thread(target=call_finalize)
        t2 = threading.Thread(target=call_discard)
        t1.start(); t2.start()
        t1.join(timeout=5); t2.join(timeout=5)

        self.assertEqual(results["finalize"], "finalized")
        self.assertIn(results["discard"], ("discarded", "workspace_recovery_required"))
        self.assertFalse((run_path / "apply-journal.json").exists())
        if results["discard"] == "workspace_recovery_required":
            self.assertEqual(
                self.workspaces.discard_workspace(self.project.id, run_id)["status"],
                "discarded",
            )
        self.assertFalse(run_path.exists())

    def test_concurrent_finalize_and_subsequent_apply_do_not_clobber(self) -> None:
        (self.project_root / "a.txt").write_text("a0", encoding="utf-8")
        (self.project_root / "b.txt").write_text("b0", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "a.txt").write_text("a1", encoding="utf-8")
        (content / "b.txt").write_text("b1", encoding="utf-8")
        review1 = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review1["review_id"], ["a.txt"]
        )
        run_id = str(self.run["id"])
        # Build a second review before concurrent finalize + apply race.
        review2 = self.workspaces.review_changes(self.project.id, run_id)
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}
        lock = threading.Lock()

        def call_finalize() -> None:
            barrier.wait(timeout=5)
            res = self.workspaces.finalize_recovery(self.project.id, run_id)["status"]
            with lock:
                results["finalize"] = res

        def call_apply() -> None:
            barrier.wait(timeout=5)
            try:
                res: object = self.workspaces.apply_changes(
                    self.project.id, run_id, review2["review_id"], ["b.txt"]
                )["state"]
            except AppError as exc:
                res = exc.code
            with lock:
                results["apply"] = res

        t1 = threading.Thread(target=call_finalize)
        t2 = threading.Thread(target=call_apply)
        t1.start(); t2.start()
        t1.join(timeout=5); t2.join(timeout=5)

        self.assertEqual(results["finalize"], "finalized")
        self.assertIn(results["apply"], ("completed", "workspace_apply_already_started"))
        if results["apply"] == "completed":
            recovery = self.workspaces.inspect_recovery(self.project.id, run_id)
            self.assertEqual(recovery["state"], "completed")
            self.assertEqual(recovery["paths_applied"], ["b.txt"])
            self.workspaces.finalize_recovery(self.project.id, run_id)

    def test_cross_process_lock_blocks_and_survives_discard(self) -> None:
        (self.project_root / "file.txt").write_text("old", encoding="utf-8")
        content = Path(self.create()["workspace_path"])
        (content / "file.txt").write_text("new", encoding="utf-8")
        review = self.workspaces.review_changes(self.project.id, str(self.run["id"]))
        self.workspaces.apply_changes(
            self.project.id, str(self.run["id"]), review["review_id"], ["file.txt"]
        )
        run_id = str(self.run["id"])
        run_path = self.workspaces.workspace_root / self.project.id / run_id
        lock_file = self.workspaces.workspace_root / ".locks" / f"{self.project.id}-{run_id}.lock"
        self.assertTrue(lock_file.exists())

        # Child process acquires exclusive workspace lock, signals via stdout, waits for stdin EOF.
        script = "\n".join([
            "import sys",
            "from pathlib import Path",
            "from ai_platform.db import Database",
            "from ai_platform.events import EventHub, EventStore",
            "from ai_platform.projects import ProjectStore",
            "from ai_platform.tasks import TaskStore",
            "from ai_platform.workspaces import WorkspaceService",
            "db = Database(Path(sys.argv[1]) / 'platform.sqlite3')",
            "events = EventStore(db)",
            "hub = EventHub(events, max_clients=2, heartbeat_seconds=0.05)",
            "try:",
            "    svc = WorkspaceService(ProjectStore(db), TaskStore(db, events, hub), Path(sys.argv[1]))",
            "    with svc._workspace_lock(sys.argv[2], sys.argv[3]):",
            "        print('LOCKED', flush=True)",
            "        sys.stdin.read()",
            "finally:",
            "    hub.close()",
        ])
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(self.data_dir), self.project.id, run_id],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=env,
        )
        try:
            ready_line = proc.stdout.readline().strip()
            err_output = proc.stderr.read() if not ready_line else ""
            self.assertEqual(ready_line, "LOCKED", err_output)
            # Non-blocking flock on the same lock file must fail while child holds it.
            fd = os.open(lock_file, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)

            # Release child lock via stdin EOF and verify finalize + discard complete cleanly.
            proc.stdin.close()
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()

        self.workspaces.finalize_recovery(self.project.id, run_id)
        self.workspaces.discard_workspace(self.project.id, run_id)
        self.assertFalse(run_path.exists())
        # Lock file remains outside the deleted run directory so concurrent discards stay serialized.
        self.assertTrue(lock_file.exists())
        with self.assertRaises(AppError) as missing:
            self.workspaces.discard_workspace(self.project.id, run_id)
        self.assertEqual(missing.exception.code, "workspace_not_found")

    # --- M2.4B: Lock directory regression tests ---

    def test_lock_directory_permission_denied_during_mkdir(self) -> None:
        """mkdir permission error must not cause infinite retry."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            # Simulate EACCES from mkdir
            real_mkdir = os.mkdir

            def fail_with_eacces(*args, **kwargs):
                if args and args[0] == ".locks":
                    raise OSError(errno.EACCES, "Permission denied")
                return real_mkdir(*args, **kwargs)

            with patch("os.mkdir", side_effect=fail_with_eacces):
                with self.assertRaises(AppError) as caught:
                    self.workspaces._open_locks_directory(root_fd)
            self.assertEqual(caught.exception.code, "workspace_storage_unavailable")
        finally:
            os.close(root_fd)

    def test_lock_directory_readonly_filesystem_error(self) -> None:
        """Non-retryable OSError (e.g., EROFS) must be converted to AppError."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            real_mkdir = os.mkdir

            def fail_with_erofs(*args, **kwargs):
                if args and args[0] == ".locks":
                    raise OSError(errno.EROFS, "Read-only file system")
                return real_mkdir(*args, **kwargs)

            with patch("os.mkdir", side_effect=fail_with_erofs):
                with self.assertRaises(AppError) as caught:
                    self.workspaces._open_locks_directory(root_fd)
            self.assertEqual(caught.exception.code, "workspace_storage_unavailable")
        finally:
            os.close(root_fd)

    def test_lock_directory_concurrent_creation_race(self) -> None:
        """Concurrent creation of .locks by another process must succeed."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            call_count = {"mkdir": 0}
            real_mkdir = os.mkdir

            def mkdir_once(*args, **kwargs):
                if args and args[0] == ".locks":
                    call_count["mkdir"] += 1
                    if call_count["mkdir"] == 1:
                        raise FileExistsError("concurrent creation")
                return real_mkdir(*args, **kwargs)

            with patch("os.mkdir", side_effect=mkdir_once):
                locks_fd = self.workspaces._open_locks_directory(root_fd)
                self.assertIsInstance(locks_fd, int)
                os.close(locks_fd)
        finally:
            os.close(root_fd)

    def test_lock_directory_symlink_replacement_rejected(self) -> None:
        """Symlink replacing .locks must be rejected (not followed)."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            # Create a symlink .locks pointing outside the workspace root.
            outside = self.root / "outside-locks"
            outside.mkdir()
            os.symlink(outside, ".locks", dir_fd=root_fd)
            with self.assertRaises(AppError) as caught:
                self.workspaces._open_locks_directory(root_fd)
            self.assertEqual(caught.exception.code, "workspace_path_unsafe")
        finally:
            os.close(root_fd)

    def test_lock_directory_fchmod_failure(self) -> None:
        """fchmod failure must close the fd and raise AppError."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            # Create the directory with incorrect permissions (0777) so fchmod is attempted
            os.mkdir(".locks", 0o777, dir_fd=root_fd)

            # Track the fd that gets opened
            opened_fds = []
            real_open = os.open

            def track_open(*args, **kwargs):
                fd = real_open(*args, **kwargs)
                if args and args[0] == ".locks" and "dir_fd" in kwargs:
                    opened_fds.append(fd)
                return fd

            # Simulate fchmod failure
            real_fchmod = os.fchmod

            def fail_fchmod(*args, **kwargs):
                if args and args[0] >= 0:
                    raise OSError(errno.EPERM, "Operation not permitted")
                return real_fchmod(*args, **kwargs)

            with patch("os.open", side_effect=track_open), \
                 patch("os.fchmod", side_effect=fail_fchmod):
                with self.assertRaises(AppError) as caught:
                    self.workspaces._open_locks_directory(root_fd)
            self.assertEqual(caught.exception.code, "workspace_storage_unavailable")

            # Verify the opened fd was closed
            self.assertEqual(len(opened_fds), 1)
            fd = opened_fds[0]
            with self.assertRaises(OSError) as ctx:
                os.fstat(fd)
            self.assertEqual(ctx.exception.errno, errno.EBADF)
        finally:
            os.close(root_fd)

    def test_lock_directory_owner_permissions_missing(self) -> None:
        """Directory with mode 0500 (missing owner write) must be fixed to 0700 or rejected."""
        root_fd = self.workspaces._open_workspace_root(create=True)
        try:
            # Create directory with mode 0500 (owner read+execute, no write)
            os.mkdir(".locks", 0o500, dir_fd=root_fd)

            # Should fix permissions to 0700
            locks_fd = self.workspaces._open_locks_directory(root_fd)
            self.assertIsInstance(locks_fd, int)

            # Verify the mode is now 0700
            info = os.fstat(locks_fd)
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            os.close(locks_fd)
        finally:
            os.close(root_fd)


if __name__ == "__main__":
    unittest.main()
