from __future__ import annotations

import os
import socket
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path

from ai_platform._mcp_loopback_bridge import create_mcp_loopback_proxy


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        while True:
            data = self.request.recv(4096)
            if not data:
                return
            self.request.sendall(data)


class _UnixEchoServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


class MCPLoopbackBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.root.chmod(0o700)
        self.socket_path = self.root / "mcp.sock"
        self.upstream = _UnixEchoServer(str(self.socket_path), _EchoHandler)
        self.upstream_thread = threading.Thread(
            target=self.upstream.serve_forever, daemon=True
        )
        self.upstream_thread.start()
        os.chmod(self.socket_path, 0o600)
        self.proxy = create_mcp_loopback_proxy(self.socket_path, 0)
        self.proxy_thread = threading.Thread(
            target=self.proxy.serve_forever, daemon=True
        )
        self.proxy_thread.start()

    def tearDown(self) -> None:
        self.proxy.shutdown()
        self.proxy.server_close()
        self.proxy_thread.join(timeout=2)
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=2)
        self.temporary.cleanup()

    def test_forwards_bytes_to_only_the_configured_unix_socket(self) -> None:
        host, port = self.proxy.server_address
        self.assertEqual(host, "127.0.0.1")
        payload = b"POST /mcp HTTP/1.1\r\nHost: localhost\r\n\r\n{}"
        with socket.create_connection((host, port), timeout=2) as client:
            client.sendall(payload)
            self.assertEqual(client.recv(256), payload)

    def test_rejects_non_socket_and_symlink_paths(self) -> None:
        with self.assertRaises(ValueError):
            create_mcp_loopback_proxy(self.root / "missing.sock", 0)
        linked = self.root / "linked.sock"
        linked.symlink_to(self.socket_path)
        with self.assertRaises(ValueError):
            create_mcp_loopback_proxy(linked, 0)

    def test_rejects_unprivate_socket_directory(self) -> None:
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            create_mcp_loopback_proxy(self.socket_path, 0)


if __name__ == "__main__":
    unittest.main()
