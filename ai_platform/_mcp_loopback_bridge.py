from __future__ import annotations

import os
import select
import socket
import socketserver
import stat
import threading
from pathlib import Path


_MAX_CONNECTIONS = 8
_IDLE_TIMEOUT_SECONDS = 60.0


class _ProxyHandler(socketserver.BaseRequestHandler):
    server: "_MCPProxyServer"

    def handle(self) -> None:
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.settimeout(5.0)
        try:
            upstream.connect(self.server.socket_path)
        except OSError:
            upstream.close()
            return

        client = self.request
        client.settimeout(None)
        upstream.settimeout(None)
        peers = {client: upstream, upstream: client}
        readers = {client, upstream}
        try:
            while readers:
                readable, _, _ = select.select(
                    tuple(readers), (), (), _IDLE_TIMEOUT_SECONDS
                )
                if not readable:
                    return
                for source in readable:
                    try:
                        chunk = source.recv(65536)
                    except OSError:
                        return
                    if not chunk:
                        readers.discard(source)
                        try:
                            peers[source].shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    try:
                        peers[source].sendall(chunk)
                    except OSError:
                        return
        finally:
            upstream.close()


class _MCPProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True
    block_on_close = True

    def __init__(self, socket_path: str, port: int) -> None:
        self.socket_path = socket_path
        self._slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(("127.0.0.1", port), _ProxyHandler, bind_and_activate=True)

    def process_request(self, request: socket.socket, client_address: object) -> None:
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(
        self, request: socket.socket, client_address: object
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def create_mcp_loopback_proxy(
    socket_path: str | os.PathLike[str], port: int
) -> _MCPProxyServer:
    """Create a loopback-only TCP proxy to one private MCP Unix socket."""
    path = Path(socket_path)
    if (
        not path.is_absolute()
        or path.name != "mcp.sock"
        or path.is_symlink()
        or len(os.fsencode(path)) >= 108
        or isinstance(port, bool)
        or not isinstance(port, int)
        or not 0 <= port <= 65535
    ):
        raise ValueError("The MCP bridge configuration is invalid.")
    try:
        parent = path.parent.resolve(strict=True)
        parent_info = parent.stat()
        socket_info = path.lstat()
    except (OSError, RuntimeError) as exc:
        raise ValueError("The MCP Unix socket is unavailable.") from exc
    if (
        parent != path.parent
        or not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != os.geteuid()
        or stat.S_IMODE(parent_info.st_mode) & 0o077
        or not stat.S_ISSOCK(socket_info.st_mode)
        or socket_info.st_uid != os.geteuid()
        or stat.S_IMODE(socket_info.st_mode) & 0o077
    ):
        raise ValueError("The MCP Unix socket path is not private and safe.")
    return _MCPProxyServer(str(path), port)
