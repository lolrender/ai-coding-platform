from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .db import Database
from .security import AppError, canonical_project_path


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Project:
    id: str
    name: str
    path: str
    created_at: str
    last_opened_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "path": self.path,
            "created_at": self.created_at,
            "last_opened_at": self.last_opened_at,
        }


class ProjectStore:
    def __init__(self, database: Database) -> None:
        self.database = database

    def _from_row(self, row: sqlite3.Row) -> Project:
        return Project(
            id=row["id"],
            name=row["name"],
            path=row["path"],
            created_at=row["created_at"],
            last_opened_at=row["last_opened_at"],
        )

    def list(self) -> list[Project]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, name, path, created_at, last_opened_at
                FROM projects
                ORDER BY COALESCE(last_opened_at, created_at) DESC, name COLLATE NOCASE
                """
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def get(self, project_id: str) -> Project | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT id, name, path, created_at, last_opened_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
        return self._from_row(row) if row else None

    def _find_by_path(self, canonical_path: str) -> Project | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT id, name, path, created_at, last_opened_at FROM projects WHERE path = ?",
                (canonical_path,),
            ).fetchone()
        return self._from_row(row) if row else None

    def preview(self, raw_path: str) -> dict[str, object]:
        canonical = canonical_project_path(raw_path)
        existing = self._find_by_path(canonical.as_posix())
        return {
            "canonical_path": canonical.as_posix(),
            "name": canonical.name,
            "duplicate": existing is not None,
            "existing_project_id": existing.id if existing else None,
        }

    def add(self, raw_path: str, confirmed_path: str, confirm: bool) -> Project:
        if confirm is not True:
            raise AppError(400, "confirmation_required", "Explicit confirmation is required.")
        canonical = canonical_project_path(raw_path)
        if not isinstance(confirmed_path, str) or confirmed_path != canonical.as_posix():
            raise AppError(409, "confirmation_mismatch", "The confirmed path does not match the canonical project path.")
        existing = self._find_by_path(canonical.as_posix())
        if existing is not None:
            raise AppError(409, "project_already_registered", "That directory is already registered.")
        project = Project(
            id=uuid.uuid4().hex,
            name=canonical.name,
            path=canonical.as_posix(),
            created_at=utc_now(),
            last_opened_at=None,
        )
        try:
            with self.database.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO projects (id, name, path, created_at, last_opened_at)
                    VALUES (?, ?, ?, ?, NULL)
                    """,
                    (project.id, project.name, project.path, project.created_at),
                )
        except sqlite3.IntegrityError as exc:
            raise AppError(409, "project_already_registered", "That directory is already registered.") from exc
        return project

    def mark_opened(self, project_id: str) -> Project:
        opened_at = utc_now()
        with self.database.connect() as connection:
            cursor = connection.execute(
                "UPDATE projects SET last_opened_at = ? WHERE id = ?",
                (opened_at, project_id),
            )
            updated = cursor.rowcount
        if updated == 0:
            raise AppError(404, "project_not_found", "The project is not registered.")
        project = self.get(project_id)
        if project is None:
            raise AppError(404, "project_not_found", "The project is not registered.")
        return project

    def remove(self, project_id: str) -> Project:
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT id, name, path, created_at, last_opened_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise AppError(404, "project_not_found", "The project is not registered.")
            if connection.execute("SELECT 1 FROM tasks WHERE project_id = ? LIMIT 1", (project_id,)).fetchone():
                raise AppError(409, "project_has_tasks", "Projects with task history cannot be removed.")
            if connection.execute("SELECT 1 FROM checkpoints WHERE project_id = ? LIMIT 1", (project_id,)).fetchone():
                raise AppError(409, "project_has_checkpoints", "Projects with Git checkpoints cannot be removed.")
            connection.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return self._from_row(row)

    def require(self, project_id: str) -> Project:
        project = self.get(project_id)
        if project is None:
            raise AppError(404, "project_not_found", "The project is not registered.")
        return project
