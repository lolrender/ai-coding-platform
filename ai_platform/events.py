from __future__ import annotations

import json
import queue
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone

from .db import Database
from .security import AppError

REPLAY_LIMIT = 1000


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    type: str
    payload: dict[str, object]
    created_at: str


@dataclass(slots=True, eq=False)
class Subscriber:
    queue: "queue.Queue[Event | None]"
    last_id: int


class EventStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def append(self, event_type: str, payload: dict[str, object]) -> Event:
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self.append_in_transaction(connection, event_type, payload)

    def append_in_transaction(
        self,
        connection: sqlite3.Connection,
        event_type: str,
        payload: dict[str, object],
        *,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> Event:
        if not connection.in_transaction:
            raise RuntimeError("append_in_transaction requires an active database transaction")
        created_at = utc_now()
        payload_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        cursor = connection.execute(
            "INSERT INTO events (type, payload_json, created_at, task_id, run_id) VALUES (?, ?, ?, ?, ?)",
            (event_type, payload_json, created_at, task_id, run_id),
        )
        return Event(id=int(cursor.lastrowid), type=event_type, payload=payload, created_at=created_at)

    def list_task_after(self, task_id: str, after_id: int, limit: int = REPLAY_LIMIT) -> list[Event]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id, type, payload_json, created_at FROM events
                   WHERE task_id = ? AND id > ? ORDER BY id ASC LIMIT ?""",
                (task_id, after_id, limit),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def list_run_after(self, run_id: str, after_id: int, limit: int = REPLAY_LIMIT) -> list[Event]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """SELECT id, type, payload_json, created_at FROM events
                   WHERE run_id = ? AND id > ? ORDER BY id ASC LIMIT ?""",
                (run_id, after_id, limit),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def _from_row(self, row: sqlite3.Row) -> Event:
        return Event(
            id=int(row["id"]),
            type=row["type"],
            payload=json.loads(row["payload_json"]),
            created_at=row["created_at"],
        )

    def list_after(self, last_id: int, limit: int = REPLAY_LIMIT) -> list[Event]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, type, payload_json, created_at
                FROM events
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (last_id, limit),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def max_id(self) -> int:
        with self.database.connect() as connection:
            row = connection.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM events").fetchone()
        return int(row["max_id"])


class EventHub:
    def __init__(self, store: EventStore, max_clients: int, heartbeat_seconds: float) -> None:
        self.store = store
        self.max_clients = max_clients
        self.heartbeat_seconds = heartbeat_seconds
        self._subscribers: set[Subscriber] = set()
        self._lock = threading.Lock()
        self._closed = False

    def subscribe(self, last_event_id: int) -> Subscriber:
        with self._lock:
            if self._closed:
                raise AppError(503, "events_unavailable", "The event stream is shutting down.")
            if len(self._subscribers) >= self.max_clients:
                raise AppError(429, "too_many_sse_clients", "Too many event stream clients are connected.")
            last_id = min(max(0, last_event_id), self.store.max_id())
            subscriber = Subscriber(queue=queue.Queue(maxsize=REPLAY_LIMIT), last_id=last_id)
            replay = self.store.list_after(last_id, REPLAY_LIMIT + 1)
            if len(replay) > REPLAY_LIMIT:
                newest = self.store.max_id()
                gap = Event(
                    id=newest,
                    type="events.gap",
                    payload={"reason": "replay_limit", "last_event_id": last_id},
                    created_at=utc_now(),
                )
                subscriber.last_id = newest
                subscriber.queue.put_nowait(gap)
            else:
                for event in replay:
                    subscriber.queue.put_nowait(event)
                    subscriber.last_id = event.id
            self._subscribers.add(subscriber)
            return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event_type: str, payload: dict[str, object]) -> Event:
        event = self.store.append(event_type, payload)
        self.notify_persisted(event)
        return event

    def notify_persisted(self, event: Event) -> None:
        with self._lock:
            if self._closed:
                return
            dropped: list[Subscriber] = []
            for subscriber in self._subscribers:
                if event.id <= subscriber.last_id:
                    continue
                # Notifications can arrive out of order; persisted rows define delivery order.
                pending = self.store.list_after(subscriber.last_id, REPLAY_LIMIT + 1)
                for persisted in pending:
                    try:
                        subscriber.queue.put_nowait(persisted)
                        subscriber.last_id = persisted.id
                    except queue.Full:
                        dropped.append(subscriber)
                        break
            for subscriber in dropped:
                self._subscribers.discard(subscriber)
                while True:
                    try:
                        subscriber.queue.get_nowait()
                    except queue.Empty:
                        break
                subscriber.queue.put_nowait(None)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = list(self._subscribers)
            self._subscribers.clear()
            for subscriber in subscribers:
                while True:
                    try:
                        subscriber.queue.get_nowait()
                    except queue.Empty:
                        break
                subscriber.queue.put_nowait(None)
