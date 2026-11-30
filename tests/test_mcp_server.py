from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from ai_platform.files import ProjectFiles
from ai_platform.mcp_server import MCPHTTPServer, MCP_PROTOCOL_VERSION


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: Path) -> None:
        super().__init__("localhost", timeout=2)
        self.socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.socket_path))


class MCPHTTPServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "src").mkdir()
        (self.workspace / "src" / "main.py").write_text("print('hello')\n", encoding="utf-8")
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git" / "config").write_text("private config", encoding="utf-8")
        self.socket_path = self.root / "mcp.sock"
        self.token = "t" * 48
        files = ProjectFiles(self.workspace, max_file_bytes=1024, max_dir_entries=100, max_path_length=4096)
        self.server = MCPHTTPServer(self.socket_path, self.token, files)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.session_id = self._initialize()

    def tearDown(self) -> None:
        self.server.close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def _request(
        self,
        payload: dict[str, object] | None,
        *,
        method: str = "POST",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object] | None, http.client.HTTPMessage]:
        connection = _UnixHTTPConnection(self.socket_path)
        request_headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if headers:
            request_headers.update(headers)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        connection.request(method, "/mcp", body=body, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        parsed = json.loads(raw) if raw else None
        result = response.status, parsed, response.headers
        connection.close()
        return result

    def _initialize(self) -> str:
        status, response, headers = self._request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1"},
            },
        })
        self.assertEqual(status, 200)
        self.assertEqual(response["result"]["protocolVersion"], MCP_PROTOCOL_VERSION)
        self.assertEqual(headers.get("MCP-Protocol-Version"), MCP_PROTOCOL_VERSION)
        session_id = headers.get("Mcp-Session-Id")
        self.assertTrue(session_id)
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": session_id, "MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
        )
        self.assertEqual(status, 202)
        return session_id

    def _session_headers(self) -> dict[str, str]:
        return {
            "Mcp-Session-Id": self.session_id,
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }

    def test_lists_only_read_only_workspace_tools(self) -> None:
        status, response, _ = self._request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=self._session_headers(),
        )
        self.assertEqual(status, 200)
        tools = response["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"list_workspace_files", "read_workspace_file"})
        self.assertTrue(all("read-only" in tool["description"] for tool in tools))

    def test_lists_workspace_without_exposing_git_metadata(self) -> None:
        status, response, _ = self._request(
            {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "list_workspace_files", "arguments": {}},
            },
            headers=self._session_headers(),
        )
        self.assertEqual(status, 200)
        result = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual([entry["name"] for entry in result["entries"]], ["src"])

    def test_reads_utf8_workspace_file(self) -> None:
        status, response, _ = self._request(
            {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "read_workspace_file", "arguments": {"path": "src/main.py"}},
            },
            headers=self._session_headers(),
        )
        self.assertEqual(status, 200)
        result = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(result["content"], "print('hello')\n")

    def test_rejects_git_metadata_paths_as_tool_errors(self) -> None:
        status, response, _ = self._request(
            {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "read_workspace_file", "arguments": {"path": ".git/config"}},
            },
            headers=self._session_headers(),
        )
        self.assertEqual(status, 200)
        self.assertTrue(response["result"]["isError"])

    def test_requires_bearer_authentication(self) -> None:
        last_error: OSError | None = None
        for _attempt in range(3):
            connection = _UnixHTTPConnection(self.socket_path)
            try:
                connection.request(
                    "POST",
                    "/mcp",
                    body=b'{}',
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                        "Connection": "close",
                    },
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 401)
                response.read()
                return
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError) as exc:
                last_error = exc
            finally:
                connection.close()
        self.fail(f"Unauthenticated MCP request could not reach the server: {last_error}")

    def test_rejects_non_loopback_origin(self) -> None:
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "id": 6, "method": "ping", "params": {}},
            headers={**self._session_headers(), "Origin": "https://attacker.invalid"},
        )
        self.assertEqual(status, 403)

    def test_requires_session_for_post_initialize_requests(self) -> None:
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
        )
        self.assertEqual(status, 400)

    def test_rejects_unsupported_protocol_version(self) -> None:
        status, response, _headers = self._request({
            "jsonrpc": "2.0", "id": 8, "method": "initialize",
            "params": {"protocolVersion": "2099-01-01", "capabilities": {}, "clientInfo": {}},
        })
        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["code"], -32602)

    def test_rejects_missing_protocol_header(self) -> None:
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {}},
            headers={"Mcp-Session-Id": self.session_id},
        )
        self.assertEqual(status, 400)

    def test_unknown_tool_is_rejected_without_running_a_handler(self) -> None:
        status, response, _headers = self._request(
            {
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "write_file", "arguments": {"path": "x", "content": "bad"}},
            },
            headers=self._session_headers(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["error"]["code"], -32602)

    def test_post_requires_json_and_event_stream_accept_types(self) -> None:
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "id": 12, "method": "ping", "params": {}},
            headers={**self._session_headers(), "Accept": "application/json"},
        )
        self.assertEqual(status, 406)

    def test_get_stream_is_not_exposed(self) -> None:
        status, _response, _headers = self._request(
            None, method="GET", headers=self._session_headers(),
        )
        self.assertEqual(status, 405)

    def test_delete_ends_only_the_requested_session(self) -> None:
        status, _response, _headers = self._request(
            None, method="DELETE", headers=self._session_headers(),
        )
        self.assertEqual(status, 204)
        status, _response, _headers = self._request(
            {"jsonrpc": "2.0", "id": 11, "method": "ping", "params": {}},
            headers=self._session_headers(),
        )
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
