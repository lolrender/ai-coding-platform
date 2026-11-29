from __future__ import annotations

import json
import os
import secrets
import shutil
from dataclasses import replace
import subprocess
import unittest
from unittest.mock import patch
from pathlib import Path

from ai_platform.checkpoint_restore import CheckpointRestoreService
from tests import ServerHarness


class CheckpointRestoreApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = ServerHarness()
        self.harness.login()
        self.root = Path(self.harness.temp_dir.name) / "restore-project"
        self.root.mkdir(mode=0o700)
        self.env = os.environ.copy()
        self.env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        })
        self.git("init", "--quiet")
        self.git("config", "user.name", "Restore Test")
        self.git("config", "user.email", "restore-test@localhost")
        (self.root / "tracked.txt").write_bytes(b"base tracked\n")
        (self.root / "gone.txt").write_bytes(b"base deletion\n")
        self.git("add", "--", "tracked.txt", "gone.txt")
        self.git("commit", "--quiet", "-m", "restore base")
        self.head_before = self.git("rev-parse", "HEAD").decode().strip()
        self.branch_before = self.git("symbolic-ref", "HEAD").decode().strip()
        self.index_before = self.git("ls-files", "--stage", "-z")
        (self.root / "tracked.txt").write_bytes(b"checkpoint version\n")
        (self.root / "gone.txt").unlink()
        (self.root / "new.txt").write_bytes(b"checkpoint addition\n")
        self.project = self.harness.register(str(self.root))
        created = self.harness.request("POST", self.collection_url, body={})
        if created.status != 201:
            raise AssertionError(f"Checkpoint create failed: {created.status} {created.text}")
        self.checkpoint = created.json()
        self.preview_url = self.collection_url + "/" + self.checkpoint["id"] + "/restore-preview"
        self.restore_url = self.collection_url + "/" + self.checkpoint["id"] + "/restore"

    def tearDown(self) -> None:
        self.harness.close()

    def git(self, *args: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.root), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed: {result.stderr.decode('utf-8', 'replace')}"
            )
        return result.stdout

    @property
    def collection_url(self) -> str:
        return f"/api/projects/{self.project['id']}/checkpoints"

    def reset_worktree_to_base(self) -> None:
        (self.root / "tracked.txt").write_bytes(b"base tracked\n")
        (self.root / "gone.txt").write_bytes(b"base deletion\n")
        (self.root / "new.txt").unlink(missing_ok=True)

    def preview(self, paths: list[str], conflicts: list[str] | None = None):
        return self.harness.request(
            "POST", self.preview_url,
            body={"selected_paths": paths, "overwrite_conflicts": conflicts or []},
        )

    def execute(self, preview, conflicts: list[str] | None = None):
        return self.harness.request(
            "POST", self.restore_url,
            body={
                "preview_token": preview["preview_token"],
                "confirm": True,
                "overwrite_conflicts": conflicts or [],
            },
            timeout=30.0,
        )

    def test_empty_selection_discovers_the_complete_delta(self) -> None:
        preview = self.preview([])
        self.assertEqual(preview.status, 200, preview.text)
        self.assertEqual(
            {row["path"] for row in preview.json()["paths"]},
            {"tracked.txt", "new.txt", "gone.txt"},
        )

    def test_restore_add_modify_delete_preserves_head_branch_and_index(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt", "new.txt", "gone.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.assertEqual(
            {item["status"] for item in preview.json()["paths"]},
            {"clean"},
        )
        self.assertTrue(preview.json()["index_preserved"])
        self.assertTrue(preview.json()["head_preserved"])
        effects = {row["path"]: row.get("index_effect") for row in preview.json()["paths"]}
        self.assertIn("unstaged working-tree change", effects["tracked.txt"])
        self.assertIn("remain untracked", effects["new.txt"])
        self.assertIn("unstaged deletion", effects["gone.txt"])

        result = self.execute(preview.json())
        self.assertEqual(result.status, 200, result.text)
        payload = result.json()
        self.assertEqual(payload["status"], "completed")
        self.assertTrue(payload["pre_restore_checkpoint_id"])
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"checkpoint version\n")
        self.assertEqual((self.root / "new.txt").read_bytes(), b"checkpoint addition\n")
        self.assertFalse((self.root / "gone.txt").exists())
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.head_before)
        self.assertEqual(self.git("symbolic-ref", "HEAD").decode().strip(), self.branch_before)
        self.assertEqual(self.git("ls-files", "--stage", "-z"), self.index_before)
        self.assertEqual(len(self.harness.request("GET", self.collection_url).json()["checkpoints"]), 2)

    def test_partial_failure_keeps_pre_restore_checkpoint(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["gone.txt", "new.txt", "tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        service = self.harness.server.checkpoint_restore
        real_apply = service._apply_one
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_apply(*args, **kwargs)
            raise OSError("simulated restore failure")

        with patch.object(service, "_apply_one", side_effect=fail_second):
            result = self.execute(preview.json())

        self.assertEqual(result.status, 200, result.text)
        payload = result.json()
        self.assertEqual(payload["status"], "partial_failure")
        self.assertTrue(payload["pre_restore_checkpoint_id"])
        recovery = self.harness.server.checkpoints.get(
            self.project["id"], payload["pre_restore_checkpoint_id"]
        )
        self.assertEqual(recovery["status"], "complete")
        self.assertEqual(
            self.git("show", f"{recovery['checkpoint_commit_sha']}:gone.txt"),
            b"base deletion\n",
        )
        self.assertFalse((self.root / "gone.txt").exists())
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")
        self.assertEqual(self.git("ls-files", "--stage", "-z"), self.index_before)
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.head_before)

    def test_unstaged_conflict_requires_per_path_approval(self) -> None:
        (self.root / "tracked.txt").write_bytes(b"local divergent edit\n")
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        path = preview.json()["paths"][0]
        self.assertEqual(path["status"], "conflict")
        self.assertIn("unstaged", path["conflict_reasons"])

        skipped = self.execute(preview.json())
        self.assertEqual(skipped.status, 200, skipped.text)
        self.assertEqual(skipped.json()["status"], "completed_with_skips")
        self.assertEqual(skipped.json()["paths"][0]["status"], "skipped_conflict")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"local divergent edit\n")

        approved = self.preview(["tracked.txt"], ["tracked.txt"])
        self.assertEqual(approved.status, 200, approved.text)
        restored = self.execute(approved.json(), ["tracked.txt"])
        self.assertEqual(restored.status, 200, restored.text)
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"checkpoint version\n")

    def test_already_restored_worktree_does_not_need_conflict_approval(self) -> None:
        (self.root / "tracked.txt").write_bytes(b"staged local edit\n")
        self.git("add", "--", "tracked.txt")
        (self.root / "tracked.txt").write_bytes(b"checkpoint version\n")

        preview = self.preview(["tracked.txt"])

        self.assertEqual(preview.status, 200, preview.text)
        row = preview.json()["paths"][0]
        self.assertEqual(row["status"], "already_target")
        self.assertFalse(row["conflict"])
        self.assertTrue(row["index_effect"])
        result = self.execute(preview.json())
        self.assertEqual(result.status, 200, result.text)
        self.assertEqual(result.json()["status"], "completed")
        self.assertIsNone(result.json()["pre_restore_checkpoint_id"])
        self.assertEqual(result.json()["paths"][0]["status"], "already_target")

    def test_staged_conflict_requires_approval_and_index_is_never_changed(self) -> None:
        (self.root / "tracked.txt").write_bytes(b"staged local edit\n")
        self.git("add", "--", "tracked.txt")
        staged_index = self.git("ls-files", "--stage", "-z")
        preview = self.preview(["tracked.txt"], ["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.assertIn("staged", preview.json()["paths"][0]["conflict_reasons"])
        self.assertTrue(preview.json()["paths"][0]["index_effect"])

        restored = self.execute(preview.json(), ["tracked.txt"])
        self.assertEqual(restored.status, 200, restored.text)
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"checkpoint version\n")
        self.assertEqual(self.git("ls-files", "--stage", "-z"), staged_index)
        self.assertNotEqual(staged_index, self.index_before)

    def test_preview_becomes_stale_when_an_affected_file_changes(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        (self.root / "tracked.txt").write_bytes(b"changed after preview\n")

        result = self.execute(preview.json())
        self.assertEqual(result.status, 409)
        self.assertEqual(result.json()["error"]["code"], "restore_preview_stale")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"changed after preview\n")
        self.assertEqual(len(self.harness.request("GET", self.collection_url).json()["checkpoints"]), 1)

    def test_untracked_collision_requires_per_path_approval(self) -> None:
        (self.root / "new.txt").unlink()
        (self.root / "new.txt").write_bytes(b"untracked local collision\n")
        preview = self.preview(["new.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        row = preview.json()["paths"][0]
        self.assertEqual(row["status"], "conflict")
        self.assertIn("untracked_collision", row["conflict_reasons"])

        approved = self.preview(["new.txt"], ["new.txt"])
        self.assertEqual(approved.status, 200, approved.text)
        restored = self.execute(approved.json(), ["new.txt"])
        self.assertEqual(restored.status, 200, restored.text)
        self.assertEqual((self.root / "new.txt").read_bytes(), b"checkpoint addition\n")

    def test_head_change_invalidates_preview(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.git("commit", "--allow-empty", "--quiet", "-m", "advance HEAD after preview")

        stale = self.execute(preview.json())
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.json()["error"]["code"], "restore_preview_stale")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")

    def test_branch_change_invalidates_preview(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.git("checkout", "--quiet", "-b", "branch-after-preview")

        stale = self.execute(preview.json())
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.json()["error"]["code"], "restore_preview_stale")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")

    def test_index_change_invalidates_preview(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        (self.root / "tracked.txt").write_bytes(b"staged after preview\n")
        self.git("add", "--", "tracked.txt")

        stale = self.execute(preview.json())
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.json()["error"]["code"], "restore_preview_stale")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"staged after preview\n")

    def test_incomplete_pre_restore_checkpoint_refuses_all_writes(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        outside = Path(self.harness.temp_dir.name) / "outside"
        outside.write_text("outside", encoding="utf-8")
        (self.root / "new-unsupported-link").symlink_to(outside)

        refused = self.execute(preview.json())
        self.assertEqual(refused.status, 409)
        self.assertEqual(refused.json()["error"]["code"], "restore_recovery_checkpoint_incomplete")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")
        self.assertTrue((self.root / "new-unsupported-link").is_symlink())

    def test_checkpoint_ref_change_invalidates_preview(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        checkpoint = self.harness.server.checkpoints.get(self.project["id"], self.checkpoint["id"])
        self.git("update-ref", "-d", checkpoint["ref_name"])

        stale = self.execute(preview.json())

        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.json()["error"]["code"], "checkpoint_ref_mismatch")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")
        self.assertEqual(len(self.harness.request("GET", self.collection_url).json()["checkpoints"]), 1)

    def test_preview_payload_is_bound_to_one_time_token(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        with self.harness.server.database.connect() as connection:
            row = connection.execute(
                "SELECT id, payload_json FROM checkpoint_restore_previews WHERE id = ?",
                (preview.json()["preview_id"],),
            ).fetchone()
            payload = json.loads(row["payload_json"])
            payload["selected_paths"] = ["new.txt"]
            connection.execute(
                "UPDATE checkpoint_restore_previews SET payload_json = ? WHERE id = ?",
                (json.dumps(payload), row["id"]),
            )

        rejected = self.execute(preview.json())
        self.assertEqual(rejected.status, 409)
        self.assertEqual(rejected.json()["error"]["code"], "restore_preview_corrupt")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")
        self.assertEqual(len(self.harness.request("GET", self.collection_url).json()["checkpoints"]), 1)

    def test_preview_token_is_one_time(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        first = self.execute(preview.json())
        self.assertEqual(first.status, 200, first.text)
        replay = self.execute(preview.json())
        self.assertEqual(replay.status, 409)
        self.assertEqual(replay.json()["error"]["code"], "restore_preview_used")

    def test_pending_preview_ledger_is_bounded_per_project(self) -> None:
        self.reset_worktree_to_base()
        service = self.harness.server.checkpoint_restore
        service.config = replace(service.config, restore_max_pending_previews_per_project=1)
        first = self.preview(["tracked.txt"])
        self.assertEqual(first.status, 200, first.text)
        second = self.preview(["new.txt"])
        self.assertEqual(second.status, 429, second.text)
        self.assertEqual(second.json()["error"]["code"], "restore_preview_project_limit")

    def test_expired_preview_is_rejected(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        with self.harness.server.database.connect() as connection:
            row = connection.execute(
                "SELECT expires_at FROM checkpoint_restore_previews WHERE id = ?",
                (preview.json()["preview_id"],),
            ).fetchone()
        with patch("ai_platform.checkpoint_restore.time.time", return_value=row["expires_at"] + 1):
            expired = self.execute(preview.json())
        self.assertEqual(expired.status, 409)
        self.assertEqual(expired.json()["error"]["code"], "restore_preview_expired")

    def test_oversized_diff_refuses_preview_without_truncation(self) -> None:
        self.reset_worktree_to_base()
        (self.root / "tracked.txt").write_text("".join(f"line {index}\n" for index in range(100)), encoding="utf-8")
        service = self.harness.server.checkpoint_restore
        service.config = replace(service.config, max_diff_bytes=64)

        response = self.preview(["tracked.txt"])

        self.assertEqual(response.status, 413, response.text)
        self.assertEqual(response.json()["error"]["code"], "restore_preview_too_large")
        with self.harness.server.database.connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM checkpoint_restore_previews WHERE project_id = ?",
                (self.project["id"],),
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_oversized_current_file_is_marked_not_restorable(self) -> None:
        (self.root / "large.txt").write_bytes(b"old")
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        self.harness.server.checkpoint_restore.config = replace(
            self.harness.server.checkpoint_restore.config,
            restore_max_file_bytes=4,
        )
        (self.root / "large.txt").write_bytes(b"newer")
        url = self.collection_url + "/" + created.json()["id"] + "/restore-preview"
        response = self.harness.request(
            "POST", url,
            body={"selected_paths": ["large.txt"], "overwrite_conflicts": []},
        )
        self.assertEqual(response.status, 200, response.text)
        self.assertEqual(response.json()["paths"][0]["status"], "not_restorable")
        self.assertEqual(response.json()["paths"][0]["reason"], "file_too_large")

    def test_total_current_file_inspection_limit_is_enforced(self) -> None:
        (self.root / "first.txt").write_bytes(b"old")
        (self.root / "second.txt").write_bytes(b"old")
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        self.harness.server.checkpoint_restore.config = replace(
            self.harness.server.checkpoint_restore.config,
            restore_max_total_bytes=4,
        )
        (self.root / "first.txt").write_bytes(b"new")
        (self.root / "second.txt").write_bytes(b"new")
        url = self.collection_url + "/" + created.json()["id"] + "/restore-preview"
        response = self.harness.request(
            "POST", url,
            body={"selected_paths": ["first.txt", "second.txt"], "overwrite_conflicts": []},
        )
        self.assertEqual(response.status, 413)
        self.assertEqual(response.json()["error"]["code"], "restore_selection_too_large")

    def test_incomplete_checkpoint_cannot_be_previewed(self) -> None:
        (self.root / "tracked.txt").unlink()
        (self.root / "tracked.txt").symlink_to(self.root / "gone.txt")
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        self.assertEqual(created.json()["status"], "incomplete")
        url = self.collection_url + "/" + created.json()["id"] + "/restore-preview"
        response = self.harness.request(
            "POST", url,
            body={"selected_paths": ["tracked.txt"], "overwrite_conflicts": []},
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(response.json()["error"]["code"], "restore_checkpoint_incomplete")

    def test_unmerged_index_blocks_preview(self) -> None:
        base_oid = self.git("rev-parse", "HEAD:tracked.txt").decode().strip()
        self.assertTrue(base_oid)
        conflict_content = self.root / "conflict-content"
        conflict_content.write_bytes(b"unmerged alternative\n")
        alternative_oid = self.git("hash-object", "-w", "--", "conflict-content").decode().strip()
        records = (
            f"100644 {base_oid} 1\ttracked.txt\0"
            f"100644 {alternative_oid} 2\ttracked.txt\0"
            f"100644 {base_oid} 3\ttracked.txt\0"
        ).encode()
        result = subprocess.run(
            ["git", "-C", str(self.root), "update-index", "-z", "--index-info"],
            input=records,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        response = self.preview(["tracked.txt"])
        self.assertEqual(response.status, 409)
        self.assertEqual(response.json()["error"]["code"], "restore_unmerged_index")

    def test_preview_and_restore_mutations_require_origin_auth_and_csrf(self) -> None:
        self.reset_worktree_to_base()
        cases = [
            {"cookie": False},
            {"origin": None},
            {"csrf": False},
        ]
        for options in cases:
            with self.subTest(options=options):
                response = self.harness.request(
                    "POST", self.preview_url,
                    body={"selected_paths": ["tracked.txt"], "overwrite_conflicts": []},
                    **options,
                )
                self.assertIn(response.status, (401, 403))

    def test_restore_recreates_missing_parent_directories(self) -> None:
        nested = self.root / "nested" / "deep"
        nested.mkdir(parents=True)
        target = nested / "restored.txt"
        sibling = nested / "sibling.txt"
        target.write_bytes(b"nested checkpoint content\n")
        sibling.write_bytes(b"second nested file\n")
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        checkpoint_id = created.json()["id"]
        target.unlink()
        sibling.unlink()
        nested.rmdir()
        nested.parent.rmdir()

        preview_url = self.collection_url + "/" + checkpoint_id + "/restore-preview"
        restore_url = self.collection_url + "/" + checkpoint_id + "/restore"
        preview = self.harness.request(
            "POST", preview_url,
            body={"selected_paths": ["nested/deep/restored.txt", "nested/deep/sibling.txt"], "overwrite_conflicts": []},
        )
        self.assertEqual(preview.status, 200, preview.text)
        self.assertEqual({row["status"] for row in preview.json()["paths"]}, {"clean"})
        restored = self.harness.request(
            "POST", restore_url,
            body={
                "preview_token": preview.json()["preview_token"],
                "confirm": True,
                "overwrite_conflicts": [],
            },
            timeout=30.0,
        )
        self.assertEqual(restored.status, 200, restored.text)
        self.assertEqual(restored.json()["status"], "completed")
        self.assertEqual(target.read_bytes(), b"nested checkpoint content\n")
        self.assertEqual(sibling.read_bytes(), b"second nested file\n")

    def test_unexpected_post_write_failure_exposes_recovery_checkpoint(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        service = self.harness.server.checkpoint_restore
        real_state = service._repository_state
        calls = 0

        def fail_after_restore(root, object_format):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated repository verification failure")
            return real_state(root, object_format)

        with patch.object(service, "_repository_state", side_effect=fail_after_restore):
            response = self.execute(preview.json())

        self.assertEqual(response.status, 500, response.text)
        error = response.json()["error"]
        self.assertEqual(error["code"], "restore_recovery_required")
        recovery_id = error["details"]["pre_restore_checkpoint_id"]
        self.assertTrue(recovery_id)
        recovery = self.harness.server.checkpoints.get(self.project["id"], recovery_id)
        self.assertEqual(recovery["status"], "complete")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"checkpoint version\n")

    def test_cleanup_does_not_remove_replaced_parent_directory(self) -> None:
        original = self.root / "temporary-parent"
        original.mkdir()
        identity = original.stat()
        original.rename(self.root / "original-parent-kept-alive")
        replacement = self.root / "temporary-parent"
        replacement.mkdir()
        parent_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        self.harness.server.checkpoint_restore._cleanup_created_directories(
            [(parent_fd, "temporary-parent", identity.st_dev, identity.st_ino, "temporary-parent")],
            remove=True,
        )
        self.assertTrue(replacement.is_dir())

    def test_failed_temp_write_cleans_restore_temporary_file(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        with patch("ai_platform.checkpoint_restore.os.fsync", side_effect=OSError("simulated fsync failure")):
            result = self.execute(preview.json())
        self.assertEqual(result.status, 200, result.text)
        self.assertEqual(result.json()["status"], "partial_failure")
        self.assertTrue(result.json()["pre_restore_checkpoint_id"])
        self.assertEqual(list(self.root.glob(".ai-platform-restore-*")), [])

    def test_restore_execution_requires_origin_auth_and_csrf(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        cases = [
            {"cookie": False},
            {"origin": None},
            {"csrf": False},
        ]
        for options in cases:
            with self.subTest(options=options):
                response = self.harness.request(
                    "POST", self.restore_url,
                    body={
                        "preview_token": preview.json()["preview_token"],
                        "confirm": True,
                        "overwrite_conflicts": [],
                    },
                    **options,
                )
                self.assertIn(response.status, (401, 403))
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")

    def test_binary_change_is_a_conflict_and_requires_explicit_opt_in(self) -> None:
        (self.root / "tracked.txt").write_bytes(b"base tracked\n")
        (self.root / "new.txt").write_bytes(b"\x00checkpoint binary\xff")
        # Create a checkpoint whose delta contains a binary file.
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        checkpoint_id = created.json()["id"]
        (self.root / "new.txt").unlink()
        url = self.collection_url + "/" + checkpoint_id + "/restore-preview"
        preview = self.harness.request(
            "POST", url,
            body={"selected_paths": ["new.txt"], "overwrite_conflicts": []},
        )
        self.assertEqual(preview.status, 200, preview.text)
        row = preview.json()["paths"][0]
        self.assertTrue(row["binary"])
        self.assertIn("binary", row["conflict_reasons"])
        self.assertEqual(row["status"], "conflict")


    def test_index_flags_are_part_of_the_preview_fingerprint(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.git("update-index", "--assume-unchanged", "--", "tracked.txt")

        response = self.execute(preview.json())

        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "restore_preview_stale")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")

    def test_replaced_project_root_invalidates_preview_even_for_absent_path(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["new.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        moved = self.root.with_name("restore-project-moved")
        self.root.rename(moved)
        shutil.copytree(moved, self.root)

        response = self.execute(preview.json())

        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "restore_project_changed")
        self.assertFalse((self.root / "new.txt").exists())

    def test_recovery_checkpoint_creation_failure_aborts_before_file_writes(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        with patch.object(
            self.harness.server.checkpoints,
            "create",
            side_effect=OSError("simulated checkpoint storage failure"),
        ):
            response = self.execute(preview.json())

        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "restore_recovery_checkpoint_failed")
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")

    def test_ignored_untracked_collision_must_be_covered_by_recovery_checkpoint(self) -> None:
        self.reset_worktree_to_base()
        (self.root / ".gitignore").write_text("new.txt\n", encoding="utf-8")
        (self.root / "new.txt").write_text("local ignored content\n", encoding="utf-8")
        preview = self.preview(["new.txt"], ["new.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        self.assertEqual(preview.json()["paths"][0]["status"], "conflict")

        response = self.execute(preview.json(), ["new.txt"])

        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "restore_recovery_coverage_incomplete")
        self.assertEqual((self.root / "new.txt").read_text(encoding="utf-8"), "local ignored content\n")
        self.assertTrue(response.json()["error"]["details"]["checkpoint_id"])

    def test_restore_stops_before_next_path_if_index_changes_mid_execution(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["gone.txt", "new.txt", "tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        service = self.harness.server.checkpoint_restore
        real_apply = service._apply_one
        calls = 0

        def mutate_index_after_first(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = real_apply(*args, **kwargs)
            if calls == 1:
                self.git("update-index", "--assume-unchanged", "--", "tracked.txt")
            return result

        with patch.object(service, "_apply_one", side_effect=mutate_index_after_first):
            response = self.execute(preview.json())

        self.assertEqual(response.status, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "partial_failure")
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual((self.root / "tracked.txt").read_bytes(), b"base tracked\n")
        self.assertTrue(payload["pre_restore_checkpoint_id"])

    def test_restore_operations_status_requires_auth_but_not_csrf(self) -> None:
        path = f"/api/projects/{self.project['id']}/restore-operations"
        unauthenticated = self.harness.request("GET", path, cookie=False)
        self.assertEqual(unauthenticated.status, 401)
        authenticated = self.harness.request("GET", path, csrf=False, origin=None)
        self.assertEqual(authenticated.status, 200, authenticated.text)

    def test_interrupted_restore_is_recovered_and_exposes_checkpoint(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        preview_id = preview.json()["preview_id"]
        recovery_id = secrets.token_hex(16)
        recovery = self.harness.server.checkpoints.create(
            self.project["id"], checkpoint_id=recovery_id
        )
        self.assertEqual(recovery["status"], "complete")
        with self.harness.server.database.connect() as connection:
            connection.execute(
                """UPDATE checkpoint_restore_previews
                   SET state = 'executing', result_json = ?
                   WHERE id = ?""",
                (json.dumps({
                    "status": "executing",
                    "phase": "applying",
                    "pre_restore_checkpoint_id": recovery_id,
                    "recovery_checkpoint_state": "available",
                    "paths": [{"path": "tracked.txt", "status": "applied"}],
                    "next_path": "new.txt",
                    "files_may_have_changed": True,
                }), preview_id),
            )

        CheckpointRestoreService(
            self.harness.server.projects,
            self.harness.server.database,
            self.harness.config,
            self.harness.server.checkpoints,
        )
        response = self.harness.request(
            "GET", f"/api/projects/{self.project['id']}/restore-operations"
        )

        self.assertEqual(response.status, 200, response.text)
        operations = response.json()["operations"]
        self.assertEqual(len(operations), 1)
        self.assertEqual(operations[0]["state"], "failed")
        self.assertEqual(operations[0]["result"]["status"], "interrupted")
        self.assertTrue(operations[0]["recovery_checkpoint_available"])
        self.assertEqual(
            operations[0]["result"]["pre_restore_checkpoint_id"], recovery_id
        )

    def test_partial_failure_persists_recovery_operation_for_ui(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["gone.txt", "new.txt", "tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        preview_id = preview.json()["preview_id"]
        service = self.harness.server.checkpoint_restore
        real_apply = service._apply_one
        calls = 0

        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_apply(*args, **kwargs)
            raise OSError("simulated restore failure")

        with patch.object(service, "_apply_one", side_effect=fail_second):
            result = self.execute(preview.json())
        self.assertEqual(result.status, 200, result.text)
        operations = self.harness.request(
            "GET", f"/api/projects/{self.project['id']}/restore-operations"
        ).json()["operations"]
        self.assertTrue(operations)
        self.assertEqual(
            operations[0]["result"]["pre_restore_checkpoint_id"],
            result.json()["pre_restore_checkpoint_id"],
        )
        self.assertTrue(operations[0]["recovery_checkpoint_available"])
        with self.harness.server.database.connect() as connection:
            connection.execute(
                "UPDATE checkpoint_restore_previews SET expires_at = 0 WHERE id = ?",
                (preview_id,),
            )
        # Creating another preview runs the ledger cleanup. The unresolved
        # recovery record must survive even after its one-time token expires.
        next_preview = self.preview(["tracked.txt"])
        self.assertEqual(next_preview.status, 200, next_preview.text)
        retained = self.harness.request(
            "GET", f"/api/projects/{self.project['id']}/restore-operations"
        ).json()["operations"]
        self.assertTrue(any(row["preview_id"] == preview_id for row in retained))


    def test_project_root_replacement_during_last_write_requires_recovery(self) -> None:
        self.reset_worktree_to_base()
        preview = self.preview(["tracked.txt"])
        self.assertEqual(preview.status, 200, preview.text)
        service = self.harness.server.checkpoint_restore
        real_apply = service._apply_one

        def replace_root_after_write(*args, **kwargs):
            result = real_apply(*args, **kwargs)
            moved = self.root.with_name("restore-project-after-write")
            self.root.rename(moved)
            shutil.copytree(moved, self.root)
            return result

        with patch.object(service, "_apply_one", side_effect=replace_root_after_write):
            response = self.execute(preview.json())

        self.assertEqual(response.status, 500, response.text)
        error = response.json()["error"]
        self.assertEqual(error["code"], "restore_recovery_required")
        recovery_id = error["details"]["pre_restore_checkpoint_id"]
        self.assertTrue(recovery_id)
        self.assertEqual(
            self.harness.server.checkpoints.get(self.project["id"], recovery_id)["status"],
            "complete",
        )
