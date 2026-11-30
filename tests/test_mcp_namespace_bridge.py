from __future__ import annotations

import http.client
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from ai_platform.files import ProjectFiles
from ai_platform.mcp_server import MCPHTTPServer
from ai_platform.opencode_sandbox import (
    build_filesystem_sandbox_command,
    build_sandbox_environment,
    resolve_bwrap,
)


@unittest.skipUnless(
    shutil.which("bwrap") and Path("/usr/bin/python3").exists(),
    "bubblewrap and system Python are required for the MCP namespace integration test",
)
class MCPNamespaceBridgeTests(unittest.TestCase):
    @staticmethod
    def _unused_port(exclude: set[int] | None = None) -> int:
        excluded = exclude or set()
        while True:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind(("127.0.0.1", 0))
                port = int(probe.getsockname()[1])
            if port not in excluded:
                return port

    def test_mcp_server_is_reachable_only_through_the_private_namespace_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "hello.txt").write_text("private workspace content", encoding="utf-8")
            runtime = root / "runtime"
            runtime.mkdir(mode=0o700)
            for name in ("home", "config", "data", "state", "tmp"):
                (runtime / name).mkdir(mode=0o700)

            token = "mcp-test-token-" + ("x" * 40)
            mcp_dir = runtime / "mcp"
            mcp_dir.mkdir(mode=0o700)
            mcp_socket = mcp_dir / "mcp.sock"
            files = ProjectFiles(
                workspace, max_file_bytes=4096, max_dir_entries=100, max_path_length=4096
            )
            mcp_server = MCPHTTPServer(mcp_socket, token, files)
            mcp_thread = threading.Thread(target=mcp_server.serve_forever, daemon=True)
            mcp_thread.start()
            process: subprocess.Popen[bytes] | None = None
            try:
                mcp_port = self._unused_port()
                opencode_port = self._unused_port({mcp_port})
                child = r"""
import http.client
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

opencode_port = int(sys.argv[sys.argv.index("--opencode-port") + 1])
mcp_port = int(sys.argv[sys.argv.index("--mcp-port") + 1])
token = sys.argv[sys.argv.index("--token") + 1]

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"healthy":true,"version":"1.2.3"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass

health_server = HTTPServer(("127.0.0.1", opencode_port), HealthHandler)
threading.Thread(target=health_server.serve_forever, daemon=True).start()

def mcp_request(payload, extra_headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", mcp_port, timeout=3)
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if extra_headers:
        headers.update(extra_headers)
    connection.request("POST", "/mcp", body=json.dumps(payload), headers=headers)
    response = connection.getresponse()
    raw = response.read()
    result = (response.status, json.loads(raw) if raw else None, response.headers)
    connection.close()
    return result

status, initialized, headers = mcp_request({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "namespace-test", "version": "1"},
    },
})
assert status == 200, (status, initialized)
session_id = headers.get("Mcp-Session-Id")
assert session_id, "MCP initialize did not return a session"
status, listed, _ = mcp_request(
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    {"Mcp-Session-Id": session_id, "MCP-Protocol-Version": "2025-11-25"},
)
assert status == 200, (status, listed)
names = {tool["name"] for tool in listed["result"]["tools"]}
assert names == {"list_workspace_files", "read_workspace_file"}, names
status, read, _ = mcp_request(
    {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "read_workspace_file",
            "arguments": {"path": "hello.txt"},
        },
    },
    {"Mcp-Session-Id": session_id, "MCP-Protocol-Version": "2025-11-25"},
)
assert status == 200, (status, read)
result = json.loads(read["result"]["content"][0]["text"])
assert result["content"] == "private workspace content", result
print("mcp-namespace-bridge-ok", flush=True)
health_server.shutdown()
health_server.server_close()
"""
                python = Path("/usr/bin/python3").resolve(strict=True)
                project = Path(__file__).resolve().parents[1]
                command = build_filesystem_sandbox_command(
                    bwrap=resolve_bwrap(),
                    executable=python,
                    arguments=[
                        "-c", child,
                        "--opencode-port", str(opencode_port),
                        "--mcp-port", str(mcp_port),
                        "--token", token,
                    ],
                    workspace=workspace,
                    runtime_root=runtime,
                    network_isolated=True,
                    bridge_script=project / "ai_platform" / "_opencode_bridge.py",
                    python_executable=python,
                    python_prefix=Path("/usr"),
                    api_socket_path=runtime / "opencode.sock",
                    internal_port=opencode_port,
                    mcp_bridge_script=project / "ai_platform" / "_mcp_loopback_bridge.py",
                    mcp_socket_path=mcp_socket,
                    mcp_port=mcp_port,
                )
                process = subprocess.Popen(
                    command,
                    cwd=workspace,
                    env=build_sandbox_environment(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
                stdout, stderr = process.communicate(timeout=15)
                if process.returncode != 0 and (
                    b"Operation not permitted" in stderr
                    or b"No permissions to create a new namespace" in stderr
                ):
                    self.skipTest(
                        "unprivileged network namespaces unavailable: "
                        + stderr.decode("utf-8", "replace").strip()
                    )
                self.assertEqual(process.returncode, 0, stderr.decode("utf-8", "replace"))
                self.assertIn(b"mcp-namespace-bridge-ok", stdout)
                self.assertEqual(mcp_socket.stat().st_mode & 0o777, 0o600)
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
                mcp_server.close()
                mcp_thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
