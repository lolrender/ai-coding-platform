from __future__ import annotations

import stat
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ai_platform.db import Database
from ai_platform.events import EventStore
from ai_platform.projects import ProjectStore
from ai_platform.security import AppError
from ai_platform.db import SCHEMA_VERSION


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.database = Database(self.base / "data" / "platform.sqlite3")
        self.database.initialize()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_schema_and_secure_file_modes(self) -> None:
        with self.database.connect() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(stat.S_IMODE(self.database.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.database.path.parent.stat().st_mode), 0o700)

    def test_project_lifecycle_and_persistence(self) -> None:
        root = self.base / "example-project"
        root.mkdir()
        store = ProjectStore(self.database)
        preview = store.preview(str(root))
        self.assertEqual(preview["canonical_path"], root.resolve().as_posix())
        self.assertFalse(preview["duplicate"])
        project = store.add(str(root), str(preview["canonical_path"]), True)
        self.assertEqual(project.name, "example-project")
        self.assertEqual(store.list()[0].id, project.id)
        self.assertEqual(store.require(project.id).path, project.path)
        with self.assertRaises(AppError) as caught:
            store.add(str(root), str(preview["canonical_path"]), True)
        self.assertEqual(caught.exception.status, 409)
        self.assertTrue(store.preview(str(root))["duplicate"])

        reopened = ProjectStore(Database(self.database.path))
        self.assertEqual(reopened.require(project.id).path, project.path)
        opened = reopened.mark_opened(project.id)
        self.assertIsNotNone(opened.last_opened_at)
        removed = reopened.remove(project.id)
        self.assertEqual(removed.id, project.id)
        self.assertEqual(reopened.list(), [])

    def test_confirmation_requirements(self) -> None:
        root = self.base / "confirm-project"
        root.mkdir()
        store = ProjectStore(self.database)
        preview = store.preview(str(root))
        with self.assertRaises(AppError) as caught:
            store.add(str(root), str(preview["canonical_path"]), False)
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(AppError) as caught:
            store.add(str(root), "/wrong/path", True)
        self.assertEqual(caught.exception.status, 409)

    def test_event_persistence(self) -> None:
        store = EventStore(self.database)
        first = store.append("project.added", {"id": "one"})
        second = store.append("project.removed", {"id": "one"})
        self.assertEqual((first.id, second.id), (1, 2))
        self.assertEqual(store.max_id(), 2)
        self.assertEqual([event.id for event in store.list_after(0)], [1, 2])
        self.assertEqual([event.id for event in store.list_after(1)], [2])
        self.assertEqual(store.list_after(2), [])
        reopened = EventStore(Database(self.database.path))
        self.assertEqual(reopened.list_after(0)[0].payload, {"id": "one"})

    def test_newer_schema_is_rejected(self) -> None:
        path = self.base / "newer" / "platform.sqlite3"
        database = Database(path)
        database.initialize()
        with database.connect() as connection:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        with self.assertRaises(RuntimeError):
            Database(path).initialize()

    def test_v1_migration_preserves_project_and_event_rows(self) -> None:
        path = self.base / "legacy" / "platform.sqlite3"
        path.parent.mkdir()
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, last_opened_at TEXT,
                    settings_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL,
                    payload_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX idx_events_id ON events(id);
                PRAGMA user_version = 1;
                """
            )
            connection.execute(
                "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?)",
                ("p1", "legacy", "/tmp/legacy", "created", "opened", '{"keep":true}'),
            )
            connection.executemany(
                "INSERT INTO events(id, type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                [(4, "old.one", '{"n":1}', "t1"), (9, "old.two", '{"n":2}', "t2")],
            )
            connection.commit()
        finally:
            connection.close()

        Database(path).initialize()
        migrated = Database(path)
        with migrated.connect() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
            self.assertIn("checkpoints", {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            })
            self.assertEqual(
                tuple(connection.execute("SELECT * FROM projects").fetchone()),
                ("p1", "legacy", "/tmp/legacy", "created", "opened", '{"keep":true}'),
            )
            self.assertEqual(
                [tuple(row) for row in connection.execute(
                    "SELECT id, type, payload_json, created_at FROM events ORDER BY id"
                )],
                [(4, "old.one", '{"n":1}', "t1"), (9, "old.two", '{"n":2}', "t2")],
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
            self.assertTrue({"task_id", "run_id"}.issubset(columns))
        next_event = EventStore(migrated).append("new", {})
        self.assertEqual(next_event.id, 10)

    def test_v1_migration_failure_rolls_back_and_can_retry(self) -> None:
        path = self.base / "retry" / "platform.sqlite3"
        path.parent.mkdir()
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, last_opened_at TEXT,
                    settings_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL,
                    payload_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX idx_events_id ON events(id);
                CREATE TABLE tasks (collision TEXT);
                PRAGMA user_version = 1;
                """
            )
        finally:
            connection.close()
        with self.assertRaises(sqlite3.OperationalError):
            Database(path).initialize()
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(events)")}
            self.assertNotIn("task_id", columns)
            connection.execute("DROP TABLE tasks")
        finally:
            connection.close()

        Database(path).initialize()
        connection = sqlite3.connect(path)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        finally:
            connection.close()


    def test_v2_migration_creates_checkpoint_table(self) -> None:
        path = self.base / "v2" / "platform.sqlite3"
        path.parent.mkdir()
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """CREATE TABLE projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL, last_opened_at TEXT,
                    settings_json TEXT NOT NULL DEFAULT '{}'
                )"""
            )
            connection.execute("PRAGMA user_version = 2")
            connection.commit()
        finally:
            connection.close()

        Database(path).initialize()
        with Database(path).connect() as migrated:
            self.assertEqual(migrated.execute("PRAGMA user_version").fetchone()[0], 4)
            columns = {row[1] for row in migrated.execute("PRAGMA table_info(checkpoints)")}
            self.assertTrue({
                "id", "project_id", "ref_name", "status", "base_commit_sha",
                "base_tree_sha", "target_tree_sha", "checkpoint_commit_sha",
                "object_format", "file_count", "byte_count", "manifest_json",
                "manifest_sha256",
            }.issubset(columns))
            restore_tables = {
                row[0] for row in migrated.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("checkpoint_restore_previews", restore_tables)

    def test_approval_decision_composite_foreign_key_checks_exact_owner(self) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES ('p', 'p', '/p', 'now')"
            )
            connection.execute(
                "INSERT INTO tasks(id, project_id, create_key, create_request_hash, title, original_request, status, created_at, updated_at) "
                "VALUES (?, 'p', 'key', ?, 'title', 'request', 'created', 'now', 'now')",
                ("1" * 32, "a" * 64),
            )
            connection.execute(
                "INSERT INTO runs(id, task_id, project_id, attempt, status, created_at) "
                "VALUES (?, ?, 'p', 1, 'created', 'now')",
                ("2" * 32, "1" * 32),
            )
            connection.execute(
                "INSERT INTO approval_requests(id, task_id, run_id, action_id, action_kind, action_json, action_hash, requested_at) "
                "VALUES (?, ?, ?, 'act', 'command', '{}', ?, 'now')",
                ("3" * 32, "1" * 32, "2" * 32, "b" * 64),
            )
            connection.execute(
                "INSERT INTO approval_decisions(approval_id, task_id, run_id, decision, scope, actor, decided_at) "
                "VALUES (?, ?, ?, 'approved', 'once', 'user', 'now')",
                ("3" * 32, "1" * 32, "2" * 32),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO approval_decisions(approval_id, task_id, run_id, decision, scope, actor, decided_at) "
                    "VALUES (?, ?, ?, 'approved', 'once', 'user', 'now')",
                    ("3" * 32, "4" * 32, "2" * 32),
                )


if __name__ == "__main__":
    unittest.main()
