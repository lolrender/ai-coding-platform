from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import threading
import traceback
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import Config
from .db import Database
from .events import EventHub, EventStore
from .files import ProjectFiles
from .projects import ProjectStore
from .tasks import TaskStore
from .security import (
    AppError,
    SessionStore,
    security_headers,
    validate_host,
    validate_origin,
)
from .sse import event_stream
from . import git_service
from .workspaces import WorkspaceService
from .checkpoints import CheckpointService
from .checkpoint_restore import CheckpointRestoreService
from .opencode_runtime_manager import OpenCodeRuntimeManager
from .opencode_runtime import OpenCodeRuntimeError

PROJECT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})(?:/(files|file|open))?$")
FILE_STAT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/file/stat$")
GIT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/git/(status|log|diff)$")
PROJECT_TASKS_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/tasks$")
CHECKPOINTS_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/checkpoints$")
CHECKPOINT_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/checkpoints/([0-9a-f]{32})$")
CHECKPOINT_RESTORE_PREVIEW_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/checkpoints/([0-9a-f]{32})/restore-preview$")
CHECKPOINT_RESTORE_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/checkpoints/([0-9a-f]{32})/restore$")
RESTORE_OPERATIONS_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/restore-operations$")
WORKSPACE_CREATE_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces$")
WORKSPACE_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})$")
WORKSPACE_REVIEW_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})/review$")
WORKSPACE_APPLY_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})/apply$")
WORKSPACE_FINALIZE_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})/finalize$")
WORKSPACE_CHANGES_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})/changes$")
WORKSPACE_RECOVERY_ROUTE = re.compile(r"^/api/projects/([0-9a-f]{32})/workspaces/([0-9a-f]{32})/recovery$")
TASK_ROUTE = re.compile(r"^/api/tasks/([0-9a-f]{32})$")
TASK_RUNS_ROUTE = re.compile(r"^/api/tasks/([0-9a-f]{32})/runs$")
TASK_CONTEXT_ROUTE = re.compile(r"^/api/tasks/([0-9a-f]{32})/context$")
TASK_EVENTS_ROUTE = re.compile(r"^/api/tasks/([0-9a-f]{32})/events$")
RUN_ROUTE = re.compile(r"^/api/runs/([0-9a-f]{32})$")
RUN_APPROVALS_ROUTE = re.compile(r"^/api/runs/([0-9a-f]{32})/approvals$")
RUN_RUNTIME_ROUTE = re.compile(r"^/api/runs/([0-9a-f]{32})/runtime$")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/api.js": ("api.js", "text/javascript; charset=utf-8"),
    "/task-panel.js": ("task-panel.js", "text/javascript; charset=utf-8"),
    "/styles/task-panel.css": ("styles/task-panel.css", "text/css; charset=utf-8"),
    "/styles/base.css": ("styles/base.css", "text/css; charset=utf-8"),
    "/styles/layout.css": ("styles/layout.css", "text/css; charset=utf-8"),
    "/styles/theme-dark.css": ("styles/theme-dark.css", "text/css; charset=utf-8"),
    "/vendor/codemirror/codemirror.js": ("vendor/codemirror/codemirror.js", "text/javascript; charset=utf-8"),
    "/vendor/codemirror/codemirror.css": ("vendor/codemirror/codemirror.css", "text/css; charset=utf-8"),
    "/vendor/codemirror/python.js": ("vendor/codemirror/python.js", "text/javascript; charset=utf-8"),
    "/vendor/codemirror/javascript.js": ("vendor/codemirror/javascript.js", "text/javascript; charset=utf-8"),
    "/vendor/codemirror/LICENSE": ("vendor/codemirror/LICENSE", "text/plain; charset=utf-8"),
    "/vendor/codemirror/AUTHORS": ("vendor/codemirror/AUTHORS", "text/plain; charset=utf-8"),
    "/vendor/MANIFEST.json": ("vendor/MANIFEST.json", "application/json; charset=utf-8"),
}


class PlatformHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True
    request_queue_size = 32

    def __init__(
        self,
        server_address: tuple[str, int],
        config: Config,
        auth: SessionStore,
        database: Database,
        projects: ProjectStore,
        event_store: EventStore,
        event_hub: EventHub,
        tasks: TaskStore,
        workspaces: WorkspaceService,
        checkpoints: CheckpointService,
        checkpoint_restore: CheckpointRestoreService,
        runtime_manager: OpenCodeRuntimeManager,
        lock_fd: int,
    ) -> None:
        self.config = config
        self.auth = auth
        self.database = database
        self.projects = projects
        self.event_store = event_store
        self.event_hub = event_hub
        self.tasks = tasks
        self.workspaces = workspaces
        self.checkpoints = checkpoints
        self.checkpoint_restore = checkpoint_restore
        self.runtime_manager = runtime_manager
        self._lock_fd = lock_fd
        self._stop_lock = threading.Lock()
        self._serve_started = threading.Event()
        self._stopped = False
        super().__init__(server_address, PlatformRequestHandler)

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self._serve_started.set()
        super().serve_forever(poll_interval)

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        self.runtime_manager.close_all()
        self.event_hub.close()
        if self._serve_started.is_set():
            self.shutdown()
        self.server_close()
        self._release_lock()

    def _release_lock(self) -> None:
        if self._lock_fd < 0:
            return
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(self._lock_fd)
            self._lock_fd = -1


class PlatformRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AI-Platform"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self.server.config.request_timeout_seconds)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def _dispatch(self, method: str) -> None:
        self._response_started = False
        try:
            self.connection.settimeout(self.server.config.request_timeout_seconds)
            self._validate_target()
            self._route(method)
        except AppError as exc:
            self._send_error(exc)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            traceback.print_exc()
            self._send_error(
                AppError(500, "internal_error", "The server encountered an unexpected error.")
            )
            self.close_connection = True

    def _validate_target(self) -> None:
        if len(self.path) > self.server.config.max_url_length:
            raise AppError(414, "url_too_long", "The request URL is too long.")
        try:
            parsed = urlsplit(self.path)
        except ValueError as exc:
            raise AppError(400, "invalid_request_target", "The request target is invalid.") from exc
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            raise AppError(400, "invalid_request_target", "Only origin-form request targets are allowed.")
        try:
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=20)
        except ValueError as exc:
            raise AppError(400, "invalid_query", "The request query is invalid.") from exc
        self._parsed = parsed
        self._query_values = query
        self._session = None
        validate_host(self.headers.get("Host"), self.server.server_address[1])

    def _route(self, method: str) -> None:
        path = self._parsed.path
        if path in STATIC_FILES:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._serve_static(path)
            return

        if path == "/api/auth/status" and method == "GET":
            session = self._current_session()
            self._send_json(200, {"authenticated": session is not None})
            return

        if path == "/api/auth/check" and method == "POST":
            self._require_origin()
            self._handle_auth_check()
            return

        if path == "/api/bootstrap" and method == "GET":
            self._require_auth()
            self._handle_bootstrap()
            return

        if path == "/api/projects" and method == "GET":
            self._require_auth()
            self._send_json(200, {"projects": [project.to_dict() for project in self.server.projects.list()]})
            return

        if path == "/api/projects" and method == "POST":
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_project_add()
            return

        if path == "/api/projects/preview" and method == "POST":
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_project_preview()
            return

        if path == "/api/events" and method == "GET":
            self._require_auth()
            self._handle_events()
            return

        project_tasks = PROJECT_TASKS_ROUTE.match(path)
        if project_tasks:
            project_id = project_tasks.group(1)
            if method == "GET":
                self._require_auth()
                self._handle_task_list(project_id)
                return
            if method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_task_create(project_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        task_runs = TASK_RUNS_ROUTE.match(path)
        if task_runs:
            task_id = task_runs.group(1)
            if method == "GET":
                self._require_auth()
                self._send_json(200, {"runs": self.server.tasks.list_runs(task_id)})
                return
            if method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_run_create(task_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        task_context = TASK_CONTEXT_ROUTE.match(path)
        if task_context:
            task_id = task_context.group(1)
            if method == "GET":
                self._require_auth()
                self._handle_context_list(task_id)
                return
            if method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_context_append(task_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        task_events = TASK_EVENTS_ROUTE.match(path)
        if task_events:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._handle_task_events(task_events.group(1))
            return

        run_approvals = RUN_APPROVALS_ROUTE.match(path)
        if run_approvals:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._send_json(200, {"approvals": self.server.tasks.list_approvals(run_approvals.group(1))})
            return

        run_runtime = RUN_RUNTIME_ROUTE.match(path)
        if run_runtime:
            run_id = run_runtime.group(1)
            self._reject_unknown_query(set())
            if method == "GET":
                self._require_auth()
                self._handle_runtime_status(run_id)
                return
            if method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_runtime_start(run_id)
                return
            if method == "DELETE":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_runtime_stop(run_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        run_route = RUN_ROUTE.match(path)
        if run_route:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._send_json(200, {"run": self.server.tasks.get_run(run_route.group(1))})
            return

        task_route = TASK_ROUTE.match(path)
        if task_route:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._send_json(200, {"task": self.server.tasks.get_task(task_route.group(1))})
            return

        stat_route = FILE_STAT_ROUTE.match(path)
        if stat_route:
            project_id = stat_route.group(1)
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._handle_file_stat(project_id)
            return

        git_route = GIT_ROUTE.match(path)
        if git_route:
            project_id, gsub = git_route.groups()
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._handle_git(project_id, gsub)
            return

        checkpoints_route = CHECKPOINTS_ROUTE.match(path)
        if checkpoints_route:
            project_id = checkpoints_route.group(1)
            if method == "GET":
                self._require_auth()
                self._reject_unknown_query(set())
                self._send_json(200, {"checkpoints": self.server.checkpoints.list(project_id)})
                return
            if method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._reject_unknown_query(set())
                payload = self._read_json()
                if payload:
                    raise AppError(400, "invalid_checkpoint", "The checkpoint creation body must be an empty JSON object.")
                self._send_json(201, self.server.checkpoints.create(project_id))
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        checkpoint_restore_preview = CHECKPOINT_RESTORE_PREVIEW_ROUTE.match(path)
        if checkpoint_restore_preview:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._reject_unknown_query(set())
            payload = self._read_json()
            if set(payload) != {"selected_paths", "overwrite_conflicts"}:
                raise AppError(400, "invalid_restore_preview", "The preview body must contain selected_paths and overwrite_conflicts.")
            project_id, checkpoint_id = checkpoint_restore_preview.groups()
            preview = self.server.checkpoint_restore.preview(
                project_id, checkpoint_id, payload["selected_paths"], payload["overwrite_conflicts"]
            )
            self._send_json(200, preview)
            return

        checkpoint_restore = CHECKPOINT_RESTORE_ROUTE.match(path)
        if checkpoint_restore:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._reject_unknown_query(set())
            payload = self._read_json()
            if set(payload) != {"preview_token", "confirm", "overwrite_conflicts"}:
                raise AppError(400, "invalid_restore", "The restore body must contain preview_token, confirm, and overwrite_conflicts.")
            project_id, checkpoint_id = checkpoint_restore.groups()
            result = self.server.checkpoint_restore.execute(
                project_id, checkpoint_id,
                payload["preview_token"], payload["confirm"], payload["overwrite_conflicts"],
            )
            self._send_json(200, result)
            return

        restore_operations_route = RESTORE_OPERATIONS_ROUTE.match(path)
        if restore_operations_route:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._reject_unknown_query(set())
            operations = self.server.checkpoint_restore.list_recovery_operations(restore_operations_route.group(1))
            self._send_json(200, {"operations": operations})
            return

        checkpoint_route = CHECKPOINT_ROUTE.match(path)
        if checkpoint_route:
            if method != "GET":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_auth()
            self._reject_unknown_query(set())
            self._send_json(200, self.server.checkpoints.get(*checkpoint_route.groups()))
            return

        workspace_create = WORKSPACE_CREATE_ROUTE.match(path)
        if workspace_create:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_workspace_create(workspace_create.group(1))
            return

        workspace_review = WORKSPACE_REVIEW_ROUTE.match(path)
        if workspace_review:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_workspace_review(*workspace_review.groups())
            return

        workspace_apply = WORKSPACE_APPLY_ROUTE.match(path)
        if workspace_apply:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_workspace_apply(*workspace_apply.groups())
            return

        workspace_finalize = WORKSPACE_FINALIZE_ROUTE.match(path)
        if workspace_finalize:
            if method != "POST":
                raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")
            self._require_origin()
            self._require_auth()
            self._require_csrf()
            self._handle_workspace_finalize(*workspace_finalize.groups())
            return

        workspace_route = WORKSPACE_ROUTE.match(path)
        if workspace_route:
            project_id, run_id = workspace_route.groups()
            if method == "GET":
                self._require_auth()
                self._handle_workspace_get(project_id, run_id)
                return
            if method == "DELETE":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_workspace_discard(project_id, run_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        workspace_changes = WORKSPACE_CHANGES_ROUTE.match(path)
        if workspace_changes:
            project_id, run_id = workspace_changes.groups()
            if method == "GET":
                self._require_auth()
                self._handle_workspace_changes(project_id, run_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        workspace_recovery = WORKSPACE_RECOVERY_ROUTE.match(path)
        if workspace_recovery:
            project_id, run_id = workspace_recovery.groups()
            if method == "GET":
                self._require_auth()
                self._handle_workspace_recovery(project_id, run_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        route = PROJECT_ROUTE.match(path)
        if route:
            project_id, suffix = route.groups()
            if suffix == "files" and method == "GET":
                self._require_auth()
                self._handle_directory(project_id)
                return
            if suffix == "file" and method == "GET":
                self._require_auth()
                self._handle_file(project_id)
                return
            if suffix == "file" and method == "PUT":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_file_put(project_id)
                return
            if suffix == "open" and method == "POST":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_project_open(project_id)
                return
            if suffix is None and method == "DELETE":
                self._require_origin()
                self._require_auth()
                self._require_csrf()
                self._handle_project_remove(project_id)
                return
            raise AppError(405, "method_not_allowed", "That method is not allowed for this resource.")

        raise AppError(404, "not_found", "The requested resource was not found.")

    def _current_session(self):
        cookie_header = self.headers.get("Cookie")
        if not cookie_header:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(cookie_header)
        except CookieError:
            return None
        morsel = cookies.get("ai_platform_session")
        if morsel is None:
            return None
        return self.server.auth.get(morsel.value)

    def _require_auth(self) -> None:
        self._session = self._current_session()
        if self._session is None:
            raise AppError(401, "authentication_required", "Log in with the startup token.")

    def _require_csrf(self) -> None:
        token = self.headers.get("X-CSRF-Token")
        if self._session is None or not self.server.auth.csrf_matches(self._session, token):
            raise AppError(403, "csrf_rejected", "The CSRF token is missing or invalid.")

    def _require_origin(self) -> None:
        validate_origin(self.headers.get("Origin"), self.server.server_address[1])

    def _query_value(self, name: str, default: str = "") -> str:
        values = self._query_values.get(name)
        if not values:
            return default
        if len(values) != 1:
            raise AppError(400, "invalid_query", f"The '{name}' query parameter must appear once.")
        return values[0]

    def _reject_unknown_query(self, allowed: set[str]) -> None:
        unknown = set(self._query_values) - allowed
        if unknown:
            raise AppError(400, "invalid_query", "The request contains an unsupported query parameter.")

    @staticmethod
    def _query_int(value: str, name: str) -> int:
        if not value.isdigit() or len(value) > 18:
            raise AppError(400, "invalid_query", f"The '{name}' query parameter must be a non-negative integer.")
        return int(value)

    def _read_json(self) -> dict[str, object]:
        if self.headers.get("Transfer-Encoding"):
            raise AppError(400, "unsupported_transfer_encoding", "Transfer-Encoding is not supported.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1:
            raise AppError(411, "content_length_required", "A single Content-Length header is required.")
        try:
            length = int(lengths[0])
        except ValueError as exc:
            raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.") from exc
        if length < 0:
            raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.")
        if length > self.server.config.max_json_body:
            raise AppError(413, "body_too_large", "The request body is too large.")
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise AppError(415, "unsupported_media_type", "The request body must be application/json.")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise AppError(400, "incomplete_body", "The request body was incomplete.")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(400, "invalid_json", "The request body is not valid JSON.") from exc
        if not isinstance(payload, dict):
            raise AppError(400, "invalid_json", "The request body must be a JSON object.")
        return payload

    def _read_save_body(self) -> dict[str, object]:
        if self.headers.get("Transfer-Encoding"):
            raise AppError(400, "unsupported_transfer_encoding", "Transfer-Encoding is not supported.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1:
            raise AppError(411, "content_length_required", "A single Content-Length header is required.")
        try:
            length = int(lengths[0])
        except ValueError as exc:
            raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.") from exc
        if length < 0:
            raise AppError(400, "invalid_content_length", "The Content-Length header is invalid.")
        if length > self.server.config.max_save_body:
            raise AppError(413, "body_too_large", "The request body is too large.")
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise AppError(415, "unsupported_media_type", "The request body must be application/json.")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise AppError(400, "incomplete_body", "The request body was incomplete.")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(400, "invalid_json", "The request body is not valid JSON.") from exc
        if not isinstance(payload, dict):
            raise AppError(400, "invalid_json", "The request body must be a JSON object.")
        return payload

    def _handle_auth_check(self) -> None:
        payload = self._read_json()
        token = payload.get("token")
        if not isinstance(token, str) or not token or len(token) > 512:
            raise AppError(400, "token_required", "A startup token is required.")
        session = self.server.auth.exchange_startup_token(token.strip())
        self._send_json(
            200,
            {"authenticated": True, "csrf_token": session.csrf_token},
            extra_headers={"Set-Cookie": self.server.auth.cookie_header(session)},
        )

    def _handle_bootstrap(self) -> None:
        self._send_json(
            200,
            {
                "version": __version__,
                "csrf_token": self._session.csrf_token,
                "projects": [project.to_dict() for project in self.server.projects.list()],
                "limits": {
                    "max_file_bytes": self.server.config.max_file_bytes,
                    "max_dir_entries": self.server.config.max_dir_entries,
                    "max_path_length": self.server.config.max_path_length,
                },
            },
        )

    def _handle_project_preview(self) -> None:
        payload = self._read_json()
        raw_path = payload.get("path")
        if not isinstance(raw_path, str):
            raise AppError(400, "project_path_required", "A project path is required.")
        self._send_json(200, self.server.projects.preview(raw_path))

    def _handle_project_add(self) -> None:
        payload = self._read_json()
        project = self.server.projects.add(
            payload.get("path"),
            payload.get("confirmed_path"),
            payload.get("confirm") is True,
        )
        self.server.event_hub.publish("project.added", {"project": project.to_dict()})
        self._send_json(201, {"project": project.to_dict()})

    def _handle_project_open(self, project_id: str) -> None:
        project = self.server.projects.mark_opened(project_id)
        self.server.event_hub.publish("project.opened", {"project": project.to_dict()})
        self._send_json(200, {"project": project.to_dict()})

    def _handle_project_remove(self, project_id: str) -> None:
        project = self.server.projects.remove(project_id)
        self.server.event_hub.publish(
            "project.removed",
            {"id": project.id, "name": project.name, "path": project.path},
        )
        self._send_json(200, {"id": project.id})

    def _handle_task_create(self, project_id: str) -> None:
        payload = self._read_json()
        if set(payload) != {"title", "request"}:
            raise AppError(400, "invalid_task", "The task body must contain only title and request.")
        keys = self.headers.get_all("Idempotency-Key") or []
        if len(keys) != 1:
            raise AppError(400, "invalid_idempotency_key", "A single Idempotency-Key header is required.")
        task, created = self.server.tasks.create_task(
            project_id, keys[0], payload["title"], payload["request"]
        )
        self._send_json(201 if created else 200, {"task": task})

    def _handle_task_list(self, project_id: str) -> None:
        self._reject_unknown_query({"limit", "before_created_at", "before_id", "status"})
        limit = self._query_int(self._query_value("limit", "50"), "limit")
        before_created_at = self._query_value("before_created_at") or None
        before_id = self._query_value("before_id") or None
        status = self._query_value("status") or None
        self._send_json(200, self.server.tasks.list_tasks(
            project_id, limit=limit, before_created_at=before_created_at,
            before_id=before_id, status=status,
        ))

    def _handle_run_create(self, task_id: str) -> None:
        payload = self._read_json()
        if payload:
            raise AppError(400, "invalid_run", "Run creation does not accept request fields.")
        self._send_json(201, {"run": self.server.tasks.create_run(task_id)})

    def _runtime_status_payload(self, run_id: str) -> dict[str, object]:
        runtime = self.server.runtime_manager.get(run_id)
        if runtime is None:
            return {"registered": False, "running": False, "pid": None, "returncode": None}
        snapshot = runtime.snapshot()
        return {
            "registered": True,
            "running": snapshot.running,
            "pid": snapshot.pid,
            "returncode": snapshot.returncode,
        }

    def _handle_runtime_status(self, run_id: str) -> None:
        self.server.tasks.get_run(run_id)
        self._send_json(200, {"runtime": self._runtime_status_payload(run_id)})

    def _handle_runtime_start(self, run_id: str) -> None:
        if self._read_json():
            raise AppError(400, "invalid_runtime", "Runtime start does not accept request fields.")
        run = self.server.tasks.get_run(run_id)
        existing = self.server.runtime_manager.get(run_id)
        if existing is not None:
            snapshot = existing.snapshot()
            if snapshot.running:
                self._send_json(200, {"run": run, "runtime": self._runtime_status_payload(run_id)})
                return
            raise AppError(409, "runtime_exited", "The registered OpenCode runtime has exited; stop it before starting another.")
        if run["status"] != "created":
            raise AppError(409, "run_not_startable", "Only a newly created run can start an OpenCode runtime.")
        executable = shutil.which("opencode")
        if not executable:
            raise AppError(503, "opencode_unavailable", "OpenCode was not found on the server PATH.")
        try:
            executable_path = Path(executable).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise AppError(503, "opencode_unavailable", "The OpenCode executable is unavailable.") from exc

        self.server.tasks.transition_run(run_id, "starting", expected_status="created")
        runtime_registered = False
        try:
            workspace = self.server.workspaces.create_workspace(run["project_id"], run_id)
            if workspace.get("state") != "ready":
                raise AppError(409, "workspace_not_ready", "The isolated run workspace is not ready.")
            workspace_path = Path(str(workspace["workspace_path"]))
            mcp_files = ProjectFiles(
                workspace_path,
                max_file_bytes=self.server.config.max_file_bytes,
                max_dir_entries=self.server.config.max_dir_entries,
                max_path_length=self.server.config.max_path_length,
            )
            self.server.runtime_manager.start(
                run_id, executable_path, workspace_path, mcp_files=mcp_files
            )
            runtime_registered = True
            runtime = self.server.runtime_manager.get(run_id)
            if runtime is None:
                raise OpenCodeRuntimeError("The OpenCode runtime was not registered.")
            runtime.wait_until_ready()
            snapshot = runtime.snapshot()
            if not snapshot.running:
                raise OpenCodeRuntimeError("The OpenCode runtime exited during readiness verification.")
            updated = self.server.tasks.transition_run(
                run_id, "planning", expected_status="starting"
            )
        except Exception as exc:
            cleanup_failed = False
            if runtime_registered:
                try:
                    self.server.runtime_manager.close_run(run_id)
                except Exception:
                    cleanup_failed = True
            target = "recovery_required" if cleanup_failed else "failed"
            try:
                self.server.tasks.transition_run(run_id, target, expected_status="starting")
            except AppError:
                pass
            if isinstance(exc, AppError):
                raise
            raise AppError(503, "runtime_start_failed", "The isolated OpenCode runtime could not be started safely.") from exc
        self._send_json(201, {
            "run": updated,
            "runtime": self._runtime_status_payload(run_id),
            "provider_execution": False,
        })

    def _handle_runtime_stop(self, run_id: str) -> None:
        run = self.server.tasks.get_run(run_id)
        runtime = self.server.runtime_manager.get(run_id)
        if runtime is None:
            raise AppError(404, "runtime_not_found", "No OpenCode runtime is registered for this run.")
        if run["status"] not in {"starting", "planning"}:
            raise AppError(409, "runtime_not_stoppable", "This run is not in a stoppable runtime state.")
        self.server.tasks.transition_run(run_id, "cancelling", expected_status=str(run["status"]))
        try:
            self.server.runtime_manager.close_run(run_id)
        except Exception as exc:
            try:
                self.server.tasks.transition_run(
                    run_id, "recovery_required", expected_status="cancelling"
                )
            except AppError:
                pass
            raise AppError(503, "runtime_cleanup_failed", "OpenCode cleanup could not be confirmed; recovery is required.") from exc
        updated = self.server.tasks.transition_run(
            run_id, "cancelled", expected_status="cancelling"
        )
        self._send_json(200, {"run": updated, "runtime": self._runtime_status_payload(run_id)})

    def _handle_context_append(self, task_id: str) -> None:
        payload = self._read_json()
        if set(payload) - {"kind", "content", "run_id"} or not {"kind", "content"}.issubset(payload):
            raise AppError(400, "invalid_context", "The context body must contain kind and content, with optional run_id.")
        self._send_json(
            201,
            {"context": self.server.tasks.append_context(
                task_id, payload["kind"], payload["content"], payload.get("run_id")
            )},
        )

    def _handle_context_list(self, task_id: str) -> None:
        self._reject_unknown_query({"after_version", "limit"})
        after_version = self._query_int(self._query_value("after_version", "0"), "after_version")
        limit = self._query_int(self._query_value("limit", "100"), "limit")
        self._send_json(200, self.server.tasks.list_context(task_id, after_version=after_version, limit=limit))

    def _handle_task_events(self, task_id: str) -> None:
        self._reject_unknown_query({"after", "limit"})
        after = self._query_int(self._query_value("after", "0"), "after")
        limit = self._query_int(self._query_value("limit", "100"), "limit")
        self._send_json(200, self.server.tasks.list_task_events(task_id, after=after, limit=limit))

    def _project_files(self, project_id: str) -> ProjectFiles:
        project = self.server.projects.require(project_id)
        return ProjectFiles(
            Path(project.path),
            max_file_bytes=self.server.config.max_file_bytes,
            max_dir_entries=self.server.config.max_dir_entries,
            max_path_length=self.server.config.max_path_length,
        )

    def _handle_directory(self, project_id: str) -> None:
        browser = self._project_files(project_id)
        relative_path = self._query_value("path", "")
        self._send_json(200, browser.list_directory(relative_path))

    def _handle_file(self, project_id: str) -> None:
        browser = self._project_files(project_id)
        relative_path = self._query_value("path", "")
        self._send_json(200, browser.read_text_file(relative_path))

    def _handle_file_stat(self, project_id: str) -> None:
        browser = self._project_files(project_id)
        relative_path = self._query_value("path", "")
        self._send_json(200, browser.stat_text_file(relative_path))

    def _handle_file_put(self, project_id: str) -> None:
        browser = self._project_files(project_id)
        relative_path = self._query_value("path", "")
        payload = self._read_save_body()
        content = payload.get("content")
        if not isinstance(content, str):
            raise AppError(400, "invalid_content", "The file content must be a string.")
        base_sha256 = payload.get("base_sha256")
        if not isinstance(base_sha256, str):
            raise AppError(400, "invalid_base_sha256", "The base SHA-256 is invalid.")
        if "resolution" in payload:
            resolution = payload["resolution"]
            if resolution != "overwrite":
                raise AppError(400, "invalid_content", "The conflict resolution is invalid.")
        else:
            resolution = None
        if "mtime_ns" in payload:
            mtime_ns = payload["mtime_ns"]
            if type(mtime_ns) is not int or isinstance(mtime_ns, bool):
                raise AppError(400, "invalid_json", "The request body is not valid JSON.")
        allowed_keys = {"content", "base_sha256", "mtime_ns", "resolution"}
        for key in payload:
            if key not in allowed_keys:
                raise AppError(400, "invalid_json", "The request body is not valid JSON.")
        result = browser.save_text_file(relative_path, content, base_sha256, resolution)
        self._send_json(200, result)

    def _handle_git(self, project_id: str, kind: str) -> None:
        record = self.server.projects.get(project_id)
        if record is None:
            raise AppError(404, "project_not_found", "That project was not found.")
        runner = git_service.GitRunner(self.server.config)
        if not runner.available():
            self._send_json(200, {"available": False, "reason": "git_not_installed"})
            return
        if not git_service.GATE.is_verified():
            if not git_service.GATE.verify(self.server.config, runner=runner):
                raise AppError(503, "git_unavailable", "Git is unavailable.")
        project_root = Path(record.path)
        if kind == "status":
            try:
                res = git_service.get_status(runner, project_root, self.server.config)
            except AppError:
                raise
            except Exception:
                raise AppError(503, "git_unavailable", "Git is unavailable.")
            self._send_json(200, res)
            return
        if kind == "log":
            limit = 20
            try:
                q = self._query_value("limit", "20")
                limit = int(q)
            except AppError:
                raise
            except Exception:
                raise AppError(400, "invalid_query", "Invalid limit.")
            try:
                res = git_service.get_log(runner, project_root, self.server.config, limit=limit)
            except AppError:
                raise
            except Exception:
                raise AppError(503, "git_unavailable", "Git is unavailable.")
            self._send_json(200, res)
            return
        if kind == "diff":
            mode = self._query_value("mode", "worktree")
            path = None
            try:
                pv = self._query_values.get("path")
                if pv is not None:
                    if len(pv) != 1:
                        raise AppError(400, "invalid_query", "The 'path' query parameter must appear once.")
                    path = pv[0]
            except AppError:
                raise
            try:
                res = git_service.get_diff(runner, project_root, self.server.config, mode=mode, path=path)
            except AppError:
                raise
            except Exception:
                raise AppError(503, "git_unavailable", "Git is unavailable.")
            self._send_json(200, res)
            return
        raise AppError(404, "not_found", "The requested resource was not found.")

    def _handle_workspace_create(self, project_id: str) -> None:
        self._reject_unknown_query(set())
        payload = self._read_json()
        run_id = payload.get("run_id")
        if set(payload) != {"run_id"} or not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
            raise AppError(400, "invalid_workspace", "The workspace body must contain only a valid run_id.")
        workspace = self.server.workspaces.create_workspace(project_id, run_id)
        self._send_json(201, workspace)

    def _require_workspace_runtime_stopped(self, run_id: str) -> None:
        runtime = self.server.runtime_manager.get(run_id)
        if runtime is not None and runtime.snapshot().running:
            raise AppError(
                409, "workspace_runtime_running",
                "Stop the OpenCode runtime before reviewing or applying workspace changes.",
            )

    def _handle_workspace_review(self, project_id: str, run_id: str) -> None:
        self._require_workspace_runtime_stopped(run_id)
        self._reject_unknown_query(set())
        payload = self._read_json()
        if payload:
            raise AppError(400, "invalid_workspace_review", "The review body must be an empty JSON object.")
        review = self.server.workspaces.review_changes(project_id, run_id)
        self._send_json(200, review)

    def _handle_workspace_apply(self, project_id: str, run_id: str) -> None:
        self._require_workspace_runtime_stopped(run_id)
        self._reject_unknown_query(set())
        payload = self._read_json()
        if set(payload) != {"review_id", "selected_paths"}:
            raise AppError(400, "invalid_workspace_apply", "The apply body must contain only review_id and selected_paths.")
        result = self.server.workspaces.apply_changes(
            project_id, run_id, payload["review_id"], payload["selected_paths"]
        )
        self._send_json(200, result)

    def _handle_workspace_finalize(self, project_id: str, run_id: str) -> None:
        self._reject_unknown_query(set())
        payload = self._read_json()
        allowed = {"acknowledge_uncertain", "acknowledge_backup_loss"}
        if set(payload) - allowed:
            raise AppError(400, "invalid_workspace_finalize", "The finalize body contains unsupported fields.")
        result = self.server.workspaces.finalize_recovery(
            project_id,
            run_id,
            acknowledge_uncertain=payload.get("acknowledge_uncertain"),
            acknowledge_backup_loss=payload.get("acknowledge_backup_loss"),
        )
        self._send_json(200, result)

    def _handle_workspace_discard(self, project_id: str, run_id: str) -> None:
        self._reject_unknown_query(set())
        result = self.server.workspaces.discard_workspace(project_id, run_id)
        self._send_json(200, result)

    def _handle_workspace_get(self, project_id: str, run_id: str) -> None:
        self._reject_unknown_query(set())
        try:
            workspace = self.server.workspaces.get_workspace(project_id, run_id)
        except AppError as exc:
            self._send_error(exc)
            return
        self._send_json(200, workspace)

    def _handle_workspace_changes(self, project_id: str, run_id: str) -> None:
        self._reject_unknown_query(set())
        try:
            changes = self.server.workspaces.inspect_changes(project_id, run_id)
        except AppError as exc:
            self._send_error(exc)
            return
        self._send_json(200, changes)

    def _handle_workspace_recovery(self, project_id: str, run_id: str) -> None:
        self._reject_unknown_query(set())
        try:
            recovery = self.server.workspaces.inspect_recovery(project_id, run_id)
        except AppError as exc:
            self._send_error(exc)
            return
        self._send_json(200, recovery)

    def _handle_events(self) -> None:
        raw_last_id = self.headers.get("Last-Event-ID")
        if raw_last_id is None:
            raw_last_id = self._query_value("last_event_id", "0")
        if not raw_last_id.isdigit() or int(raw_last_id) > 2**63 - 1:
            raise AppError(400, "invalid_last_event_id", "Last-Event-ID must be a non-negative integer.")
        subscriber = self.server.event_hub.subscribe(int(raw_last_id))
        try:
            self.send_response(200)
            for name, value in security_headers().items():
                self.send_header(name, value)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self._response_started = True
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            for chunk in event_stream(self.server.event_hub, subscriber):
                if not self.server.auth.valid(self._session.session_id):
                    self.wfile.write(
                        b'event: auth.expired\ndata: {"message":"Session expired. Restart the server to issue a new startup token."}\n\n'
                    )
                    self.wfile.flush()
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            self.close_connection = True

    def _serve_static(self, route: str) -> None:
        relative, content_type = STATIC_FILES[route]
        asset = self.server.config.static_dir / relative
        try:
            body = asset.read_bytes()
        except OSError as exc:
            raise AppError(500, "static_asset_missing", "A static asset is missing.") from exc
        self.send_response(200)
        for name, value in security_headers().items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self._response_started = True
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if self._response_started:
            return
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        for name, value in security_headers().items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.end_headers()
        self._response_started = True
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _send_error(self, error: AppError) -> None:
        if self._response_started:
            return
        error_payload: dict[str, object] = {"code": error.code, "message": error.message}
        if error.details is not None:
            error_payload["details"] = error.details
        self._send_json(error.status, {"error": error_payload})

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        text = (message or "Request rejected").encode("utf-8", "replace")
        try:
            self.send_response(code, message)
            for name, value in security_headers().items():
                self.send_header(name, value)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(text)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(text)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format: str, *args: object) -> None:
        if self.server.config.log_requests:
            print(f"{self.address_string()} - {format % args}", file=sys.stderr)

    def log_error(self, format: str, *args: object) -> None:
        if self.server.config.log_requests:
            print(f"{self.address_string()} - {format % args}", file=sys.stderr)


def _acquire_lock(lock_path: Path) -> int:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError("Another AI Coding Platform server is already using this data directory.") from exc
    try:
        os.chmod(lock_path, 0o600)
    except OSError:
        pass
    return fd


def create_server(config: Config) -> PlatformHTTPServer:
    index = config.static_dir / "index.html"
    if not index.is_file():
        raise RuntimeError(f"The web UI is missing at {config.static_dir}.")
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(config.data_dir, 0o700)
    except OSError as exc:
        raise RuntimeError(f"Could not prepare the data directory at {config.data_dir}.") from exc
    lock_fd = _acquire_lock(config.lock_path)
    try:
        database = Database(config.db_path)
        database.initialize()
        projects = ProjectStore(database)
        event_store = EventStore(database)
        event_hub = EventHub(event_store, config.max_sse_clients, config.sse_heartbeat_seconds)
        tasks = TaskStore(database, event_store, event_hub)
        tasks.reconcile_startup()
        auth = SessionStore(
            config.startup_token,
            config.startup_token_seconds,
            config.session_absolute_seconds,
            config.session_idle_seconds,
        )
        workspaces = WorkspaceService(
            projects, tasks, config.data_dir,
            max_bytes=config.workspace_max_bytes,
            max_files=config.workspace_max_files,
        )
        checkpoints = CheckpointService(projects, database, config, event_hub)
        checkpoint_restore = CheckpointRestoreService(projects, database, config, checkpoints)
        runtime_manager = OpenCodeRuntimeManager()
        return PlatformHTTPServer(
            (config.HOST, config.port),
            config,
            auth,
            database,
            projects,
            event_store,
            event_hub,
            tasks,
            workspaces,
            checkpoints,
            checkpoint_restore,
            runtime_manager,
            lock_fd,
        )
    except BaseException:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
        raise
