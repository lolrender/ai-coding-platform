from __future__ import annotations

import errno
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DENIED_PROJECT_ROOTS = ("/proc", "/sys", "/dev")


class AppError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


@dataclass(slots=True)
class Session:
    session_id: str
    csrf_token: str
    created_at: float
    last_seen_at: float


class SessionStore:
    def __init__(
        self,
        startup_token: str | None,
        startup_token_seconds: int,
        absolute_seconds: int,
        idle_seconds: int,
    ) -> None:
        self.startup_token = startup_token or secrets.token_urlsafe(32)
        self._startup_expires_at = time.monotonic() + startup_token_seconds
        self._startup_available = True
        self._absolute_seconds = absolute_seconds
        self._idle_seconds = idle_seconds
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def exchange_startup_token(self, token: str) -> Session:
        with self._lock:
            now = time.monotonic()
            if not self._startup_available or now > self._startup_expires_at:
                self._startup_available = False
                raise AppError(
                    401,
                    "startup_token_unavailable",
                    "The startup token has expired or was already used. Restart the server to generate a new one.",
                )
            if not token.isascii() or not hmac.compare_digest(token, self.startup_token):
                raise AppError(401, "invalid_startup_token", "The startup token is invalid.")
            self._startup_available = False
            self._prune(now)
            session = Session(
                session_id=secrets.token_urlsafe(32),
                csrf_token=secrets.token_urlsafe(32),
                created_at=now,
                last_seen_at=now,
            )
            while len(self._sessions) >= 8:
                oldest = min(self._sessions.values(), key=lambda item: item.last_seen_at)
                self._sessions.pop(oldest.session_id, None)
            self._sessions[session.session_id] = session
            return session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        with self._lock:
            now = time.monotonic()
            session = self._sessions.get(session_id)
            if session is None:
                return None
            if now - session.created_at > self._absolute_seconds or now - session.last_seen_at > self._idle_seconds:
                self._sessions.pop(session_id, None)
                return None
            session.last_seen_at = now
            return session

    def valid(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        with self._lock:
            now = time.monotonic()
            session = self._sessions.get(session_id)
            if session is None:
                return False
            if now - session.created_at > self._absolute_seconds or now - session.last_seen_at > self._idle_seconds:
                self._sessions.pop(session_id, None)
                return False
            return True

    def _prune(self, now: float) -> None:
        expired = [
            session_id
            for session_id, session in self._sessions.items()
            if now - session.created_at > self._absolute_seconds
            or now - session.last_seen_at > self._idle_seconds
        ]
        for session_id in expired:
            self._sessions.pop(session_id, None)

    def cookie_header(self, session: Session) -> str:
        return (
            f"ai_platform_session={session.session_id}; "
            f"Max-Age={self._absolute_seconds}; Path=/; HttpOnly; SameSite=Strict"
        )

    def csrf_matches(self, session: Session, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, session.csrf_token)


def validate_host(host_header: str | None, port: int) -> None:
    if not host_header:
        raise AppError(400, "host_required", "The Host header is required.")
    value = host_header.strip()
    if not value or any(char in value for char in ("@", "/", "\\", ",", " ")):
        raise AppError(400, "invalid_host", "The Host header is invalid.")
    if value.count(":") != 1:
        raise AppError(400, "invalid_host", "The Host header must include the configured port.")
    host, port_text = value.rsplit(":", 1)
    if host.lower() not in {"127.0.0.1", "localhost"}:
        raise AppError(403, "host_not_allowed", "Only loopback Host headers are allowed.")
    if not port_text.isdigit() or int(port_text) != port:
        raise AppError(403, "host_not_allowed", "The Host header port does not match the server.")


def validate_origin(origin: str | None, port: int) -> None:
    if not origin:
        raise AppError(403, "origin_required", "An Origin header is required for state-changing requests.")
    try:
        parsed = urlsplit(origin)
        origin_port = parsed.port or 80
    except ValueError as exc:
        raise AppError(403, "origin_not_allowed", "The Origin header is invalid.") from exc
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or origin_port != port
    ):
        raise AppError(403, "origin_not_allowed", "The request origin is not allowed.")


def security_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; "
            "frame-ancestors 'none'; object-src 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Cache-Control": "no-store",
    }


def relative_parts(relative_path: str, max_length: int) -> tuple[str, ...]:
    if not isinstance(relative_path, str):
        raise AppError(400, "invalid_path", "The path must be a string.")
    if len(relative_path) > max_length:
        raise AppError(400, "path_too_long", "The path is too long.")
    if "\x00" in relative_path:
        raise AppError(400, "invalid_path", "The path contains an invalid character.")
    if relative_path.startswith("/"):
        raise AppError(400, "invalid_path", "Paths must be relative to the project root.")
    if relative_path in ("", "."):
        return ()
    if relative_path.endswith("/"):
        relative_path = relative_path.rstrip("/")
    if not relative_path:
        return ()
    parts = tuple(relative_path.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        raise AppError(400, "invalid_path", "The path contains an invalid segment.")
    if ".git" in parts:
        raise AppError(403, "git_internals_blocked", "Git internals are not browsable.")
    return parts


def canonical_project_path(raw_path: str) -> Path:
    if not isinstance(raw_path, str):
        raise AppError(400, "invalid_project_path", "The project path must be a string.")
    value = raw_path.strip()
    if not value:
        raise AppError(400, "project_path_required", "A project path is required.")
    if "\x00" in value:
        raise AppError(400, "invalid_project_path", "The project path contains an invalid character.")
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded):
        raise AppError(400, "project_path_relative", "The project path must be absolute.")
    candidate = Path(expanded)
    if candidate.is_symlink():
        raise AppError(403, "project_root_symlink", "Symlinked project roots are not allowed.")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise AppError(404, "project_root_not_found", "The project directory does not exist.") from exc
    except PermissionError as exc:
        raise AppError(403, "project_root_denied", "The project directory is not accessible.") from exc
    except OSError as exc:
        raise AppError(400, "invalid_project_path", "The project path could not be resolved.") from exc
    if not resolved.is_dir():
        raise AppError(400, "project_root_not_directory", "The project path must be a directory.")
    canonical = resolved.as_posix()
    if canonical == "/" or any(canonical == root or canonical.startswith(root + "/") for root in DENIED_PROJECT_ROOTS):
        raise AppError(403, "project_root_denied", "That filesystem location cannot be registered.")
    return resolved


def map_os_error(exc: OSError) -> AppError:
    if exc.errno == errno.ENOENT:
        return AppError(404, "not_found", "The requested path does not exist.")
    if exc.errno == errno.ELOOP:
        return AppError(403, "symlink_rejected", "Symlinks are not allowed.")
    if exc.errno == errno.EACCES:
        return AppError(403, "access_denied", "The requested path is not accessible.")
    if exc.errno in (errno.ENOTDIR, errno.EINVAL, errno.ENAMETOOLONG):
        return AppError(400, "invalid_path", "The requested path is invalid.")
    return AppError(400, "file_operation_failed", "The requested file operation failed.")
