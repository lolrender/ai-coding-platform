from __future__ import annotations

import sqlite3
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


class TaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.database = Database(self.root / "data" / "platform.sqlite3")
        self.database.initialize()
        self.projects = ProjectStore(self.database)
        self.events = EventStore(self.database)
        self.hub = EventHub(self.events, max_clients=4, heartbeat_seconds=0.05)
        self.tasks = TaskStore(self.database, self.events, self.hub)
        self.project_ids: list[str] = []
        for name in ("one", "two"):
            path = self.root / name
            path.mkdir()
            preview = self.projects.preview(str(path))
            self.project_ids.append(
                self.projects.add(str(path), str(preview["canonical_path"]), True).id
            )

    def tearDown(self) -> None:
        self.hub.close()
        self.temp.cleanup()

    def create_task(self, project_id: str | None = None, key: str = "request-1") -> dict[str, object]:
        task, _ = self.tasks.create_task(
            project_id or self.project_ids[0], key, "Fix parser", "Fix the parser edge case."
        )
        return task

    def test_task_creation_idempotency_is_project_scoped(self) -> None:
        task, created = self.tasks.create_task(self.project_ids[0], "same", "Title", "Request")
        retry, was_created = self.tasks.create_task(self.project_ids[0], "same", "Title", "Request")
        other_project, independently_created = self.tasks.create_task(
            self.project_ids[1], "same", "Title", "Request"
        )
        self.assertTrue(created)
        self.assertFalse(was_created)
        self.assertEqual(task["id"], retry["id"])
        self.assertTrue(independently_created)
        self.assertNotEqual(task["id"], other_project["id"])
        with self.assertRaises(AppError) as caught:
            self.tasks.create_task(self.project_ids[0], "same", "Title", "Different request")
        self.assertEqual(caught.exception.code, "idempotency_key_conflict")

    def test_concurrent_same_project_idempotency_key_returns_one_task(self) -> None:
        barrier = threading.Barrier(2)
        results: list[object] = []
        lock = threading.Lock()

        def create() -> None:
            store = TaskStore(Database(self.database.path), EventStore(Database(self.database.path)), self.hub)
            barrier.wait(timeout=3)
            try:
                result: object = store.create_task(self.project_ids[0], "shared", "Title", "Request")
            except BaseException as error:
                result = error
            with lock:
                results.append(result)

        threads = [threading.Thread(target=create) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(result, tuple) for result in results), results)
        self.assertEqual(len({result[0]["id"] for result in results}), 1)
        self.assertCountEqual([result[1] for result in results], [True, False])

    def test_invalid_json_enum_shapes_return_client_errors(self) -> None:
        task = self.create_task()
        with self.assertRaises(AppError):
            self.tasks.list_tasks(self.project_ids[0], status=[])
        with self.assertRaises(AppError):
            self.tasks.append_context(str(task["id"]), [], {})
        with self.assertRaises(AppError):
            self.tasks.decide_approval("0" * 32, [])

    def test_task_listing_uses_bounded_stable_cursor_and_status_filter(self) -> None:
        self.create_task(key="one")
        self.create_task(key="two")
        first = self.tasks.list_tasks(self.project_ids[0], limit=1)
        self.assertEqual(len(first["tasks"]), 1)
        cursor = first["next_cursor"]
        self.assertIsNotNone(cursor)
        second = self.tasks.list_tasks(
            self.project_ids[0], limit=1,
            before_created_at=cursor["created_at"], before_id=cursor["id"], status="created",
        )
        self.assertEqual(len(second["tasks"]), 1)
        self.assertNotEqual(first["tasks"][0]["id"], second["tasks"][0]["id"])
        filtered = self.tasks.list_tasks(self.project_ids[0], status="running")
        self.assertEqual(filtered["tasks"], [])

    def test_run_transitions_synchronize_latest_task_and_allow_retry(self) -> None:
        task = self.create_task()
        first = self.tasks.create_run(str(task["id"]))
        self.assertEqual(first["status"], "created")
        self.assertEqual(self.tasks.get_task(str(task["id"]))["status"], "planning")
        self.tasks.transition_run(str(first["id"]), "starting", expected_status="created")
        self.tasks.transition_run(str(first["id"]), "planning", expected_status="starting")
        self.tasks.transition_run(str(first["id"]), "running", expected_status="planning")
        self.tasks.transition_run(str(first["id"]), "failed", expected_status="running")
        self.assertEqual(self.tasks.get_task(str(task["id"]))["status"], "failed")
        second = self.tasks.create_run(str(task["id"]))
        self.assertEqual(second["attempt"], 2)
        self.assertEqual(self.tasks.get_task(str(task["id"]))["status"], "planning")
        with self.assertRaises(AppError) as caught:
            self.tasks.transition_run(str(first["id"]), "cancelled", expected_status="failed")
        self.assertEqual(caught.exception.code, "historical_run_immutable")
        with self.assertRaises(AppError):
            self.tasks.transition_run(str(second["id"]), "completed", expected_status="created")

    def test_paused_and_recovery_runs_hold_project_writer_slot(self) -> None:
        first_task = self.create_task(key="one")
        second_task = self.create_task(key="two")
        run = self.tasks.create_run(str(first_task["id"]))
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        self.tasks.transition_run(str(run["id"]), "paused", expected_status="planning")
        with self.assertRaises(AppError) as caught:
            self.tasks.create_run(str(second_task["id"]))
        self.assertEqual(caught.exception.code, "project_run_active")
        self.tasks.transition_run(
            str(run["id"]), "recovery_required", expected_status="paused"
        )
        with self.assertRaises(AppError):
            self.tasks.create_run(str(second_task["id"]))
        with self.assertRaises(AppError) as caught:
            self.tasks.transition_run(str(run["id"]), "paused", expected_status="recovery_required")
        self.assertEqual(caught.exception.code, "reconciliation_required")
        reconciled = self.tasks.reconcile_run(
            str(run["id"]), "paused", expected_status="recovery_required", reason="Verified no worker is active"
        )
        self.assertEqual(reconciled["status"], "paused")
        self.assertEqual(self.tasks.list_task_events(str(first_task["id"]))["events"][-2]["payload"]["reconciliation_reason"],
                         "Verified no worker is active")

    def test_project_with_task_history_cannot_be_removed(self) -> None:
        task = self.create_task()
        with self.assertRaises(AppError) as caught:
            self.projects.remove(str(task["project_id"]))
        self.assertEqual(caught.exception.code, "project_has_tasks")

    def test_concurrent_runs_use_independent_connections_and_one_wins(self) -> None:
        first_task = self.create_task(key="one")
        second_task = self.create_task(key="two")
        barrier = threading.Barrier(2)
        results: list[object] = []
        lock = threading.Lock()

        def attempt(task_id: str) -> None:
            store = TaskStore(Database(self.database.path), EventStore(Database(self.database.path)), self.hub)
            barrier.wait()
            try:
                value: object = store.create_run(task_id)
            except AppError as error:
                value = error.code
            with lock:
                results.append(value)

        threads = [
            threading.Thread(target=attempt, args=(str(first_task["id"]),)),
            threading.Thread(target=attempt, args=(str(second_task["id"]),)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(isinstance(value, dict) for value in results), 1)
        self.assertEqual(results.count("project_run_active"), 1)

    def test_state_and_event_rollback_together(self) -> None:
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.create_task(self.project_ids[0], "rollback", "Title", "Request")
        self.assertEqual(self.tasks.list_tasks(self.project_ids[0])["tasks"], [])
        self.assertEqual(self.events.max_id(), 0)

    def test_run_transition_rolls_back_when_event_insert_fails(self) -> None:
        task = self.create_task()
        run = self.tasks.create_run(str(task["id"]))
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.transition_run(str(run["id"]), "running", expected_status="planning")
        self.assertEqual(self.tasks.get_run(str(run["id"]))["status"], "planning")
        self.assertEqual(self.tasks.get_task(str(task["id"]))["status"], "planning")
        self.assertEqual(self.events.max_id(), before)

    def test_context_append_rolls_back_when_event_insert_fails(self) -> None:
        task = self.create_task()
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.append_context(str(task["id"]), "decision", {"text": "no partial"})
        self.assertEqual(self.tasks.list_context(str(task["id"]))["items"], [])
        self.assertEqual(self.events.max_id(), before)

    def test_approval_request_and_decision_roll_back_when_event_insert_fails(self) -> None:
        task = self.create_task()
        run = self.tasks.create_run(str(task["id"]))
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        self.tasks.transition_run(str(run["id"]), "awaiting_approval", expected_status="planning")
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.create_approval_request(str(run["id"]), "action", "command", {"command": "true"})
        self.assertEqual(self.tasks.list_approvals(str(run["id"])), [])
        self.assertEqual(self.events.max_id(), before)
        approval = self.tasks.create_approval_request(
            str(run["id"]), "action", "command", {"command": "true"}
        )
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.decide_approval(str(approval["id"]), "approved")
        self.assertIsNone(self.tasks.list_approvals(str(run["id"]))[0]["decision"])
        self.assertEqual(self.events.max_id(), before)

    def test_context_and_approval_are_bound_append_only_and_one_time(self) -> None:
        task = self.create_task()
        run = self.tasks.create_run(str(task["id"]))
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        self.tasks.transition_run(str(run["id"]), "awaiting_approval", expected_status="planning")
        item = self.tasks.append_context(str(task["id"]), "decision", {"text": "Keep API stable"}, str(run["id"]))
        self.assertEqual(item["version"], 1)
        approval = self.tasks.create_approval_request(
            str(run["id"]), "call-1", "command", {"command": "python -m unittest"}
        )
        listed = self.tasks.list_approvals(str(run["id"]))
        self.assertEqual(listed[0]["id"], approval["id"])
        decision = self.tasks.decide_approval(str(approval["id"]), "rejected")
        self.assertEqual(decision["decision"], "rejected")
        with self.assertRaises(AppError) as caught:
            self.tasks.decide_approval(str(approval["id"]), "approved")
        self.assertEqual(caught.exception.code, "approval_already_decided")
        with self.assertRaises(AppError):
            self.tasks.create_approval_request(str(run["id"]), "call-1", "command", {"command": "other"})
        with self.database.connect() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE task_context SET content_json = '{}' WHERE id = ?", (item["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM approval_requests WHERE id = ?", (approval["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE approval_decisions SET decision = 'approved' WHERE approval_id = ?", (approval["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE tasks SET original_request = 'changed' WHERE id = ?", (task["id"],))

    def test_startup_recovery_is_atomic_idempotent_and_keeps_created_runs(self) -> None:
        active_task = self.create_task(key="active")
        created_task = self.create_task(project_id=self.project_ids[1], key="created")
        active = self.tasks.create_run(str(active_task["id"]))
        self.tasks.transition_run(str(active["id"]), "starting", expected_status="created")
        created = self.tasks.create_run(str(created_task["id"]))
        before = self.events.max_id()
        self.assertEqual(self.tasks.reconcile_startup(), 1)
        self.assertEqual(self.tasks.get_run(str(active["id"]))["status"], "recovery_required")
        self.assertEqual(self.tasks.get_task(str(active_task["id"]))["status"], "recovery_required")
        self.assertEqual(self.tasks.get_run(str(created["id"]))["status"], "created")
        self.assertEqual(self.tasks.reconcile_startup(), 0)
        self.assertEqual(self.events.max_id(), before + 2)

    def test_startup_recovery_rolls_back_when_event_insert_fails(self) -> None:
        task = self.create_task()
        run = self.tasks.create_run(str(task["id"]))
        self.tasks.transition_run(str(run["id"]), "starting", expected_status="created")
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=sqlite3.OperationalError("forced")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tasks.reconcile_startup()
        self.assertEqual(self.tasks.get_run(str(run["id"]))["status"], "starting")
        self.assertEqual(self.tasks.get_task(str(task["id"]))["status"], "planning")
        self.assertEqual(self.events.max_id(), before)

    def test_approval_action_payload_hash_is_canonical(self) -> None:
        task = self.create_task()
        run = self.tasks.create_run(str(task["id"]))
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        self.tasks.transition_run(str(run["id"]), "awaiting_approval", expected_status="planning")
        first = self.tasks.create_approval_request(str(run["id"]), "one", "command", {"a": 1, "b": 2})
        second = self.tasks.create_approval_request(str(run["id"]), "two", "command", {"b": 2, "a": 1})
        self.assertEqual(first["action_hash"], second["action_hash"])


if __name__ == "__main__":
    unittest.main()
