from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 4


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError("The database schema is newer than this application.")
            if version == 0:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """CREATE TABLE projects (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        path TEXT NOT NULL UNIQUE,
                        created_at TEXT NOT NULL,
                        last_opened_at TEXT,
                        settings_json TEXT NOT NULL DEFAULT '{}'
                    )"""
                )
                connection.execute(
                    """CREATE TABLE events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )"""
                )
                connection.execute("CREATE INDEX idx_events_id ON events(id)")
                connection.execute("PRAGMA user_version = 1")
                version = 1
            if version == 1:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                self._migrate_v1_to_v2(connection)
                connection.execute("PRAGMA user_version = 2")
                version = 2
            if version == 2:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                self._migrate_v2_to_v3(connection)
                connection.execute("PRAGMA user_version = 3")
                version = 3
            if version == 3:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                self._migrate_v3_to_v4(connection)
                connection.execute("PRAGMA user_version = 4")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
        connection.execute("ALTER TABLE events ADD COLUMN task_id TEXT REFERENCES tasks(id) ON DELETE RESTRICT")
        connection.execute("ALTER TABLE events ADD COLUMN run_id TEXT REFERENCES runs(id) ON DELETE RESTRICT")

        connection.execute(
            """CREATE TABLE tasks (
                id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                create_key TEXT NOT NULL CHECK(length(create_key) BETWEEN 1 AND 128),
                create_request_hash TEXT NOT NULL CHECK(length(create_request_hash) = 64),
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 256),
                original_request TEXT NOT NULL CHECK(length(original_request) BETWEEN 1 AND 32768),
                status TEXT NOT NULL CHECK(status IN (
                    'created', 'planning', 'awaiting_approval', 'running', 'paused',
                    'cancelling', 'recovery_required', 'completed', 'failed', 'cancelled'
                )),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0),
                UNIQUE(project_id, create_key),
                UNIQUE(id, project_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE runs (
                id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
                task_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                attempt INTEGER NOT NULL CHECK(attempt > 0),
                status TEXT NOT NULL CHECK(status IN (
                    'created', 'starting', 'planning', 'awaiting_approval', 'running',
                    'paused', 'cancelling', 'recovery_required', 'completed', 'failed', 'cancelled'
                )),
                provider_key TEXT,
                provider_session_id TEXT,
                model TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                started_at TEXT,
                ended_at TEXT,
                exit_code INTEGER,
                error_code TEXT,
                FOREIGN KEY(task_id, project_id) REFERENCES tasks(id, project_id) ON DELETE RESTRICT,
                UNIQUE(task_id, attempt),
                UNIQUE(id, task_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE task_context (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
                run_id TEXT,
                version INTEGER NOT NULL CHECK(version > 0),
                kind TEXT NOT NULL CHECK(kind IN (
                    'clarification', 'plan', 'decision', 'progress', 'files_changed',
                    'command_result', 'test_result', 'outstanding_issue', 'handoff'
                )),
                content_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(task_id, version),
                FOREIGN KEY(run_id, task_id) REFERENCES runs(id, task_id) ON DELETE RESTRICT
            )"""
        )
        connection.execute(
            """CREATE TABLE approval_requests (
                id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
                task_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                action_id TEXT NOT NULL CHECK(length(action_id) BETWEEN 1 AND 256),
                action_kind TEXT NOT NULL CHECK(length(action_kind) BETWEEN 1 AND 64),
                action_json TEXT NOT NULL,
                action_hash TEXT NOT NULL CHECK(length(action_hash) = 64),
                requested_at TEXT NOT NULL,
                FOREIGN KEY(run_id, task_id) REFERENCES runs(id, task_id) ON DELETE RESTRICT,
                UNIQUE(run_id, action_id),
                UNIQUE(id, task_id, run_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE approval_decisions (
                approval_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                decision TEXT NOT NULL CHECK(decision IN ('approved', 'rejected')),
                scope TEXT NOT NULL CHECK(scope = 'once'),
                actor TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                FOREIGN KEY(approval_id, task_id, run_id)
                    REFERENCES approval_requests(id, task_id, run_id) ON DELETE RESTRICT
            )"""
        )

        connection.execute(
            "CREATE INDEX idx_tasks_project_created ON tasks(project_id, created_at DESC, id DESC)"
        )
        connection.execute("CREATE INDEX idx_runs_task_attempt ON runs(task_id, attempt DESC)")
        connection.execute(
            """CREATE UNIQUE INDEX idx_runs_one_active_per_project ON runs(project_id)
               WHERE status IN ('created', 'starting', 'planning', 'awaiting_approval',
                                'running', 'paused', 'cancelling', 'recovery_required')"""
        )
        connection.execute("CREATE INDEX idx_context_task_version ON task_context(task_id, version)")
        connection.execute("CREATE INDEX idx_approvals_run_time ON approval_requests(run_id, requested_at)")
        connection.execute("CREATE INDEX idx_events_task_id_id ON events(task_id, id)")
        connection.execute("CREATE INDEX idx_events_run_id_id ON events(run_id, id)")

        triggers = (
            """CREATE TRIGGER tasks_original_request_immutable
               BEFORE UPDATE OF original_request ON tasks
               WHEN NEW.original_request IS NOT OLD.original_request
               BEGIN SELECT RAISE(ABORT, 'original_task_request_immutable'); END""",
            """CREATE TRIGGER tasks_no_delete
               BEFORE DELETE ON tasks
               BEGIN SELECT RAISE(ABORT, 'task_delete_forbidden'); END""",
            """CREATE TRIGGER task_context_no_update BEFORE UPDATE ON task_context
               BEGIN SELECT RAISE(ABORT, 'task_context_immutable'); END""",
            """CREATE TRIGGER task_context_no_delete BEFORE DELETE ON task_context
               BEGIN SELECT RAISE(ABORT, 'task_context_immutable'); END""",
            """CREATE TRIGGER approval_requests_no_update BEFORE UPDATE ON approval_requests
               BEGIN SELECT RAISE(ABORT, 'approval_request_immutable'); END""",
            """CREATE TRIGGER approval_requests_no_delete BEFORE DELETE ON approval_requests
               BEGIN SELECT RAISE(ABORT, 'approval_request_immutable'); END""",
            """CREATE TRIGGER approval_decisions_no_update BEFORE UPDATE ON approval_decisions
               BEGIN SELECT RAISE(ABORT, 'approval_decision_immutable'); END""",
            """CREATE TRIGGER approval_decisions_no_delete BEFORE DELETE ON approval_decisions
               BEGIN SELECT RAISE(ABORT, 'approval_decision_immutable'); END""",
            """CREATE TRIGGER events_run_task_match BEFORE INSERT ON events
               WHEN NEW.run_id IS NOT NULL AND (
                   NEW.task_id IS NULL OR NOT EXISTS (
                       SELECT 1 FROM runs WHERE id = NEW.run_id AND task_id = NEW.task_id
                   )
               )
               BEGIN SELECT RAISE(ABORT, 'event_run_task_mismatch'); END""",
        )
        for trigger in triggers:
            connection.execute(trigger)

    @staticmethod
    def _migrate_v2_to_v3(connection: sqlite3.Connection) -> None:
        connection.execute(
            """CREATE TABLE checkpoints (
                id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                ref_name TEXT NOT NULL UNIQUE CHECK(ref_name GLOB 'refs/ai-platform/checkpoints/*'),
                status TEXT NOT NULL CHECK(status IN ('complete', 'incomplete')),
                created_at TEXT NOT NULL,
                base_commit_sha TEXT,
                base_tree_sha TEXT NOT NULL,
                target_tree_sha TEXT NOT NULL,
                checkpoint_commit_sha TEXT NOT NULL,
                object_format TEXT NOT NULL CHECK(object_format IN ('sha1', 'sha256')),
                file_count INTEGER NOT NULL CHECK(file_count >= 0),
                byte_count INTEGER NOT NULL CHECK(byte_count >= 0),
                manifest_json TEXT NOT NULL,
                manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256) = 64)
            )"""
        )
        connection.execute(
            "CREATE INDEX idx_checkpoints_project_created ON checkpoints(project_id, created_at DESC, id DESC)"
        )

    @staticmethod
    def _migrate_v3_to_v4(connection: sqlite3.Connection) -> None:
        connection.execute(
            """CREATE TABLE checkpoint_restore_previews (
                id TEXT PRIMARY KEY CHECK(length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
                token_sha256 TEXT NOT NULL UNIQUE CHECK(length(token_sha256) = 64),
                project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE RESTRICT,
                checkpoint_id TEXT NOT NULL REFERENCES checkpoints(id) ON DELETE RESTRICT,
                created_at TEXT NOT NULL,
                expires_at REAL NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending', 'executing', 'consumed', 'expired', 'failed')),
                payload_json TEXT NOT NULL,
                result_json TEXT,
                FOREIGN KEY(checkpoint_id, project_id)
                    REFERENCES checkpoints(id, project_id) ON DELETE RESTRICT
            )"""
        )
        connection.execute(
            "CREATE INDEX idx_restore_previews_project_expiry ON checkpoint_restore_previews(project_id, expires_at)"
        )
