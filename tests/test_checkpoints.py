from __future__ import annotations

import hashlib
from dataclasses import replace
import json
import os
import subprocess
import unittest
from unittest.mock import patch
from pathlib import Path

from tests import ServerHarness


class CheckpointApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = ServerHarness()
        self.harness.login()
        self.root = Path(self.harness.temp_dir.name) / "project"
        self.root.mkdir(mode=0o700)
        self.env = os.environ.copy()
        self.env.update({
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        })
        self.git("init", "--quiet")
        self.git("config", "user.name", "Checkpoint Test")
        self.git("config", "user.email", "checkpoint-test@localhost")
        (self.root / "tracked.txt").write_text("committed base\n", encoding="utf-8")
        self.git("add", "--", "tracked.txt")
        self.git("commit", "--quiet", "-m", "base")
        self.head_before = self.git("rev-parse", "HEAD").decode("ascii").strip()
        self.branch_before = self.git("symbolic-ref", "HEAD").decode("ascii").strip()
        self.index_before = self.git("ls-files", "--stage", "-z")
        self.git("config", "core.filemode", "true")
        (self.root / ".gitignore").write_text("ignored.tmp\n", encoding="utf-8")
        (self.root / "new.txt").write_text("new workspace content\n", encoding="utf-8")
        (self.root / "ignored.tmp").write_text("must not enter checkpoint\n", encoding="utf-8")
        self.raw_payload = b"\x00raw\xffbytes\r\nwith\nnewlines"
        (self.root / "raw.bin").write_bytes(self.raw_payload)
        os.chmod(self.root / "raw.bin", 0o751)
        self.git_status_before = self.git("status", "--porcelain=v1", "-z")
        self.project = self.harness.register(str(self.root))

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

    def test_create_stores_worktree_snapshot_without_mutating_index_or_head(self) -> None:
        hook_marker = self.root / "reference-hook-ran"
        hook = self.root / ".git" / "hooks" / "reference-transaction"
        hook.write_text(
            "#!/bin/sh\nprintf invoked > '" + str(hook_marker) + "'\n",
            encoding="utf-8",
        )
        os.chmod(hook, 0o700)

        response = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(response.status, 201, response.text)
        checkpoint = response.json()
        self.assertEqual(checkpoint["status"], "complete")
        self.assertFalse(checkpoint["restore_allowed"])
        self.assertEqual(checkpoint["project_id"], self.project["id"])
        self.assertTrue(checkpoint["ref_name"].startswith(
            f"refs/ai-platform/checkpoints/{self.project['id']}/"
        ))

        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), self.head_before)
        self.assertEqual(self.git("symbolic-ref", "HEAD").decode().strip(), self.branch_before)
        self.assertEqual(self.git("ls-files", "--stage", "-z"), self.index_before)
        self.assertEqual(self.git("status", "--porcelain=v1", "-z"), self.git_status_before)
        self.assertFalse(hook_marker.exists(), "checkpoint ref creation must not run repository hooks")

        ref_commit = self.git("rev-parse", "--verify", checkpoint["ref_name"]).decode().strip()
        self.assertEqual(ref_commit, checkpoint["checkpoint_commit_sha"])
        self.assertEqual(
            self.git("show", f"{ref_commit}:tracked.txt"),
            b"committed base\n",
        )
        self.assertEqual(
            self.git("show", f"{ref_commit}:new.txt"),
            b"new workspace content\n",
        )
        self.assertEqual(self.git("show", f"{ref_commit}:raw.bin"), self.raw_payload)
        self.assertTrue(
            self.git("ls-tree", ref_commit, "--", "raw.bin").startswith(b"100755 blob "),
            "executable file mode must be preserved in the checkpoint tree",
        )
        self.assertEqual(
            self.git("show", f"{ref_commit}:.gitignore"),
            b"ignored.tmp\n",
        )
        self.assertNotEqual(
            subprocess.run(
                ["git", "-C", str(self.root), "cat-file", "-e", f"{ref_commit}:ignored.tmp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
            ).returncode,
            0,
        )
        commit_body = self.git("cat-file", "-p", ref_commit).decode("utf-8")
        self.assertIn("author AI Coding Platform <noreply@localhost>", commit_body)
        self.assertIn("committer AI Coding Platform <noreply@localhost>", commit_body)

        listing = self.harness.request("GET", self.collection_url)
        self.assertEqual(listing.status, 200, listing.text)
        self.assertEqual(len(listing.json()["checkpoints"]), 1)
        detail = self.harness.request(
            "GET", self.collection_url + "/" + checkpoint["id"]
        )
        self.assertEqual(detail.status, 200, detail.text)
        manifest = detail.json()["manifest"]
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["preserved_metadata"], ["file contents", "executable bit"])
        self.assertIn("timestamps", manifest["not_preserved_metadata"])
        self.assertIn("read/write permission bits", manifest["not_preserved_metadata"])
        self.assertIn("new.txt", {entry["path"] for entry in manifest["files"]})
        self.assertIn("ignored.tmp", manifest["skipped_ignored"])
        serialized = detail.json()["manifest_json"]
        self.assertIsNone(serialized)
        self.assertEqual(
            hashlib.sha256(
                __import__("json").dumps(
                    manifest, ensure_ascii=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest(),
            detail.json()["manifest_sha256"],
        )

    def test_creation_batches_blob_and_tree_object_commands(self) -> None:
        nested = self.root / "nested" / "deep"
        nested.mkdir(parents=True)
        (nested / "file.txt").write_bytes(b"nested\x00content")
        service = self.harness.server.checkpoints
        real_run = service.runner.run
        calls: list[list[str]] = []

        def record_git(cwd, args, **kwargs):
            if args and (
                args[0] in ("hash-object", "mktree")
                or (args[0] == "ls-files" and "--ignored" in args)
            ):
                calls.append(list(args))
            return real_run(cwd, args, **kwargs)

        with patch.object(service.runner, "run", side_effect=record_git):
            response = self.harness.request("POST", self.collection_url, body={})

        self.assertEqual(response.status, 201, response.text)
        blob_calls = [args for args in calls if args[0] == "hash-object"]
        tree_calls = [args for args in calls if args[0] == "mktree"]
        ignore_calls = [args for args in calls if args[0] == "ls-files"]
        self.assertEqual(len(blob_calls), 1)
        self.assertIn("--stdin-paths", blob_calls[0])
        self.assertIn("--no-filters", blob_calls[0])
        self.assertEqual(len(tree_calls), 3)
        self.assertTrue(all("--batch" in args and "-z" in args for args in tree_calls))
        self.assertEqual(len(ignore_calls), 2)  # initial inventory plus pre-publication revalidation
        self.assertTrue(all(flag in ignore_calls[0] for flag in (
            "--others", "--ignored", "--exclude-standard", "-z"
        )))

    def test_ignored_directories_are_pruned_before_recursion(self) -> None:
        ignore_file = self.root / ".gitignore"
        ignore_file.write_text(ignore_file.read_text(encoding="utf-8") + "ignored-dir/\n", encoding="utf-8")
        ignored_root = self.root / "ignored-dir"
        nested = ignored_root / "nested" / "deep"
        nested.mkdir(parents=True)
        for index in range(5):
            (nested / f"file-{index}.txt").write_text("ignored", encoding="utf-8")

        service = self.harness.server.checkpoints
        original_open = service._open_directory
        opened_paths: list[tuple[bytes, ...]] = []

        def record_directory(root_fd, parts, signatures):
            opened_paths.append(parts)
            return original_open(root_fd, parts, signatures)

        with patch.object(service, "_open_directory", side_effect=record_directory):
            response = self.harness.request("POST", self.collection_url, body={})

        self.assertEqual(response.status, 201, response.text)
        manifest = response.json()["manifest"]
        self.assertIn("ignored-dir/", manifest["skipped_ignored"])
        self.assertFalse(any(item["path"].startswith("ignored-dir/") for item in manifest["files"]))
        self.assertNotIn((b"ignored-dir",), opened_paths)

    def test_tracked_files_inside_ignored_directory_are_still_snapshotted(self) -> None:
        ignore_file = self.root / ".gitignore"
        ignore_file.write_text(ignore_file.read_text(encoding="utf-8") + "tracked-ignored/\n", encoding="utf-8")
        tracked_directory = self.root / "tracked-ignored"
        tracked_directory.mkdir()
        tracked = tracked_directory / "keep.txt"
        tracked.write_bytes(b"tracked despite ignore rule")
        ignored = tracked_directory / "skip.txt"
        ignored.write_bytes(b"ignored untracked sibling")
        self.git("add", "-f", "--", "tracked-ignored/keep.txt")

        response = self.harness.request("POST", self.collection_url, body={})

        self.assertEqual(response.status, 201, response.text)
        checkpoint_commit = response.json()["checkpoint_commit_sha"]
        self.assertEqual(
            self.git("show", f"{checkpoint_commit}:tracked-ignored/keep.txt"),
            b"tracked despite ignore rule",
        )
        with self.assertRaises(AssertionError):
            self.git("cat-file", "-e", f"{checkpoint_commit}:tracked-ignored/skip.txt")
        self.assertIn("tracked-ignored/skip.txt", response.json()["manifest"]["skipped_ignored"])

    def test_checkpoint_root_open_rejects_symlinked_ancestor(self) -> None:
        base = Path(self.harness.temp_dir.name) / "root-open-test"
        actual_parent = base / "actual"
        actual_project = actual_parent / "project"
        actual_project.mkdir(parents=True, mode=0o700)
        alias_parent = base / "alias"
        alias_parent.symlink_to(actual_parent, target_is_directory=True)

        with self.assertRaises(Exception) as caught:
            self.harness.server.checkpoints._open_root(alias_parent / "project")

        self.assertEqual(getattr(caught.exception, "code", None), "checkpoint_project_root_unavailable")

    def test_ignore_inventory_change_aborts_checkpoint_publication(self) -> None:
        late_file = self.root / "late.tmp"
        late_file.write_text("must not be captured under a changed ignore policy", encoding="utf-8")
        service = self.harness.server.checkpoints
        real_run = service.runner.run
        changed = False

        def change_ignore_rules(cwd, args, **kwargs):
            nonlocal changed
            result = real_run(cwd, args, **kwargs)
            if args and args[0] == "ls-files" and "--ignored" in args and not changed:
                (self.root / ".git" / "info" / "exclude").write_text("late.tmp\n", encoding="utf-8")
                changed = True
            return result

        with patch.object(service.runner, "run", side_effect=change_ignore_rules):
            response = self.harness.request("POST", self.collection_url, body={})

        self.assertTrue(changed)
        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "checkpoint_ignore_rules_changed")
        self.assertEqual(self.harness.request("GET", self.collection_url).json()["checkpoints"], [])
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/ai-platform/checkpoints/"), b"")

    def test_checkpoint_project_quota_is_enforced_before_persist(self) -> None:
        service = self.harness.server.checkpoints
        service.config = replace(service.config, checkpoint_max_per_project=1)

        first = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(first.status, 201, first.text)
        second = self.harness.request("POST", self.collection_url, body={})

        self.assertEqual(second.status, 429, second.text)
        self.assertEqual(second.json()["error"]["code"], "checkpoint_project_count_limit")
        listed = self.harness.request("GET", self.collection_url)
        self.assertEqual(len(listed.json()["checkpoints"]), 1)
        refs = self.git("for-each-ref", "--format=%(refname)", "refs/ai-platform/checkpoints/")
        self.assertEqual(len(refs.splitlines()), 1)

    def test_checkpoint_byte_quota_rejects_before_writing_git_objects(self) -> None:
        service = self.harness.server.checkpoints
        service.config = replace(service.config, checkpoint_max_project_bytes=1)
        real_run = service.runner.run
        object_writes: list[list[str]] = []

        def record_object_writes(cwd, args, **kwargs):
            if args and args[0] in ("hash-object", "mktree", "commit-tree"):
                object_writes.append(list(args))
            return real_run(cwd, args, **kwargs)

        with patch.object(service.runner, "run", side_effect=record_object_writes):
            response = self.harness.request("POST", self.collection_url, body={})

        self.assertEqual(response.status, 429, response.text)
        self.assertEqual(response.json()["error"]["code"], "checkpoint_project_storage_limit")
        self.assertEqual(object_writes, [])
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", "refs/ai-platform/checkpoints/"), b"")

    def test_unsupported_symlink_creates_inspection_only_checkpoint(self) -> None:
        (self.root / "outside-link").symlink_to(self.root / "tracked.txt")
        response = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(response.status, 201, response.text)
        payload = response.json()
        self.assertEqual(payload["status"], "incomplete")
        self.assertFalse(payload["restore_allowed"])
        reasons = {entry["reason"] for entry in payload["manifest"]["unsupported_paths"]}
        self.assertIn("symlink", reasons)

    def test_checkpoint_mutation_requires_auth_origin_and_csrf(self) -> None:
        cases = [
            {"cookie": False},
            {"origin": None},
            {"csrf": False},
        ]
        for options in cases:
            with self.subTest(options=options):
                response = self.harness.request(
                    "POST", self.collection_url, body={}, **options
                )
                self.assertIn(response.status, (401, 403))

    def test_checkpoint_rejects_nonempty_body_and_unknown_query(self) -> None:
        response = self.harness.request(
            "POST", self.collection_url, body={"force": True}
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_checkpoint")

        response = self.harness.request("GET", self.collection_url + "?extra=1")
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_query")

    def test_project_with_checkpoint_cannot_be_removed(self) -> None:
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        with self.assertRaises(Exception) as ctx:
            self.harness.server.projects.remove(self.project["id"])
        self.assertEqual(getattr(ctx.exception, "code", None), "project_has_checkpoints")

    def test_unborn_repository_checkpoint_has_no_parent(self) -> None:
        empty_root = Path(self.harness.temp_dir.name) / "empty-project"
        empty_root.mkdir(mode=0o700)
        subprocess.run(
            ["git", "-C", str(empty_root), "init", "--quiet"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        (empty_root / "binary.dat").write_bytes(b"\x00\xff\r\n")
        project = self.harness.register(str(empty_root))
        response = self.harness.request(
            "POST", f"/api/projects/{project['id']}/checkpoints", body={}
        )
        self.assertEqual(response.status, 201, response.text)
        checkpoint = response.json()
        self.assertIsNone(checkpoint["base_commit_sha"])
        self.assertEqual(checkpoint["status"], "complete")
        parents = subprocess.run(
            ["git", "-C", str(empty_root), "show", "-s", "--format=%P", checkpoint["checkpoint_commit_sha"]],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        ).stdout
        self.assertEqual(parents.strip(), b"")

    def test_detail_rejects_commit_tree_mismatch_even_with_rehashed_manifest(self) -> None:
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        checkpoint_id = created.json()["id"]
        with self.harness.server.database.connect() as connection:
            row = connection.execute(
                "SELECT manifest_json FROM checkpoints WHERE id = ?",
                (checkpoint_id,),
            ).fetchone()
            manifest = json.loads(row["manifest_json"])
            manifest["target_tree_sha"] = "0" * 40
            manifest_json = json.dumps(manifest, ensure_ascii=True, separators=(",", ":"))
            connection.execute(
                """UPDATE checkpoints
                   SET target_tree_sha = ?, manifest_json = ?, manifest_sha256 = ?
                   WHERE id = ?""",
                (
                    manifest["target_tree_sha"],
                    manifest_json,
                    hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
                    checkpoint_id,
                ),
            )
        detail = self.harness.request(
            "GET", self.collection_url + "/" + checkpoint_id
        )
        self.assertEqual(detail.status, 409)
        self.assertEqual(detail.json()["error"]["code"], "checkpoint_object_invalid")

    def test_detail_rejects_missing_checkpoint_tree_object(self) -> None:
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        tree_sha = created.json()["target_tree_sha"]
        loose_object = self.root / ".git" / "objects" / tree_sha[:2] / tree_sha[2:]
        self.assertTrue(loose_object.is_file())
        loose_object.unlink()

        detail = self.harness.request(
            "GET", self.collection_url + "/" + created.json()["id"]
        )
        self.assertEqual(detail.status, 409)
        self.assertEqual(detail.json()["error"]["code"], "checkpoint_object_invalid")

    def test_detail_detects_corrupt_manifest(self) -> None:
        created = self.harness.request("POST", self.collection_url, body={})
        self.assertEqual(created.status, 201, created.text)
        checkpoint_id = created.json()["id"]
        with self.harness.server.database.connect() as connection:
            connection.execute(
                "UPDATE checkpoints SET manifest_json = ? WHERE id = ?",
                ('{"tampered":true}', checkpoint_id),
            )
        detail = self.harness.request(
            "GET", self.collection_url + "/" + checkpoint_id
        )
        self.assertEqual(detail.status, 409)
        self.assertEqual(detail.json()["error"]["code"], "checkpoint_manifest_corrupt")


if __name__ == "__main__":
    unittest.main()
