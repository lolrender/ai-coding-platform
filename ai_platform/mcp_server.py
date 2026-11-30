from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import socketserver
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

from .files import ProjectFiles


MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_ENDPOINT = "/mcp"
_MAX_BODY_BYTES = 64 * 1024
_MAX_SESSIONS = 8
_SESSION_TTL_SECONDS = 3600.0


class _MCPUnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = True
    allow_reuse_address = False

    def __init__(self, socket_path: str, token: str, files: ProjectFiles) -> None:
        self.token = token
        self.files = files
        self._sessions: dict[str, float] = {}
        self._sessions_lock = threading.Lock()
        super().__init__(socket_path, _MCPRequestHandler)


class _MCPRequestHandler(BaseHTTPRequestHandler):
    server: _MCPUnixServer

    def log_message(self, _format: str, *args: object) -> None:
        # MCP requests may contain workspace paths and tool arguments.
        return

    def _send_json(
        self,
        status: int,
        payload: dict[str, object],
        *,
        session_id: str | None = None,
    ) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if session_id is not None:
            self.send_header("Mcp-Session-Id", session_id)
            self.send_header("MCP-Protocol-Version", MCP_PROTOCOL_VERSION)
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, status: int, code: int, message: str) -> None:
        self._send_json(status, {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": code, "message": message},
        })

    def _authorized(self) -> bool:
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.token
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

    def _accepts(self, *media_types: str) -> bool:
        accepted = {
            item.split(";", 1)[0].strip().lower()
            for item in self.headers.get("Accept", "").split(",")
        }
        return all(media_type in accepted for media_type in media_types)

    def _valid_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        try:
            parsed = urlsplit(origin)
            return (
                parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                and parsed.username is None
                and parsed.password is None
                and parsed.path in {"", "/"}
                and parsed.query == ""
                and parsed.fragment == ""
                and (parsed.port is None or 1 <= parsed.port <= 65535)
            )
        except ValueError:
            return False

    def _session(self) -> tuple[str | None, int | None]:
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            return None, 400
        now = time.monotonic()
        with self.server._sessions_lock:
            expired = [
                key for key, deadline in self.server._sessions.items()
                if deadline <= now
            ]
            for key in expired:
                self.server._sessions.pop(key, None)
            valid = session_id in self.server._sessions
            if valid:
                self.server._sessions[session_id] = now + _SESSION_TTL_SECONDS
        return (session_id, None) if valid else (None, 404)

    def _request_body(self) -> object | None:
        if self.headers.get("Transfer-Encoding") is not None:
            self._send_error(400, -32700, "Chunked request bodies are not supported.")
            return None
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_error(415, -32700, "MCP requests must use application/json.")
            return None
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else -1
        except ValueError:
            length = -1
        if not 0 <= length <= _MAX_BODY_BYTES:
            self._send_error(413 if length > _MAX_BODY_BYTES else 400, -32700, "The MCP request body size is invalid.")
            return None
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete body")
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                self._send_error(400, -32600, "The MCP request must be a JSON-RPC object.")
                return None
            return payload
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._send_error(400, -32700, "The MCP request body is not valid UTF-8 JSON.")
            return None

    def _tool_definitions(self) -> list[dict[str, object]]:
        return [
            {
                "name": "list_workspace_files",
                "description": "List files and directories in the isolated run workspace. This tool is read-only.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string", "description": "Workspace-relative directory path; empty means the workspace root."}},
                    "required": [],
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_workspace_file",
                "description": "Read a UTF-8 text file from the isolated run workspace. This tool is read-only.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"path": {"type": "string", "description": "Workspace-relative file path."}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        ]

    @staticmethod
    def _workspace_path(value: object, *, allow_empty: bool) -> str:
        if not isinstance(value, str) or len(value.encode("utf-8")) > 4096:
            raise ValueError("The workspace path is invalid.")
        if not value and allow_empty:
            return ""
        parts = value.split("/")
        if (
            not value
            or value.startswith("/")
            or "\\" in value
            or any(part in {"", ".", "..", ".git"} for part in parts)
        ):
            raise ValueError("The workspace path is invalid.")
        return value

    def _call_tool(self, params: object) -> dict[str, object]:
        if not isinstance(params, dict) or set(params) - {"name", "arguments"}:
            raise ValueError("Tool call parameters are invalid.")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise ValueError("Tool name and arguments are required.")
        try:
            if name == "list_workspace_files":
                if set(arguments) - {"path"}:
                    raise ValueError("Tool arguments are invalid.")
                path = self._workspace_path(arguments.get("path", ""), allow_empty=True)
                result = self.server.files.list_directory(path)
            elif name == "read_workspace_file":
                if set(arguments) != {"path"}:
                    raise ValueError("Tool arguments are invalid.")
                path = self._workspace_path(arguments["path"], allow_empty=False)
                result = self.server.files.read_text_file(path)
            else:
                raise KeyError(name)
        except KeyError:
            raise ValueError("The requested tool is not available.") from None
        except Exception:
            # Do not leak host paths, filesystem metadata, or tracebacks to the model.
            return {
                "content": [{"type": "text", "text": "The workspace read operation was rejected."}],
                "isError": True,
            }
        return {
            "content": [{
                "type": "text",
                "text": json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            }],
            "isError": False,
        }

    def _dispatch(self, message: object) -> tuple[int, dict[str, object] | None, str | None]:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}, None
        method = message.get("method")
        request_id = message.get("id")
        has_id = "id" in message
        if not isinstance(method, str) or not method:
            return 400, {"jsonrpc": "2.0", "id": request_id if has_id else None, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}, None
        if has_id and (isinstance(request_id, bool) or not isinstance(request_id, (str, int))):
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request identifier."}}, None
        params = message.get("params", {})
        if not isinstance(params, dict):
            return 400, {"jsonrpc": "2.0", "id": request_id if has_id else None, "error": {"code": -32602, "message": "Invalid request parameters."}}, None

        if method == "initialize":
            if not has_id:
                return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Initialize must be a request."}}, None
            if params.get("protocolVersion") != MCP_PROTOCOL_VERSION:
                return 400, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Unsupported MCP protocol version.", "data": {"supported": [MCP_PROTOCOL_VERSION]}}}, None
            with self.server._sessions_lock:
                now = time.monotonic()
                expired = [
                    key for key, deadline in self.server._sessions.items()
                    if deadline <= now
                ]
                for key in expired:
                    self.server._sessions.pop(key, None)
                if len(self.server._sessions) >= _MAX_SESSIONS:
                    return 503, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32002, "message": "The MCP server is at session capacity."}}, None
                session_id = secrets.token_urlsafe(24)
                self.server._sessions[session_id] = now + _SESSION_TTL_SECONDS
            return 200, {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ai-coding-platform", "version": "0.1.0"},
                },
            }, session_id

        if not has_id:
            if self.headers.get("MCP-Protocol-Version") != MCP_PROTOCOL_VERSION:
                return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "MCP protocol version header is missing or unsupported."}}, None
            session_id, session_error = self._session()
            if session_error is not None:
                code, message = (400, "A valid MCP session is required.") if session_error == 400 else (404, "The MCP session is no longer available.")
                return session_error, {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": message}}, None
            if method == "notifications/initialized":
                return 202, None, None
            return 202, None, None

        if self.headers.get("MCP-Protocol-Version") != MCP_PROTOCOL_VERSION:
            return 400, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "MCP protocol version header is missing or unsupported."}}, None
        session_id, session_error = self._session()
        if session_error is not None:
            code, message = (400, "A valid MCP session is required.") if session_error == 400 else (404, "The MCP session is no longer available.")
            return session_error, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": message}}, None

        if method == "ping":
            result: dict[str, object] = {}
        elif method == "tools/list":
            if set(params) - {"cursor"} or params.get("cursor") is not None:
                return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Tool pagination is not supported."}}, None
            result = {"tools": self._tool_definitions()}
        elif method == "tools/call":
            try:
                result = self._call_tool(params)
            except ValueError:
                return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Tool call parameters are invalid."}}, None
        else:
            return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found."}}, None

        return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}, None

    def do_POST(self) -> None:
        if self.path != MCP_ENDPOINT:
            self._send_error(404, -32601, "MCP endpoint not found.")
            return
        if not self._valid_origin():
            self._send_error(403, -32003, "The request Origin is not allowed.")
            return
        if not self._authorized():
            self._send_error(401, -32004, "MCP authentication is required.")
            return
        if not self._accepts("application/json", "text/event-stream"):
            self._send_error(406, -32600, "MCP clients must accept JSON and event-stream responses.")
            return
        body = self._request_body()
        if body is None:
            return
        status, response, session_id = self._dispatch(body)
        if response is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        else:
            self._send_json(status, response, session_id=session_id)

    def do_GET(self) -> None:
        if self.path != MCP_ENDPOINT:
            self._send_error(404, -32601, "MCP endpoint not found.")
            return
        if not self._valid_origin():
            self._send_error(403, -32003, "The request Origin is not allowed.")
            return
        if not self._authorized():
            self._send_error(401, -32004, "MCP authentication is required.")
            return
        if not self._accepts("text/event-stream"):
            self._send_error(406, -32600, "MCP clients must accept event-stream responses.")
            return
        self.send_response(405)
        self.send_header("Allow", "POST, DELETE")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self) -> None:
        if self.path != MCP_ENDPOINT:
            self._send_error(404, -32601, "MCP endpoint not found.")
            return
        if not self._valid_origin():
            self._send_error(403, -32003, "The request Origin is not allowed.")
            return
        if not self._authorized():
            self._send_error(401, -32004, "MCP authentication is required.")
            return
        if self.headers.get("MCP-Protocol-Version") != MCP_PROTOCOL_VERSION:
            self._send_error(400, -32600, "MCP protocol version header is missing or unsupported.")
            return
        session_id, session_error = self._session()
        if session_error is not None or session_id is None:
            status = session_error or 400
            message = "The MCP session is no longer available." if status == 404 else "A valid MCP session is required."
            self._send_error(status, -32000, message)
            return
        with self.server._sessions_lock:
            self.server._sessions.pop(session_id, None)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


class MCPHTTPServer(_MCPUnixServer):
    """Session-bound, read-only MCP Streamable HTTP server over a private Unix socket.

    The socket lives in a private per-run directory. The optional OpenCode
    runtime bridge exposes this endpoint only on loopback inside its isolated
    network namespace; this server itself never binds a TCP interface.
    """

    def __init__(
        self,
        socket_path: str | os.PathLike[str],
        token: str,
        files: ProjectFiles,
    ) -> None:
        path = Path(socket_path)
        if not path.is_absolute() or path.is_symlink() or len(os.fsencode(path)) >= 108:
            raise ValueError("The MCP Unix socket path is invalid.")
        if (
            not isinstance(token, str)
            or len(token) < 32
            or not token.isascii()
            or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for char in token)
        ):
            raise ValueError("The MCP bearer token must be at least 32 URL-safe ASCII characters.")
        if not isinstance(files, ProjectFiles):
            raise ValueError("MCP workspace file access is invalid.")
        try:
            parent = path.parent.resolve(strict=True)
            parent_info = parent.stat()
        except (OSError, RuntimeError) as exc:
            raise ValueError("The MCP socket directory is unavailable.") from exc
        if (
            parent != path.parent
            or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o077
            or path.exists()
            or path.is_symlink()
        ):
            raise ValueError("The MCP socket directory or path is not private and safe.")
        self.socket_path = path
        super().__init__(str(path), token, files)
        os.chmod(path, 0o600)

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        try:
            info = self.socket_path.lstat()
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid():
                self.socket_path.unlink()
        except FileNotFoundError:
            pass
