from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import math
import os
import re
import socket
from pathlib import Path
from dataclasses import dataclass
from typing import Iterator
from urllib.parse import quote, urlencode


_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.-]+)?$")
_DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_DEFAULT_MAX_EVENT_BYTES = 1024 * 1024


class OpenCodeError(Exception):
    """Base class for bounded, non-secret OpenCode client failures."""


class OpenCodeTransportError(OpenCodeError):
    """The local OpenCode server could not be reached reliably."""


class OpenCodeProtocolError(OpenCodeError):
    """The server returned an invalid or unsupported response."""


class OpenCodeHTTPError(OpenCodeError):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"OpenCode server returned HTTP {status}.")


@dataclass(frozen=True, slots=True)
class OpenCodeHealth:
    healthy: bool
    version: str
    version_tuple: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class OpenCodeEvent:
    event: str
    data: str
    event_id: str | None = None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", 80, timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        try:
            connection.connect(self._socket_path)
        except OSError:
            connection.close()
            raise
        self.sock = connection


class OpenCodeHTTPClient:
    """Bounded OpenCode v1 client over loopback TCP or a private Unix socket."""

    def __init__(
        self,
        port: int | None = None,
        password: str | None = None,
        *,
        username: str = "opencode",
        host: str = "127.0.0.1",
        unix_socket_path: str | Path | None = None,
        timeout: float = 5.0,
        stream_timeout: float = 30.0,
        max_response_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
        max_event_bytes: int = _DEFAULT_MAX_EVENT_BYTES,
    ) -> None:
        if unix_socket_path is not None:
            if port is not None or password is not None:
                raise ValueError("Unix-socket transport cannot be combined with TCP credentials.")
            path = Path(unix_socket_path)
            if not path.is_absolute() or path.is_symlink() or len(os.fsencode(path)) >= 108:
                raise ValueError("OpenCode Unix socket path is invalid.")
            self.unix_socket_path = str(path)
            self.host = "localhost"
            self.port = 80
            self._authorization = None
        else:
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
                raise ValueError("OpenCode port must be an integer between 1 and 65535.")
            try:
                address = ipaddress.ip_address(host)
            except ValueError as exc:
                raise ValueError("OpenCode server host must be a literal loopback IP address.") from exc
            if not address.is_loopback:
                raise ValueError("OpenCode server must be bound to a loopback address.")
            if not isinstance(username, str) or not username or ":" in username or len(username) > 256:
                raise ValueError("OpenCode Basic-auth username is invalid.")
            if not isinstance(password, str) or not password or len(password) > 4096:
                raise ValueError("OpenCode Basic-auth password is invalid.")
            credentials = f"{username}:{password}".encode("utf-8")
            self._authorization = "Basic " + base64.b64encode(credentials).decode("ascii")
            self.unix_socket_path = None
            self.host = str(address)
            self.port = port
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("OpenCode timeout must be a positive finite number.")
        if isinstance(stream_timeout, bool) or not isinstance(stream_timeout, (int, float)) or not math.isfinite(stream_timeout) or stream_timeout <= 0:
            raise ValueError("OpenCode stream timeout must be a positive finite number.")
        if isinstance(max_response_bytes, bool) or not isinstance(max_response_bytes, int) or not 1 <= max_response_bytes <= 16 * 1024 * 1024:
            raise ValueError("OpenCode response limit is invalid.")
        if isinstance(max_event_bytes, bool) or not isinstance(max_event_bytes, int) or not 1 <= max_event_bytes <= 4 * 1024 * 1024:
            raise ValueError("OpenCode event limit is invalid.")

        self.timeout = float(timeout)
        self.stream_timeout = float(stream_timeout)
        self.max_response_bytes = max_response_bytes
        self.max_event_bytes = max_event_bytes

    @staticmethod
    def _path(path: str) -> str:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or any(char in path for char in "\r\n\0")
            or "#" in path
            or len(path) > 8192
        ):
            raise ValueError("OpenCode API path is invalid.")
        return path

    @staticmethod
    def _session_path(session_id: str, suffix: str = "") -> str:
        if not isinstance(session_id, str) or not session_id or len(session_id) > 512:
            raise ValueError("OpenCode session identifier is invalid.")
        return "/session/" + quote(session_id, safe="") + suffix

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        stream: bool = False,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        path = self._path(path)
        if method not in {"GET", "POST", "PATCH", "DELETE"}:
            raise ValueError("OpenCode HTTP method is not supported.")
        headers = {
            "Accept": "application/json",
            "Connection": "close",
        }
        if self._authorization is not None:
            headers["Authorization"] = self._authorization
        encoded: bytes | None = None
        if body is not None:
            try:
                encoded = json.dumps(
                    body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise ValueError("OpenCode request body must be finite JSON data.") from exc
            if len(encoded) > 64 * 1024:
                raise ValueError("OpenCode request body exceeds the 64 KiB limit.")
            headers["Content-Type"] = "application/json"
        if stream:
            headers["Accept"] = "text/event-stream"

        request_timeout = self.stream_timeout if stream else self.timeout
        connection = (
            _UnixHTTPConnection(self.unix_socket_path, request_timeout)
            if self.unix_socket_path is not None
            else http.client.HTTPConnection(self.host, self.port, timeout=request_timeout)
        )
        try:
            connection.request(method, path, body=encoded, headers=headers)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            raise OpenCodeTransportError("Could not communicate with the local OpenCode server.") from exc
        return connection, response

    def _json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        allow_empty: bool = False,
    ) -> object:
        connection, response = self._request(method, path, body=body)
        try:
            if not 200 <= response.status < 300:
                raise OpenCodeHTTPError(response.status)
            payload = response.read(self.max_response_bytes + 1)
            if len(payload) > self.max_response_bytes:
                raise OpenCodeProtocolError("OpenCode response exceeded the configured size limit.")
            if not payload and allow_empty:
                return None
            try:
                return json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise OpenCodeProtocolError("OpenCode returned invalid JSON.") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise OpenCodeTransportError("The local OpenCode response could not be read.") from exc
        finally:
            connection.close()

    @staticmethod
    def _object(value: object, label: str) -> dict[str, object]:
        if not isinstance(value, dict):
            raise OpenCodeProtocolError(f"OpenCode {label} response must be a JSON object.")
        return value

    @staticmethod
    def _array(value: object, label: str) -> list[object]:
        if not isinstance(value, list):
            raise OpenCodeProtocolError(f"OpenCode {label} response must be a JSON array.")
        return value

    def health(self) -> OpenCodeHealth:
        payload = self._object(self._json("GET", "/global/health"), "health")
        if payload.get("healthy") is not True:
            raise OpenCodeProtocolError("OpenCode server did not report a healthy state.")
        version = payload.get("version")
        if not isinstance(version, str):
            raise OpenCodeProtocolError("OpenCode server did not report a version.")
        match = _VERSION.fullmatch(version)
        if match is None:
            raise OpenCodeProtocolError("OpenCode server version is not valid semantic version text.")
        return OpenCodeHealth(True, version, tuple(int(part) for part in match.groups()))

    def create_session(self, title: str | None = None) -> dict[str, object]:
        body: dict[str, object] = {}
        if title is not None:
            if not isinstance(title, str) or not title.strip() or len(title) > 256:
                raise ValueError("OpenCode session title must contain 1 to 256 characters.")
            body["title"] = title.strip()
        payload = self._object(self._json("POST", "/session", body=body), "session creation")
        session_id = payload.get("id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > 512:
            raise OpenCodeProtocolError("OpenCode session response did not contain a valid id.")
        return payload

    def submit_prompt(
        self,
        session_id: str,
        text: str,
        *,
        agent: str | None = None,
        tools: dict[str, bool] | None = None,
    ) -> None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("OpenCode prompt must not be empty.")
        if len(text.encode("utf-8")) > 32 * 1024:
            raise ValueError("OpenCode prompt exceeds the 32 KiB UTF-8 limit.")
        body: dict[str, object] = {"parts": [{"type": "text", "text": text}]}
        if agent is not None:
            if not isinstance(agent, str) or not agent or len(agent) > 128:
                raise ValueError("OpenCode agent name is invalid.")
            body["agent"] = agent
        if tools is not None:
            if not isinstance(tools, dict) or len(tools) > 256:
                raise ValueError("OpenCode prompt tool filter is invalid.")
            if any(
                not isinstance(name, str) or not name or len(name) > 128 or not isinstance(enabled, bool)
                for name, enabled in tools.items()
            ):
                raise ValueError("OpenCode prompt tool filter is malformed.")
            body["tools"] = tools
        path = self._session_path(session_id, "/prompt_async")
        self._json("POST", path, body=body, allow_empty=True)

    def agents(self) -> list[dict[str, object]]:
        payload = self._array(self._json("GET", "/agent"), "agent catalog")
        agents: list[dict[str, object]] = []
        for item in payload:
            agent = self._object(item, "agent")
            name = agent.get("name")
            if not isinstance(name, str) or not name:
                raise OpenCodeProtocolError("OpenCode agent catalog contains an invalid agent name.")
            agents.append(agent)
        return agents

    def agent_permissions(self, agent_name: str) -> list[dict[str, str]]:
        if not isinstance(agent_name, str) or not agent_name or len(agent_name) > 128:
            raise ValueError("OpenCode agent name is invalid.")
        matches = [agent for agent in self.agents() if agent.get("name") == agent_name]
        if len(matches) != 1:
            raise OpenCodeProtocolError("OpenCode agent catalog did not contain exactly one matching agent.")
        raw_rules = matches[0].get("permission")
        if not isinstance(raw_rules, list):
            raise OpenCodeProtocolError("OpenCode agent did not expose a verifiable permission ruleset.")
        rules: list[dict[str, str]] = []
        for rule in raw_rules:
            if not isinstance(rule, dict):
                raise OpenCodeProtocolError("OpenCode agent permission ruleset is malformed.")
            permission = rule.get("permission")
            pattern = rule.get("pattern")
            action = rule.get("action")
            if (
                not isinstance(permission, str)
                or not isinstance(pattern, str)
                or not isinstance(action, str)
                or action not in {"allow", "deny", "ask"}
            ):
                raise OpenCodeProtocolError("OpenCode agent permission rule is malformed.")
            rules.append({"permission": permission, "pattern": pattern, "action": action})
        return rules

    def verify_agent_default_deny(self, agent_name: str) -> None:
        rules = self.agent_permissions(agent_name)
        if not rules or rules[-1] != {"permission": "*", "pattern": "*", "action": "deny"}:
            raise OpenCodeProtocolError("OpenCode agent does not end with a default-deny permission rule.")

    def tool_ids(self) -> frozenset[str]:
        payload = self._array(self._json("GET", "/experimental/tool/ids"), "tool ID catalog")
        result: set[str] = set()
        for item in payload:
            if not isinstance(item, str) or not item or len(item) > 128 or item in result:
                raise OpenCodeProtocolError("OpenCode tool ID catalog is malformed.")
            result.add(item)
        return frozenset(result)

    def tool_filter(self, allowed_tools: set[str]) -> dict[str, bool]:
        if not isinstance(allowed_tools, set) or any(
            not isinstance(name, str) or not name for name in allowed_tools
        ):
            raise ValueError("OpenCode allowed tool set is invalid.")
        available = self.tool_ids()
        if not allowed_tools.issubset(available):
            raise OpenCodeProtocolError("An approved platform tool is missing from the OpenCode tool catalog.")
        return {name: name in allowed_tools for name in sorted(available)}

    def mcp_status(self) -> dict[str, object]:
        return self._object(self._json("GET", "/mcp"), "MCP status")

    def verify_mcp_connected(self, server_name: str) -> None:
        if not isinstance(server_name, str) or not server_name or len(server_name) > 128:
            raise ValueError("OpenCode MCP server name is invalid.")
        status = self.mcp_status().get(server_name)
        if not isinstance(status, dict) or status.get("status") != "connected":
            raise OpenCodeProtocolError("Required OpenCode MCP server is not connected.")

    def session_status(self) -> dict[str, object]:
        return self._object(self._json("GET", "/session/status"), "session status")

    def messages(self, session_id: str, *, limit: int = 100) -> list[object]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("OpenCode message limit must be between 1 and 200.")
        path = self._session_path(session_id, "/message") + "?" + urlencode({"limit": limit})
        return self._array(self._json("GET", path), "message history")

    def diff(self, session_id: str) -> list[object]:
        return self._array(self._json("GET", self._session_path(session_id, "/diff")), "session diff")

    def abort(self, session_id: str) -> bool:
        result = self._json("POST", self._session_path(session_id, "/abort"), allow_empty=True)
        if result is None:
            return True
        if not isinstance(result, bool):
            raise OpenCodeProtocolError("OpenCode abort response must be a boolean.")
        return result

    def reply_permission(self, session_id: str, permission_id: str, response: str) -> bool:
        if not isinstance(permission_id, str) or not permission_id or len(permission_id) > 512:
            raise ValueError("OpenCode permission identifier is invalid.")
        if not isinstance(response, str) or response not in {"once", "reject"}:
            raise ValueError("Only one-time approval or rejection is supported.")
        path = self._session_path(session_id, "/permissions/" + quote(permission_id, safe=""))
        result = self._json(
            "POST",
            path,
            body={"response": response},
            allow_empty=True,
        )
        if result is None:
            return True
        if not isinstance(result, bool):
            raise OpenCodeProtocolError("OpenCode permission response must be a boolean.")
        return result

    def events(self) -> Iterator[OpenCodeEvent]:
        connection, response = self._request("GET", "/event", stream=True)
        try:
            if response.status != 200:
                raise OpenCodeHTTPError(response.status)
            content_type = (response.getheader("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                raise OpenCodeProtocolError("OpenCode event endpoint did not return an SSE stream.")

            event_name = "message"
            event_id: str | None = None
            data_lines: list[str] = []
            event_size = 0
            while True:
                raw_line = response.readline(self.max_event_bytes + 1)
                if not raw_line:
                    break
                event_size += len(raw_line)
                if event_size > self.max_event_bytes:
                    raise OpenCodeProtocolError("OpenCode SSE event exceeded the configured size limit.")
                try:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                except UnicodeDecodeError as exc:
                    raise OpenCodeProtocolError("OpenCode SSE stream contained invalid UTF-8.") from exc
                if not line:
                    if data_lines:
                        yield OpenCodeEvent(event_name, "\n".join(data_lines), event_id)
                    event_name = "message"
                    data_lines = []
                    event_size = 0
                    continue
                if line.startswith(":"):
                    continue
                field, separator, value = line.partition(":")
                if separator and value.startswith(" "):
                    value = value[1:]
                if field == "event":
                    event_name = value or "message"
                elif field == "id" and "\0" not in value:
                    event_id = value
                elif field == "data":
                    data_lines.append(value)
            if data_lines:
                yield OpenCodeEvent(event_name, "\n".join(data_lines), event_id)
        except (OSError, http.client.HTTPException) as exc:
            raise OpenCodeTransportError("The OpenCode event stream was interrupted.") from exc
        finally:
            connection.close()
