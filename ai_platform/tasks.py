from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from .db import Database
from .events import Event, EventHub, EventStore
from .security import AppError

TASK_STATES = {
    "created", "planning", "awaiting_approval", "running", "paused", "cancelling",
    "recovery_required", "completed", "failed", "cancelled",
}
RUN_STATES = {
    "created", "starting", "planning", "awaiting_approval", "running", "paused",
    "cancelling", "recovery_required", "completed", "failed", "cancelled",
}
ACTIVE_RUN_STATES = {
    "created", "starting", "planning", "awaiting_approval", "running", "paused",
    "cancelling", "recovery_required",
}
RECOVERABLE_RUN_STATES = {
    "starting", "planning", "awaiting_approval", "running", "paused", "cancelling",
}
RUN_TRANSITIONS = {
    "created": {"starting", "planning", "cancelled"},
    "starting": {"planning", "failed", "cancelling", "recovery_required"},
    "planning": {
        "awaiting_approval", "running", "paused", "failed", "cancelling",
        "cancelled", "recovery_required",
    },
    "awaiting_approval": {
        "planning", "running", "paused", "failed", "cancelling", "cancelled",
        "recovery_required",
    },
    "running": {
        "awaiting_approval", "paused", "completed", "failed", "cancelling",
        "recovery_required",
    },
    "paused": {
        "starting", "planning", "failed", "cancelling", "cancelled", "recovery_required",
    },
    "cancelling": {"cancelled", "recovery_required"},
    "recovery_required": {"paused", "failed", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}
RUN_TASK_STATUS = {
    "created": "planning",
    "starting": "planning",
    "planning": "planning",
    "awaiting_approval": "awaiting_approval",
    "running": "running",
    "paused": "paused",
    "cancelling": "cancelling",
    "recovery_required": "recovery_required",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}
CONTEXT_KINDS = {
    "clarification", "plan", "decision", "progress", "files_changed",
    "command_result", "test_result", "outstanding_issue", "handoff",
}
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._~-]{1,128}$")
_ACTION_KIND = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_PROVIDER_KEY = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_AGENT_EVENT_TYPES = {
    "agent.plan", "agent.text", "agent.status", "agent.tool_activity",
    "agent.completed", "agent.error", "agent.session_lost",
}
_TASK_SELECT = "id, project_id, title, original_request, status, created_at, updated_at, revision"
_RUN_SELECT = (
    "id, task_id, project_id, attempt, status, provider_key, provider_session_id, model, "
    "metadata_json, created_at, started_at, ended_at, exit_code, error_code"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json(value: object) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AppError(400, "invalid_json", "The value must contain valid JSON data.") from exc


def _task(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": row["id"], "project_id": row["project_id"], "title": row["title"],
        "original_request": row["original_request"], "status": row["status"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "revision": int(row["revision"]),
    }


def _run(row: sqlite3.Row) -> dict[str, object]:
    return {
        "id": row["id"], "task_id": row["task_id"], "project_id": row["project_id"],
        "attempt": int(row["attempt"]), "status": row["status"],
        "provider_key": row["provider_key"], "provider_session_id": row["provider_session_id"],
        "model": row["model"], "metadata": json.loads(row["metadata_json"]),
        "created_at": row["created_at"], "started_at": row["started_at"],
        "ended_at": row["ended_at"], "exit_code": row["exit_code"], "error_code": row["error_code"],
    }


class TaskStore:
    def __init__(self, database: Database, events: EventStore, event_hub: EventHub) -> None:
        self.database = database
        self.events = events
        self.event_hub = event_hub

    def _notify(self, events: list[Event]) -> None:
        for event in events:
            self.event_hub.notify_persisted(event)

    def create_task(
        self, project_id: str, idempotency_key: str, title: str, original_request: str
    ) -> tuple[dict[str, object], bool]:
        if not isinstance(idempotency_key, str) or not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise AppError(400, "invalid_idempotency_key", "A valid Idempotency-Key is required.")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 256:
            raise AppError(400, "invalid_task_title", "The task title must contain 1 to 256 characters.")
        if not isinstance(original_request, str) or not original_request.strip() or len(original_request) > 32768:
            raise AppError(400, "invalid_task_request", "The task request must contain 1 to 32768 characters.")
        title = title.strip()
        request_hash = hashlib.sha256(_json({"title": title, "original_request": original_request}).encode("utf-8")).hexdigest()
        event: Event | None = None
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            project = connection.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()
            if project is None:
                raise AppError(404, "project_not_found", "The project is not registered.")
            existing = connection.execute(
                f"SELECT {_TASK_SELECT}, create_request_hash FROM tasks WHERE project_id = ? AND create_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["create_request_hash"] != request_hash:
                    raise AppError(409, "idempotency_key_conflict", "The Idempotency-Key was used with a different task request.")
                return _task(existing), False
            task_id = uuid.uuid4().hex
            now = _now()
            connection.execute(
                """INSERT INTO tasks
                   (id, project_id, create_key, create_request_hash, title, original_request,
                    status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'created', ?, ?)""",
                (task_id, project_id, idempotency_key, request_hash, title, original_request, now, now),
            )
            row = connection.execute(f"SELECT {_TASK_SELECT} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            event = self.events.append_in_transaction(
                connection, "task.created", {"task_id": task_id, "project_id": project_id}, task_id=task_id
            )
            result = _task(row)
        self._notify([event])
        return result, True

    def list_tasks(
        self,
        project_id: str,
        *,
        limit: int = 50,
        before_created_at: str | None = None,
        before_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise AppError(400, "invalid_limit", "The task page limit must be between 1 and 100.")
        if (before_created_at is None) != (before_id is None):
            raise AppError(400, "invalid_cursor", "Both cursor fields are required.")
        if before_id is not None and not self._valid_id(before_id):
            raise AppError(400, "invalid_cursor", "The task cursor is invalid.")
        if status is not None and (not isinstance(status, str) or status not in TASK_STATES):
            raise AppError(400, "invalid_task_status", "The task status filter is invalid.")
        with self.database.connect() as connection:
            if connection.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
                raise AppError(404, "project_not_found", "The project is not registered.")
            clauses = ["project_id = ?"]
            params: list[object] = [project_id]
            if status is not None:
                clauses.append("status = ?")
                params.append(status)
            if before_created_at is not None:
                clauses.append("(created_at < ? OR (created_at = ? AND id < ?))")
                params.extend((before_created_at, before_created_at, before_id))
            params.append(limit + 1)
            rows = connection.execute(
                f"SELECT {_TASK_SELECT} FROM tasks WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = None
        if has_more and page:
            next_cursor = {"created_at": page[-1]["created_at"], "id": page[-1]["id"]}
        return {"tasks": [_task(row) for row in page], "next_cursor": next_cursor}

    def get_task(self, task_id: str) -> dict[str, object]:
        with self.database.connect() as connection:
            row = connection.execute(f"SELECT {_TASK_SELECT} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise AppError(404, "task_not_found", "The task was not found.")
            latest = connection.execute(
                f"SELECT {_RUN_SELECT} FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (task_id,)
            ).fetchone()
        result = _task(row)
        result["latest_run"] = _run(latest) if latest is not None else None
        return result

    def create_run(self, task_id: str) -> dict[str, object]:
        events: list[Event] = []
        try:
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                task = connection.execute(f"SELECT {_TASK_SELECT} FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if task is None:
                    raise AppError(404, "task_not_found", "The task was not found.")
                latest = connection.execute(
                    f"SELECT {_RUN_SELECT} FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (task_id,)
                ).fetchone()
                if task["status"] == "completed":
                    raise AppError(409, "task_completed", "A completed task cannot be run again.")
                if latest is not None and latest["status"] in ACTIVE_RUN_STATES:
                    code = "paused_run_must_be_resumed" if latest["status"] == "paused" else "project_run_active"
                    raise AppError(409, code, "The task already has an active or uncertain run.")
                attempt = int(latest["attempt"]) + 1 if latest is not None else 1
                run_id = uuid.uuid4().hex
                now = _now()
                connection.execute(
                    "INSERT INTO runs(id, task_id, project_id, attempt, status, created_at) VALUES (?, ?, ?, ?, 'created', ?)",
                    (run_id, task_id, task["project_id"], attempt, now),
                )
                connection.execute(
                    "UPDATE tasks SET status = 'planning', updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (now, task_id),
                )
                events.append(self.events.append_in_transaction(
                    connection, "run.created", {"task_id": task_id, "run_id": run_id, "attempt": attempt},
                    task_id=task_id, run_id=run_id,
                ))
                if task["status"] != "planning":
                    events.append(self.events.append_in_transaction(
                        connection, "task.status_changed",
                        {"task_id": task_id, "run_id": run_id, "from": task["status"], "to": "planning"},
                        task_id=task_id, run_id=run_id,
                    ))
                row = connection.execute(f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)).fetchone()
                result = _run(row)
        except sqlite3.IntegrityError as exc:
            if "runs.project_id" in str(exc):
                raise AppError(409, "project_run_active", "Another active or uncertain run holds this project.") from exc
            raise
        self._notify(events)
        return result

    def get_run(self, run_id: str) -> dict[str, object]:
        with self.database.connect() as connection:
            row = connection.execute(f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise AppError(404, "run_not_found", "The run was not found.")
        return _run(row)

    def attach_provider_session(
        self,
        run_id: str,
        provider_key: str,
        provider_session_id: str,
        metadata: dict[str, object],
        *,
        transition_from: str | None = None,
    ) -> dict[str, object]:
        if not self._valid_id(run_id):
            raise AppError(400, "invalid_id", "The run identifier is invalid.")
        if not isinstance(provider_key, str) or not _PROVIDER_KEY.fullmatch(provider_key):
            raise AppError(400, "invalid_provider_key", "The provider identifier is invalid.")
        if not isinstance(provider_session_id, str) or not provider_session_id or len(provider_session_id) > 512:
            raise AppError(400, "invalid_provider_session", "The provider session identifier is invalid.")
        if not isinstance(metadata, dict):
            raise AppError(400, "invalid_provider_metadata", "Provider metadata must be a JSON object.")
        metadata_json = _json(metadata)
        if len(metadata_json.encode("utf-8")) > 32 * 1024:
            raise AppError(413, "provider_metadata_too_large", "Provider metadata is too large.")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise AppError(404, "run_not_found", "The run was not found.")
            latest = connection.execute(
                "SELECT id FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1",
                (row["task_id"],),
            ).fetchone()
            if latest["id"] != run_id:
                raise AppError(409, "historical_run_immutable", "Only the latest run can attach a provider session.")
            if row["status"] in {"completed", "failed", "cancelled", "recovery_required"}:
                raise AppError(409, "run_not_active", "A provider session cannot be attached to this run.")
            if transition_from is not None and transition_from != "starting":
                raise AppError(400, "invalid_run_transition", "Provider attachment may only complete the starting transition.")
            if transition_from is not None and row["status"] != transition_from:
                raise AppError(409, "state_conflict", "The run changed before its provider session was attached.")
            if row["provider_key"] is not None or row["provider_session_id"] is not None:
                raise AppError(409, "provider_session_already_attached", "A provider session is already attached to this run.")
            now = _now()
            target_status = "planning" if transition_from is not None else row["status"]
            started_at = (row["started_at"] or now) if transition_from is not None else row["started_at"]
            connection.execute(
                "UPDATE runs SET provider_key = ?, provider_session_id = ?, metadata_json = ?, "
                "status = ?, started_at = ? WHERE id = ? AND status = ?",
                (provider_key, provider_session_id, metadata_json, target_status, started_at, run_id, row["status"]),
            )
            events = [self.events.append_in_transaction(
                connection,
                "agent.session_attached",
                {"task_id": row["task_id"], "run_id": run_id, "provider_key": provider_key,
                 "provider_session_id": provider_session_id},
                task_id=row["task_id"],
                run_id=run_id,
            )]
            if transition_from is not None:
                events.append(self.events.append_in_transaction(
                    connection,
                    "run.status_changed",
                    {"task_id": row["task_id"], "run_id": run_id, "from": transition_from, "to": target_status},
                    task_id=row["task_id"],
                    run_id=run_id,
                ))
                task = connection.execute("SELECT status FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
                if task["status"] != RUN_TASK_STATUS[target_status]:
                    connection.execute(
                        "UPDATE tasks SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                        (RUN_TASK_STATUS[target_status], now, row["task_id"]),
                    )
                    events.append(self.events.append_in_transaction(
                        connection,
                        "task.status_changed",
                        {"task_id": row["task_id"], "run_id": run_id,
                         "from": task["status"], "to": RUN_TASK_STATUS[target_status]},
                        task_id=row["task_id"],
                        run_id=run_id,
                    ))
            result = _run(connection.execute(
                f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)
            ).fetchone())
        self._notify(events)
        return result

    def record_agent_event(
        self, run_id: str, event_type: str, payload: dict[str, object]
    ) -> Event:
        if event_type not in _AGENT_EVENT_TYPES:
            raise AppError(400, "invalid_agent_event", "The agent event type is not supported.")
        if not isinstance(payload, dict):
            raise AppError(400, "invalid_agent_event", "The agent event payload must be a JSON object.")
        payload_json = _json(payload)
        if len(payload_json.encode("utf-8")) > 64 * 1024:
            raise AppError(413, "agent_event_too_large", "The agent event is too large.")
        if not self._valid_id(run_id):
            raise AppError(400, "invalid_id", "The run identifier is invalid.")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT id, task_id, status FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise AppError(404, "run_not_found", "The run was not found.")
            latest = connection.execute(
                "SELECT id FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1",
                (row["task_id"],),
            ).fetchone()
            if latest["id"] != run_id:
                raise AppError(409, "historical_run_immutable", "Only the latest run can receive agent events.")
            if row["status"] in {"completed", "failed", "cancelled", "recovery_required"}:
                raise AppError(409, "run_not_active", "This run cannot receive agent events.")
            event = self.events.append_in_transaction(
                connection, event_type, payload, task_id=row["task_id"], run_id=run_id
            )
        self._notify([event])
        return event

    def list_runs(self, task_id: str) -> list[dict[str, object]]:
        with self.database.connect() as connection:
            if connection.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                raise AppError(404, "task_not_found", "The task was not found.")
            rows = connection.execute(
                f"SELECT {_RUN_SELECT} FROM runs WHERE task_id = ? ORDER BY attempt DESC", (task_id,)
            ).fetchall()
        return [_run(row) for row in rows]

    def transition_run(
        self,
        run_id: str,
        target: str,
        *,
        expected_status: str,
    ) -> dict[str, object]:
        return self._transition_run(run_id, target, expected_status=expected_status)

    def _transition_run(
        self,
        run_id: str,
        target: str,
        *,
        expected_status: str,
        reconciliation_reason: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(target, str) or target not in RUN_STATES:
            raise AppError(400, "invalid_run_status", "The run status is invalid.")
        if not isinstance(expected_status, str) or expected_status not in RUN_STATES:
            raise AppError(400, "invalid_run_status", "The expected run status is invalid.")
        events: list[Event] = []
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise AppError(404, "run_not_found", "The run was not found.")
            latest = connection.execute(
                "SELECT id FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (row["task_id"],)
            ).fetchone()
            if latest["id"] != run_id:
                raise AppError(409, "historical_run_immutable", "Only the latest run can change state.")
            current = row["status"]
            if current != expected_status:
                raise AppError(409, "state_conflict", "The run changed before this transition.")
            if target not in RUN_TRANSITIONS[current]:
                raise AppError(409, "invalid_run_transition", f"A run cannot move from {current} to {target}.")
            if current == "recovery_required" and not reconciliation_reason:
                raise AppError(409, "reconciliation_required", "An explicit reconciliation is required.")
            if reconciliation_reason is not None and current != "recovery_required":
                raise AppError(409, "reconciliation_not_applicable", "This run does not require reconciliation.")
            now = _now()
            started_at = now if target == "starting" and row["started_at"] is None else row["started_at"]
            ended_at = now if target in {"completed", "failed", "cancelled"} else row["ended_at"]
            connection.execute(
                "UPDATE runs SET status = ?, started_at = ?, ended_at = ? WHERE id = ? AND status = ?",
                (target, started_at, ended_at, run_id, current),
            )
            task_status = RUN_TASK_STATUS[target]
            task = connection.execute("SELECT status FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
            connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (task_status, now, row["task_id"]),
            )
            events.append(self.events.append_in_transaction(
                connection, "run.status_changed",
                {"task_id": row["task_id"], "run_id": run_id, "from": current, "to": target,
                 **({"reconciliation_reason": reconciliation_reason} if reconciliation_reason else {})},
                task_id=row["task_id"], run_id=run_id,
            ))
            if task["status"] != task_status:
                events.append(self.events.append_in_transaction(
                    connection, "task.status_changed",
                    {"task_id": row["task_id"], "run_id": run_id, "from": task["status"], "to": task_status},
                    task_id=row["task_id"], run_id=run_id,
                ))
            result_row = connection.execute(f"SELECT {_RUN_SELECT} FROM runs WHERE id = ?", (run_id,)).fetchone()
            result = _run(result_row)
        self._notify(events)
        return result

    def reconcile_run(self, run_id: str, target: str, *, expected_status: str, reason: str) -> dict[str, object]:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1024:
            raise AppError(400, "reconciliation_reason_required", "A bounded reconciliation reason is required.")
        return self._transition_run(
            run_id, target, expected_status=expected_status,
            reconciliation_reason=reason.strip(),
        )

    def append_context(
        self, task_id: str, kind: str, content: dict[str, object], run_id: str | None = None
    ) -> dict[str, object]:
        if not isinstance(kind, str) or kind not in CONTEXT_KINDS:
            raise AppError(400, "invalid_context_kind", "The task context kind is invalid.")
        if not self._valid_id(task_id) or (run_id is not None and not self._valid_id(run_id)):
            raise AppError(400, "invalid_id", "The task or run identifier is invalid.")
        if not isinstance(content, dict):
            raise AppError(400, "invalid_context", "Task context content must be a JSON object.")
        content_json = _json(content)
        if len(content_json.encode("utf-8")) > 64 * 1024:
            raise AppError(413, "context_too_large", "Task context content is too large.")
        events: list[Event] = []
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                raise AppError(404, "task_not_found", "The task was not found.")
            if run_id is not None and connection.execute(
                "SELECT 1 FROM runs WHERE id = ? AND task_id = ?", (run_id, task_id)
            ).fetchone() is None:
                raise AppError(404, "run_not_found", "The run does not belong to this task.")
            version = int(connection.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM task_context WHERE task_id = ?", (task_id,)
            ).fetchone()[0])
            now = _now()
            cursor = connection.execute(
                "INSERT INTO task_context(task_id, run_id, version, kind, content_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, run_id, version, kind, content_json, now),
            )
            item_id = int(cursor.lastrowid)
            events.append(self.events.append_in_transaction(
                connection, "task.context_added", {"task_id": task_id, "run_id": run_id, "version": version, "kind": kind},
                task_id=task_id, run_id=run_id,
            ))
            result = {"id": item_id, "task_id": task_id, "run_id": run_id, "version": version,
                      "kind": kind, "content": json.loads(content_json), "created_at": now}
        self._notify(events)
        return result

    def list_context(self, task_id: str, *, after_version: int = 0, limit: int = 100) -> dict[str, object]:
        if not isinstance(after_version, int) or isinstance(after_version, bool) or after_version < 0:
            raise AppError(400, "invalid_context_cursor", "The context cursor is invalid.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise AppError(400, "invalid_limit", "The context page limit must be between 1 and 200.")
        with self.database.connect() as connection:
            if connection.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                raise AppError(404, "task_not_found", "The task was not found.")
            rows = connection.execute(
                """SELECT id, task_id, run_id, version, kind, content_json, created_at FROM task_context
                   WHERE task_id = ? AND version > ? ORDER BY version LIMIT ?""",
                (task_id, after_version, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        page = rows[:limit]
        items = [{"id": int(row["id"]), "task_id": row["task_id"], "run_id": row["run_id"],
                  "version": int(row["version"]), "kind": row["kind"],
                  "content": json.loads(row["content_json"]), "created_at": row["created_at"]}
                 for row in page]
        return {"items": items, "next_version": items[-1]["version"] if has_more and items else None}

    def create_approval_request(
        self, run_id: str, action_id: str, action_kind: str, action: dict[str, object]
    ) -> dict[str, object]:
        if not isinstance(action_id, str) or not 1 <= len(action_id) <= 256:
            raise AppError(400, "invalid_action_id", "The action identifier is invalid.")
        if not isinstance(action_kind, str) or not _ACTION_KIND.fullmatch(action_kind):
            raise AppError(400, "invalid_action_kind", "The action kind is invalid.")
        if not isinstance(action, dict):
            raise AppError(400, "invalid_action", "The approval action must be a JSON object.")
        action_json = _json(action)
        if len(action_json.encode("utf-8")) > 32 * 1024:
            raise AppError(413, "action_too_large", "The approval action is too large.")
        action_hash = hashlib.sha256(action_json.encode("utf-8")).hexdigest()
        approval_id = uuid.uuid4().hex
        event: Event | None = None
        try:
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                run = connection.execute("SELECT id, task_id, status FROM runs WHERE id = ?", (run_id,)).fetchone()
                if run is None:
                    raise AppError(404, "run_not_found", "The run was not found.")
                if run["status"] != "awaiting_approval":
                    raise AppError(409, "run_not_awaiting_approval", "The run is not awaiting approval.")
                now = _now()
                connection.execute(
                    """INSERT INTO approval_requests
                       (id, task_id, run_id, action_id, action_kind, action_json, action_hash, requested_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (approval_id, run["task_id"], run_id, action_id, action_kind, action_json, action_hash, now),
                )
                event = self.events.append_in_transaction(
                    connection, "approval.requested",
                    {"task_id": run["task_id"], "run_id": run_id, "approval_id": approval_id,
                     "action_id": action_id, "action_kind": action_kind, "action_hash": action_hash},
                    task_id=run["task_id"], run_id=run_id,
                )
                result = {"id": approval_id, "task_id": run["task_id"], "run_id": run_id,
                          "action_id": action_id, "action_kind": action_kind, "action": action,
                          "action_hash": action_hash, "requested_at": now, "decision": None}
        except sqlite3.IntegrityError as exc:
            if "approval_requests.run_id, approval_requests.action_id" in str(exc):
                raise AppError(409, "duplicate_action_id", "This action identifier was already requested in the run.") from exc
            raise
        self._notify([event])
        return result

    def list_approvals(self, run_id: str) -> list[dict[str, object]]:
        with self.database.connect() as connection:
            if connection.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None:
                raise AppError(404, "run_not_found", "The run was not found.")
            rows = connection.execute(
                """SELECT a.id, a.task_id, a.run_id, a.action_id, a.action_kind, a.action_json,
                          a.action_hash, a.requested_at, d.decision, d.scope, d.actor, d.decided_at
                   FROM approval_requests a LEFT JOIN approval_decisions d ON d.approval_id = a.id
                   WHERE a.run_id = ? ORDER BY a.rowid""",
                (run_id,),
            ).fetchall()
        return [{"id": row["id"], "task_id": row["task_id"], "run_id": row["run_id"],
                 "action_id": row["action_id"], "action_kind": row["action_kind"],
                 "action": json.loads(row["action_json"]), "action_hash": row["action_hash"],
                 "requested_at": row["requested_at"], "decision": row["decision"],
                 "scope": row["scope"], "actor": row["actor"], "decided_at": row["decided_at"]}
                for row in rows]

    def decide_approval(
        self, approval_id: str, decision: str, *, scope: str = "once", actor: str = "local_user"
    ) -> dict[str, object]:
        if not isinstance(decision, str) or decision not in {"approved", "rejected"}:
            raise AppError(400, "invalid_approval_decision", "The approval decision must be approved or rejected.")
        if not isinstance(scope, str) or scope != "once":
            raise AppError(400, "invalid_approval_scope", "Only one-time approval decisions are supported.")
        if not isinstance(actor, str) or not actor or len(actor) > 64:
            raise AppError(400, "invalid_approval_actor", "The approval actor is invalid.")
        event: Event | None = None
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            request = connection.execute(
                "SELECT id, task_id, run_id FROM approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
            if request is None:
                raise AppError(404, "approval_not_found", "The approval request was not found.")
            if connection.execute("SELECT 1 FROM approval_decisions WHERE approval_id = ?", (approval_id,)).fetchone():
                raise AppError(409, "approval_already_decided", "This approval request already has a decision.")
            now = _now()
            connection.execute(
                """INSERT INTO approval_decisions
                   (approval_id, task_id, run_id, decision, scope, actor, decided_at)
                   VALUES (?, ?, ?, ?, 'once', ?, ?)""",
                (approval_id, request["task_id"], request["run_id"], decision, actor, now),
            )
            event = self.events.append_in_transaction(
                connection, "approval.decided",
                {"task_id": request["task_id"], "run_id": request["run_id"],
                 "approval_id": approval_id, "decision": decision, "scope": "once"},
                task_id=request["task_id"], run_id=request["run_id"],
            )
            result = {"approval_id": approval_id, "task_id": request["task_id"],
                      "run_id": request["run_id"], "decision": decision, "scope": "once",
                      "actor": actor, "decided_at": now}
        self._notify([event])
        return result

    def list_task_events(self, task_id: str, *, after: int = 0, limit: int = 100) -> dict[str, object]:
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise AppError(400, "invalid_event_cursor", "The event cursor must be a non-negative integer.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise AppError(400, "invalid_limit", "The event page limit must be between 1 and 200.")
        if not self._task_exists(task_id):
            raise AppError(404, "task_not_found", "The task was not found.")
        rows = self.events.list_task_after(task_id, after, limit + 1)
        has_more = len(rows) > limit
        page = rows[:limit]
        return {
            "events": [self._event_dict(event) for event in page],
            "next_after": page[-1].id if has_more and page else None,
        }

    def reconcile_startup(self) -> int:
        events: list[Event] = []
        recovered = 0
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"SELECT {_RUN_SELECT} FROM runs WHERE status IN ({','.join('?' for _ in RECOVERABLE_RUN_STATES)}) "
                "ORDER BY task_id, attempt",
                tuple(sorted(RECOVERABLE_RUN_STATES)),
            ).fetchall()
            affected_tasks: set[str] = set()
            now = _now()
            for row in rows:
                connection.execute("UPDATE runs SET status = 'recovery_required' WHERE id = ?", (row["id"],))
                events.append(self.events.append_in_transaction(
                    connection, "run.recovery_required",
                    {"task_id": row["task_id"], "run_id": row["id"], "previous_status": row["status"]},
                    task_id=row["task_id"], run_id=row["id"],
                ))
                affected_tasks.add(str(row["task_id"]))
                recovered += 1
            for task_id in affected_tasks:
                latest = connection.execute(
                    "SELECT id, status FROM runs WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (task_id,)
                ).fetchone()
                if latest is None:
                    continue
                task = connection.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
                target = RUN_TASK_STATUS[latest["status"]]
                if task["status"] != target:
                    connection.execute(
                        "UPDATE tasks SET status = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                        (target, now, task_id),
                    )
                    events.append(self.events.append_in_transaction(
                        connection, "task.status_changed",
                        {"task_id": task_id, "run_id": latest["id"], "from": task["status"], "to": target},
                        task_id=task_id, run_id=latest["id"],
                    ))
        self._notify(events)
        return recovered

    def _task_exists(self, task_id: str) -> bool:
        with self.database.connect() as connection:
            return connection.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is not None

    @staticmethod
    def _valid_id(value: str) -> bool:
        return isinstance(value, str) and len(value) == 32 and all(char in "0123456789abcdef" for char in value)

    @staticmethod
    def _event_dict(event: Event) -> dict[str, object]:
        return {"id": event.id, "type": event.type, "payload": event.payload, "created_at": event.created_at}
