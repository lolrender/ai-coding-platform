from __future__ import annotations

import http.client
import json
import secrets
import socket
import tempfile
import threading
from pathlib import Path

from ai_platform.config import Config
from ai_platform.http_server import create_server

ROOT = Path(__file__).resolve().parents[1]
_DEFAULT = object()


class TestResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    def json(self) -> dict[str, object]:
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")


class ServerHarness:
    def __init__(self, **overrides: object) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        options: dict[str, object] = {
            "data_dir": Path(self.temp_dir.name) / "data",
            "static_dir": ROOT / "web",
            "port": 0,
            "startup_token": secrets.token_urlsafe(24),
            "log_requests": False,
            "sse_heartbeat_seconds": 0.2,
            "request_timeout_seconds": 5.0,
        }
        options.update(overrides)
        self.config = Config(**options)
        self.server = create_server(self.config)
        self.port = self.server.server_address[1]
        self.token = self.server.auth.startup_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.cookie: str | None = None
        self.csrf: str | None = None

    def close(self) -> None:
        self.server.stop()
        self.thread.join(timeout=5)
        self.temp_dir.cleanup()

    def __enter__(self) -> "ServerHarness":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        cookie: bool = True,
        csrf: bool = True,
        origin: object = _DEFAULT,
        host: object = _DEFAULT,
        content_type: str | None = "application/json",
        timeout: float = 5.0,
    ) -> TestResponse:
        request_headers = dict(headers or {})
        if host is _DEFAULT:
            request_headers["Host"] = f"127.0.0.1:{self.port}"
        elif host is not None:
            request_headers["Host"] = str(host)
        if cookie and self.cookie:
            request_headers["Cookie"] = self.cookie
        if csrf and self.csrf and method in {"POST", "PUT", "PATCH", "DELETE"}:
            request_headers.setdefault("X-CSRF-Token", self.csrf)
        if origin is _DEFAULT:
            if method in {"POST", "PUT", "PATCH", "DELETE"}:
                request_headers["Origin"] = f"http://127.0.0.1:{self.port}"
        elif origin is not None:
            request_headers["Origin"] = str(origin)

        payload: bytes | None = None
        if raw_body is not None:
            payload = raw_body
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
        if payload is not None and content_type is not None:
            request_headers.setdefault("Content-Type", content_type)

        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=payload, headers=request_headers)
            response = connection.getresponse()
            response_body = response.read()
            response_headers = {name.lower(): value for name, value in response.getheaders()}
            return TestResponse(response.status, response_headers, response_body)
        finally:
            connection.close()

    def raw(self, payload: bytes, timeout: float = 3.0) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as connection:
            connection.sendall(payload)
            chunks: list[bytes] = []
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    def login(self) -> None:
        response = self.request(
            "POST",
            "/api/auth/check",
            body={"token": self.token},
            csrf=False,
        )
        if response.status != 200:
            raise AssertionError(f"Login failed: {response.status} {response.text}")
        set_cookie = response.headers.get("set-cookie", "")
        self.cookie = set_cookie.split(";", 1)[0]
        bootstrap = self.request("GET", "/api/bootstrap")
        if bootstrap.status != 200:
            raise AssertionError(f"Bootstrap failed: {bootstrap.status} {bootstrap.text}")
        self.csrf = str(bootstrap.json()["csrf_token"])

    def preview(self, path: str) -> dict[str, object]:
        response = self.request("POST", "/api/projects/preview", body={"path": path})
        if response.status != 200:
            raise AssertionError(f"Preview failed: {response.status} {response.text}")
        return response.json()

    def register(self, path: str) -> dict[str, object]:
        preview = self.preview(path)
        response = self.request(
            "POST",
            "/api/projects",
            body={
                "path": path,
                "confirmed_path": preview["canonical_path"],
                "confirm": True,
            },
        )
        if response.status != 201:
            raise AssertionError(f"Registration failed: {response.status} {response.text}")
        return response.json()["project"]

    def open_sse(self, last_event_id: int | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5.0)
        headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Accept": "text/event-stream",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        connection.request("GET", "/api/events", headers=headers)
        return connection, connection.getresponse()
