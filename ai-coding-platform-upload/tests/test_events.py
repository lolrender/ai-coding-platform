from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import ai_platform.events as events_module
from ai_platform.db import Database
from ai_platform.events import EventHub, EventStore
from ai_platform.security import AppError

from tests import ServerHarness


def drain(subscriber) -> list:
    items = []
    while True:
        try:
            items.append(subscriber.queue.get_nowait())
        except Exception:
            break
    return items


def read_sse_event(response) -> list[bytes]:
    lines: list[bytes] = []
    while True:
        line = response.readline()
        if not line:
            return lines
        if line in (b"\r\n", b"\n"):
            if any(part.startswith((b"id:", b"event:", b"data:")) for part in lines):
                return lines
            lines = []
            continue
        lines.append(line)


def read_heartbeat(response) -> bytes:
    while True:
        line = response.readline()
        if not line:
            return line
        if line.startswith(b": heartbeat"):
            return line


class EventHubTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp.name) / "data" / "platform.sqlite3")
        self.database.initialize()
        self.store = EventStore(self.database)
        self.hub = EventHub(self.store, max_clients=2, heartbeat_seconds=0.05)

    def tearDown(self) -> None:
        self.hub.close()
        self.temp.cleanup()

    def test_replay_and_live_publication(self) -> None:
        self.store.append("one", {"value": 1})
        self.store.append("two", {"value": 2})
        subscriber = self.hub.subscribe(0)
        replayed = drain(subscriber)
        self.assertEqual([event.type for event in replayed], ["one", "two"])
        published = self.hub.publish("three", {"value": 3})
        live = subscriber.queue.get(timeout=1)
        self.assertEqual(live.id, published.id)
        self.assertEqual(live.type, "three")
        self.assertEqual(live.payload, {"value": 3})

    def test_notification_catches_up_events_committed_before_it(self) -> None:
        self.store.append("one", {"value": 1})
        subscriber = self.hub.subscribe(0)
        self.assertEqual(len(drain(subscriber)), 1)
        self.store.append("two", {"value": 2})
        self.hub.publish("three", {"value": 3})
        events = drain(subscriber)
        self.assertEqual([event.type for event in events], ["two", "three"])

    def test_client_limit(self) -> None:
        first = self.hub.subscribe(0)
        second = self.hub.subscribe(0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        with self.assertRaises(AppError) as caught:
            self.hub.subscribe(0)
        self.assertEqual(caught.exception.status, 429)

    def test_close_signals_subscribers(self) -> None:
        subscriber = self.hub.subscribe(0)
        self.hub.close()
        self.assertIsNone(subscriber.queue.get(timeout=1))

    def test_replay_gap(self) -> None:
        with patch.object(events_module, "REPLAY_LIMIT", 2):
            for index in range(3):
                self.store.append("event", {"index": index})
            subscriber = self.hub.subscribe(0)
            events = drain(subscriber)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].type, "events.gap")
        self.assertEqual(events[0].id, 3)

    def test_scoped_events_keep_global_ids_and_exclusive_cursor(self) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO projects(id, name, path, created_at) VALUES ('p', 'p', '/p', 'now')"
            )
            connection.execute(
                "INSERT INTO tasks(id, project_id, create_key, create_request_hash, title, original_request, status, created_at, updated_at) "
                "VALUES (?, 'p', 'key', ?, 'title', 'request', 'created', 'now', 'now')",
                ("1" * 32, "a" * 64),
            )
        self.store.append("project.added", {"id": "p"})
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            event = self.store.append_in_transaction(
                connection,
                "task.created",
                {"task_id": "1" * 32},
                task_id="1" * 32,
            )
        self.assertEqual(event.id, 2)
        self.assertEqual([item.id for item in self.store.list_task_after("1" * 32, 0)], [2])
        self.assertEqual(self.store.list_task_after("1" * 32, 2), [])

    def test_transactional_event_insert_rolls_back_with_caller(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                self.store.append_in_transaction(connection, "task.test", {"task_id": None})
                raise RuntimeError("force caller rollback")
        self.assertEqual(self.store.max_id(), 0)

    def test_transactional_insert_requires_callers_transaction(self) -> None:
        with self.database.connect() as connection:
            with self.assertRaises(RuntimeError):
                self.store.append_in_transaction(connection, "task.test", {})

    def test_notify_persisted_event_delivers_after_transaction(self) -> None:
        subscriber = self.hub.subscribe(0)
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            event = self.store.append_in_transaction(connection, "task.created", {})
        self.hub.notify_persisted(event)
        delivered = subscriber.queue.get(timeout=1)
        self.assertEqual(delivered.id, event.id)

    def test_reverse_notifications_drain_committed_events_in_global_order(self) -> None:
        for index in range(9):
            self.store.append("history", {"index": index})
        subscriber = self.hub.subscribe(9)
        delayed: list = []
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            delayed.extend(
                self.store.append_in_transaction(connection, "delayed", {"index": index})
                for index in (9, 10)
            )
        newest = self.store.append("newest", {"index": 11})

        self.hub.notify_persisted(newest)
        self.hub.notify_persisted(delayed[0])
        self.hub.notify_persisted(delayed[1])

        delivered = drain(subscriber)
        self.assertEqual([event.id for event in delivered], [10, 11, 12])
        self.assertEqual([event.type for event in delivered], ["delayed", "delayed", "newest"])

    def test_subscriber_between_commit_and_notification_gets_no_duplicate(self) -> None:
        event = self.store.append("committed", {"value": 1})
        subscriber = self.hub.subscribe(0)
        self.hub.notify_persisted(event)

        delivered = drain(subscriber)
        self.assertEqual([item.id for item in delivered], [event.id])

    def test_concurrent_notifications_deliver_once_in_event_id_order(self) -> None:
        for index in range(9):
            self.store.append("history", {"index": index})
        subscriber = self.hub.subscribe(9)
        events: list = []
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            events.extend(
                self.store.append_in_transaction(connection, "concurrent", {"index": index})
                for index in range(9, 12)
            )
        start = threading.Barrier(len(events) + 1)
        errors: list[BaseException] = []

        def notify(event) -> None:
            try:
                start.wait(timeout=2)
                self.hub.notify_persisted(event)
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=notify, args=(event,)) for event in events]
        for thread in threads:
            thread.start()
        start.wait(timeout=2)
        for thread in threads:
            thread.join(timeout=2)
        self.assertEqual(errors, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        delivered = drain(subscriber)
        self.assertEqual([event.id for event in delivered], [10, 11, 12])

    def test_reconnect_from_last_delivered_id_replays_remaining_committed_events(self) -> None:
        first = self.store.append("first", {})
        subscriber = self.hub.subscribe(0)
        self.hub.notify_persisted(first)
        self.assertEqual(subscriber.queue.get(timeout=1).id, first.id)
        second = self.store.append("second", {})
        self.hub.unsubscribe(subscriber)

        reconnected = self.hub.subscribe(first.id)
        self.hub.notify_persisted(second)
        delivered = drain(reconnected)
        self.assertEqual([event.id for event in delivered], [second.id])


class SseIntegrationTests(unittest.TestCase):
    def test_sse_replay_and_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            first_root = Path(temp) / "first"
            second_root = Path(temp) / "second"
            first_root.mkdir()
            second_root.mkdir()
            with ServerHarness() as harness:
                harness.login()
                harness.register(str(first_root))
                connection, response = harness.open_sse(0)
                try:
                    self.assertEqual(response.status, 200)
                    lines = read_sse_event(response)
                    self.assertIn(b"id: 1\n", lines)
                    self.assertIn(b"event: project.added\n", lines)
                    data_line = next(line for line in lines if line.startswith(b"data:"))
                    payload = json.loads(data_line.removeprefix(b"data:").strip())
                    self.assertEqual(payload["type"], "project.added")
                    self.assertEqual(payload["payload"]["project"]["name"], "first")
                finally:
                    connection.close()

                harness.register(str(second_root))
                connection, response = harness.open_sse(1)
                try:
                    self.assertEqual(response.status, 200)
                    lines = read_sse_event(response)
                    self.assertIn(b"id: 2\n", lines)
                    self.assertIn(b"event: project.added\n", lines)
                finally:
                    connection.close()

    def test_sse_heartbeat(self) -> None:
        with ServerHarness(sse_heartbeat_seconds=0.1) as harness:
            harness.login()
            connection, response = harness.open_sse(0)
            try:
                self.assertEqual(response.status, 200)
                self.assertTrue(read_heartbeat(response).startswith(b": heartbeat"))
            finally:
                connection.close()

    def test_sse_closes_when_session_expires(self) -> None:
        with ServerHarness(sse_heartbeat_seconds=0.1, session_idle_seconds=0.2) as harness:
            harness.login()
            connection, response = harness.open_sse(0)
            try:
                self.assertEqual(response.status, 200)
                lines = read_sse_event(response)
                self.assertIn(b"event: auth.expired\n", lines)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
