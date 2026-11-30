from __future__ import annotations

import argparse
import fcntl
import importlib.util
import os
import select
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path


def _enable_loopback() -> None:
    """Bring up only loopback in the otherwise empty network namespace."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
        request = bytearray(40)
        request[:2] = b"lo"
        fcntl.ioctl(control.fileno(), 0x8913, request, True)
        flags = struct.unpack_from("H", request, 16)[0]
        if not flags & 0x1:
            struct.pack_into("H", request, 16, flags | 0x1)
            fcntl.ioctl(control.fileno(), 0x8914, request, True)


class _BridgeHandler(socketserver.BaseRequestHandler):
    server: "_UnixBridgeServer"

    def handle(self) -> None:
        try:
            upstream = socket.create_connection(("127.0.0.1", self.server.port), timeout=5.0)
        except OSError:
            return
        client = self.request
        client.settimeout(None)
        upstream.settimeout(None)
        peers = {client: upstream, upstream: client}
        readers = {client, upstream}
        try:
            while readers:
                readable, _, _ = select.select(tuple(readers), (), (), 60.0)
                if not readable:
                    return
                for source in readable:
                    try:
                        payload = source.recv(65536)
                    except OSError:
                        return
                    if not payload:
                        readers.discard(source)
                        try:
                            peers[source].shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    try:
                        peers[source].sendall(payload)
                    except OSError:
                        return
        finally:
            upstream.close()


class _UnixBridgeServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, path: str, port: int) -> None:
        self.port = port
        super().__init__(path, _BridgeHandler)


def _parse_args() -> tuple[str, int, str | None, int | None, str | None, list[str]]:
    try:
        separator = sys.argv.index("--")
    except ValueError as exc:
        raise ValueError("missing OpenCode command separator") from exc
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--mcp-socket")
    parser.add_argument("--mcp-port", type=int)
    parser.add_argument("--mcp-bridge-module")
    options = parser.parse_args(sys.argv[1:separator])
    command = sys.argv[separator + 1:]
    socket_path = Path(options.socket)
    mcp_values = (options.mcp_socket, options.mcp_port, options.mcp_bridge_module)
    if any(value is not None for value in mcp_values) and not all(value is not None for value in mcp_values):
        raise ValueError("incomplete MCP bridge configuration")
    if (
        not command or not 1 <= options.port <= 65535
        or not socket_path.is_absolute() or socket_path.name != "opencode.sock"
        or not socket_path.parent.is_dir()
        or (options.mcp_socket is not None and (
            options.mcp_socket != "/run/ai-platform/mcp/mcp.sock"
            or isinstance(options.mcp_port, bool)
            or not isinstance(options.mcp_port, int)
            or not 1 <= options.mcp_port <= 65535
            or options.mcp_bridge_module != "/opt/ai-platform/mcp_bridge.py"
        ))
    ):
        raise ValueError("invalid OpenCode bridge configuration")
    return str(socket_path), options.port, options.mcp_socket, options.mcp_port, options.mcp_bridge_module, command


def main() -> int:
    socket_path, port, mcp_socket, mcp_port, mcp_module, command = _parse_args()
    _enable_loopback()
    mcp_proxy = None
    mcp_thread: threading.Thread | None = None
    if mcp_socket is not None and mcp_port is not None and mcp_module is not None:
        spec = importlib.util.spec_from_file_location("platform_mcp_bridge", mcp_module)
        if spec is None or spec.loader is None:
            raise RuntimeError("MCP bridge module could not be loaded")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        mcp_proxy = module.create_mcp_loopback_proxy(mcp_socket, mcp_port)
        mcp_thread = threading.Thread(
            target=mcp_proxy.serve_forever, name="opencode-mcp-loopback", daemon=True
        )
        mcp_thread.start()
    path = Path(socket_path)
    if path.exists() or path.is_symlink():
        raise RuntimeError("refusing to replace an existing bridge socket path")

    # Bind the private socket before launching OpenCode so callers can observe
    # a stable startup endpoint. Keep it listening-but-unserved until the
    # isolated API is ready; connections queue in the Unix socket backlog and
    # cannot race an unavailable upstream listener.
    old_umask = os.umask(0o177)
    try:
        server = _UnixBridgeServer(socket_path, port)
    finally:
        os.umask(old_umask)
    os.chmod(socket_path, 0o600)

    child: subprocess.Popen[bytes] | None = None
    server_thread: threading.Thread | None = None
    try:
        child = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=None, stderr=None,
            close_fds=True, start_new_session=False,
        )

        deadline = time.monotonic() + 30.0
        while child.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

        # Starting accept() only after the upstream listener is ready avoids
        # accepting a client and immediately resetting its connection.
        # If OpenCode exits early, still let the guardian observe its exit
        # normally; the socket is removed during cleanup below.
        server_thread = threading.Thread(
            target=server.serve_forever, name="opencode-unix-bridge", daemon=True
        )
        server_thread.start()
        while child.poll() is None:
            time.sleep(0.05)
        return child.returncode if child.returncode is not None else 1
    finally:
        server.shutdown()
        server.server_close()
        if server_thread is not None:
            server_thread.join(timeout=2.0)
        if mcp_proxy is not None:
            mcp_proxy.shutdown()
            mcp_proxy.server_close()
        if mcp_thread is not None:
            mcp_thread.join(timeout=2.0)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"OpenCode bridge startup failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
