from __future__ import annotations

import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_platform.opencode import (
    OpenCodeHTTPClient,
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)


class OpenCodeFixtureHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    expected_authorization = ""
    reject_auth = False
    health_version = "1.19.4"
    agent_permission_data = [{"permission": "*", "pattern": "*", "action": "deny"}]
    tool_ids_data = ["bash", "read", "platform_read"]
    mcp_status_data = {"platform": {"status": "connected"}}
    requests: list[tuple[str, str, dict[str, object] | None]] = []

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _read_body(self) -> dict[str, object] | None:
        length = int(self.headers.get("Content-Length", "0"))
        if not length:
            return None
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        return value if isinstance(value, dict) else None

    def _json(self, status: int, value: object) -> None:
        payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        if self.reject_auth:
            self._json(401, {"error": "unauthorized"})
            return False
        if self.headers.get("Authorization") != self.expected_authorization:
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self) -> None:
        if not self._authorized():
            return
        self.requests.append(("GET", self.path, None))
        if self.path == "/global/health":
            self._json(200, {"healthy": True, "version": self.health_version})
        elif self.path == "/agent":
            self._json(200, [{"name": "platform", "mode": "primary", "permission": self.agent_permission_data}])
        elif self.path == "/experimental/tool/ids":
            self._json(200, self.tool_ids_data)
        elif self.path == "/mcp":
            self._json(200, self.mcp_status_data)
        elif self.path == "/session/status":
            self._json(200, {"ses_fixture": {"type": "idle"}})
        elif self.path == "/session/ses_fixture/message?limit=2":
            self._json(200, [{"info": {"id": "msg_1"}, "parts": []}])
        elif self.path == "/session/ses_fixture/diff":
            self._json(200, [{"file": "main.py", "status": "modified"}])
        elif self.path == "/bad-json":
            payload = b"not-json"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/large":
            payload = b"x" * 128
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/event":
            payload = (
                b": connected\n"
                b"id: 1\n"
                b"event: session.text.delta\n"
                b'data: {"sessionID":"ses_fixture",\n'
                b'data: "text":"hello"}\n'
                b"\n"
                b"data: plain-message\n"
                b"\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            return
        body = self._read_body()
        self.requests.append(("POST", self.path, body))
        if self.path == "/session":
            self._json(201, {"id": "ses_fixture", "title": (body or {}).get("title", "")})
        elif self.path in {
            "/session/ses_fixture/prompt_async",
            "/session/ses_fixture/abort",
            "/session/ses_fixture/permissions/perm_fixture",
        }:
            if self.path.endswith("/prompt_async"):
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._json(200, True)
        else:
            self._json(404, {"error": "not found"})


class OpenCodeHTTPClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.username = "opencode"
        cls.password = "fixture-secret"
        OpenCodeFixtureHandler.expected_authorization = "Basic " + base64.b64encode(
            f"{cls.username}:{cls.password}".encode()
        ).decode()
        OpenCodeFixtureHandler.reject_auth = False
        OpenCodeFixtureHandler.health_version = "1.19.4"
        OpenCodeFixtureHandler.agent_permission_data = [{"permission": "*", "pattern": "*", "action": "deny"}]
        OpenCodeFixtureHandler.tool_ids_data = ["bash", "read", "platform_read"]
        OpenCodeFixtureHandler.mcp_status_data = {"platform": {"status": "connected"}}
        OpenCodeFixtureHandler.requests = []
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeFixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        OpenCodeFixtureHandler.requests = []
        OpenCodeFixtureHandler.reject_auth = False
        OpenCodeFixtureHandler.health_version = "1.19.4"
        OpenCodeFixtureHandler.agent_permission_data = [{"permission": "*", "pattern": "*", "action": "deny"}]
        OpenCodeFixtureHandler.tool_ids_data = ["bash", "read", "platform_read"]
        OpenCodeFixtureHandler.mcp_status_data = {"platform": {"status": "connected"}}
        self.client = OpenCodeHTTPClient(self.port, self.password)

    def test_client_requires_literal_loopback_and_valid_limits(self) -> None:
        with self.assertRaises(ValueError):
            OpenCodeHTTPClient(self.port, self.password, host="localhost")
        with self.assertRaises(ValueError):
            OpenCodeHTTPClient(self.port, self.password, host="0.0.0.0")
        with self.assertRaises(ValueError):
            OpenCodeHTTPClient(0, self.password)
        with self.assertRaises(ValueError):
            OpenCodeHTTPClient(self.port, "")
        with self.assertRaises(ValueError):
            OpenCodeHTTPClient(self.port, self.password, stream_timeout=0)

    def test_health_uses_basic_auth_and_parses_semver(self) -> None:
        health = self.client.health()
        self.assertTrue(health.healthy)
        self.assertEqual(health.version, "1.19.4")
        self.assertEqual(health.version_tuple, (1, 19, 4))
        self.assertEqual(OpenCodeFixtureHandler.requests[0][:2], ("GET", "/global/health"))

    def test_health_rejects_invalid_server_version(self) -> None:
        OpenCodeFixtureHandler.health_version = "not-a-version"
        with self.assertRaises(OpenCodeProtocolError):
            self.client.health()

    def test_session_creation_and_async_prompt(self) -> None:
        session = self.client.create_session("Fixture session")
        self.assertEqual(session["id"], "ses_fixture")
        tool_filter = self.client.tool_filter({"platform_read"})
        self.client.submit_prompt(
            "ses_fixture",
            "Inspect this fixture only.",
            agent="platform",
            tools=tool_filter,
        )
        requests = OpenCodeFixtureHandler.requests
        self.assertEqual(requests[0], ("POST", "/session", {"title": "Fixture session"}))
        self.assertEqual(requests[1], ("GET", "/experimental/tool/ids", None))
        self.assertEqual(
            requests[2],
            (
                "POST",
                "/session/ses_fixture/prompt_async",
                {
                    "parts": [{"type": "text", "text": "Inspect this fixture only."}],
                    "agent": "platform",
                    "tools": {"bash": False, "platform_read": True, "read": False},
                },
            ),
        )

    def test_agent_must_have_a_final_default_deny_rule(self) -> None:
        self.assertEqual(self.client.agent_permissions("platform"), [
            {"permission": "*", "pattern": "*", "action": "deny"}
        ])
        self.client.verify_agent_default_deny("platform")
        OpenCodeFixtureHandler.agent_permission_data = [
            {"permission": "*", "pattern": "*", "action": "allow"}
        ]
        with self.assertRaises(OpenCodeProtocolError):
            self.client.verify_agent_default_deny("platform")

    def test_tool_filter_disables_every_unapproved_tool(self) -> None:
        self.assertEqual(
            self.client.tool_ids(),
            frozenset({"bash", "read", "platform_read"}),
        )
        self.assertEqual(
            self.client.tool_filter({"platform_read"}),
            {"bash": False, "platform_read": True, "read": False},
        )
        with self.assertRaises(OpenCodeProtocolError):
            self.client.tool_filter({"not-registered"})

    def test_platform_mcp_must_be_connected(self) -> None:
        self.client.verify_mcp_connected("platform")
        OpenCodeFixtureHandler.mcp_status_data = {"platform": {"status": "failed", "error": "fixture"}}
        with self.assertRaises(OpenCodeProtocolError):
            self.client.verify_mcp_connected("platform")

    def test_status_messages_diff_abort_and_one_time_permission(self) -> None:
        self.assertIn("ses_fixture", self.client.session_status())
        self.assertEqual(len(self.client.messages("ses_fixture", limit=2)), 1)
        self.assertEqual(self.client.diff("ses_fixture")[0]["file"], "main.py")
        self.assertTrue(self.client.abort("ses_fixture"))
        self.assertEqual(OpenCodeFixtureHandler.requests[-1], ("POST", "/session/ses_fixture/abort", None))
        self.assertTrue(self.client.reply_permission("ses_fixture", "perm_fixture", "once"))
        last = OpenCodeFixtureHandler.requests[-1]
        self.assertEqual(
            last,
            (
                "POST",
                "/session/ses_fixture/permissions/perm_fixture",
                {"response": "once"},
            ),
        )

    def test_permission_client_never_sends_persistent_approval(self) -> None:
        with self.assertRaises(ValueError):
            self.client.reply_permission("ses_fixture", "perm_fixture", "always")
        with self.assertRaises(ValueError):
            self.client.reply_permission("ses_fixture", "perm_fixture", ["once"])

    def test_sse_parser_handles_comments_multiline_data_and_ids(self) -> None:
        events = list(self.client.events())
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].event, "session.text.delta")
        self.assertEqual(events[0].event_id, "1")
        self.assertEqual(
            json.loads(events[0].data),
            {"sessionID": "ses_fixture", "text": "hello"},
        )
        self.assertEqual(events[1].event, "message")
        self.assertEqual(events[1].event_id, "1")
        self.assertEqual(events[1].data, "plain-message")

    def test_http_errors_do_not_echo_credentials_or_response_bodies(self) -> None:
        OpenCodeFixtureHandler.reject_auth = True
        with self.assertRaises(OpenCodeHTTPError) as caught:
            self.client.health()
        self.assertEqual(caught.exception.status, 401)
        self.assertNotIn(self.password, str(caught.exception))

    def test_invalid_json_and_oversized_responses_fail_closed(self) -> None:
        with self.assertRaises(OpenCodeProtocolError):
            self.client._json("GET", "/bad-json")
        small = OpenCodeHTTPClient(self.port, self.password, max_response_bytes=16)
        with self.assertRaises(OpenCodeProtocolError):
            small._json("GET", "/large")

    def test_invalid_health_and_request_values_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.client.submit_prompt("ses_fixture", "")
        with self.assertRaises(ValueError):
            self.client.submit_prompt("ses_fixture", "é" * 16385)
        with self.assertRaises(ValueError):
            self.client.messages("ses_fixture", limit=0)
        with self.assertRaises(ValueError):
            self.client._path("/bad\r\npath")
        with self.assertRaises(ValueError):
            self.client.create_session(" ")


if __name__ == "__main__":
    unittest.main()
