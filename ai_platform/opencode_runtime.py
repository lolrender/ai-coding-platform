from __future__ import annotations

import json
import math
import os
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .files import ProjectFiles
from .mcp_server import MCPHTTPServer
from .opencode import OpenCodeError, OpenCodeHealth, OpenCodeHTTPClient
from .opencode_sandbox import (
    SandboxUnavailable,
    build_filesystem_sandbox_command,
    build_sandbox_environment,
    resolve_bwrap,
    resolve_systemd_run,
)


class OpenCodeRuntimeError(Exception):
    """A fail-closed OpenCode process lifecycle error."""


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    pid: int
    port: int
    socket_path: str
    running: bool
    returncode: int | None
    stdout: str
    stderr: str


@dataclass(slots=True)
class OpenCodeRuntime:
    """Supervise one OpenCode server through an independent crash guardian.

    OpenCode runs in a network namespace with loopback-only access. A private
    Unix-socket bridge exposes its local API to the host. The child environment
    contains no provider credentials or server password. A user systemd scope
    enforces cgroup memory, CPU, and task-count limits; inherited rlimits cap
    file size and descriptors and disable core dumps. Startup fails closed if
    any required isolation or resource-control layer is unavailable.
    """

    max_output_bytes: int = 64 * 1024
    termination_grace_seconds: float = 2.0
    bwrap_executable: str | os.PathLike[str] | None = None
    systemd_run_executable: str | os.PathLike[str] | None = None
    max_memory_bytes: int = 1024 * 1024 * 1024
    cpu_quota_percent: int = 150
    max_tasks: int = 128
    max_runtime_seconds: float = 3600.0
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _temporary: tempfile.TemporaryDirectory[str] | None = field(default=None, init=False, repr=False)
    _port: int | None = field(default=None, init=False, repr=False)
    _socket_path: Path | None = field(default=None, init=False, repr=False)
    _mcp_server: MCPHTTPServer | None = field(default=None, init=False, repr=False)
    _mcp_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _mcp_token: str | None = field(default=None, init=False, repr=False)
    _mcp_port: int | None = field(default=None, init=False, repr=False)
    _child_pid: int | None = field(default=None, init=False, repr=False)
    _stdout: bytearray = field(default_factory=bytearray, init=False, repr=False)
    _stderr: bytearray = field(default_factory=bytearray, init=False, repr=False)
    _threads: list[threading.Thread] = field(default_factory=list, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_output_bytes, bool)
            or not isinstance(self.max_output_bytes, int)
            or not 1 <= self.max_output_bytes <= 4 * 1024 * 1024
        ):
            raise ValueError("OpenCode output limit must be between 1 byte and 4 MiB.")
        if (
            isinstance(self.termination_grace_seconds, bool)
            or not isinstance(self.termination_grace_seconds, (int, float))
            or not math.isfinite(self.termination_grace_seconds)
            or not 0.05 <= self.termination_grace_seconds <= 30
        ):
            raise ValueError("OpenCode termination grace must be between 0.05 and 30 seconds.")
        if (
            isinstance(self.max_memory_bytes, bool)
            or not isinstance(self.max_memory_bytes, int)
            or not 256 * 1024 * 1024 <= self.max_memory_bytes <= 4 * 1024 * 1024 * 1024
        ):
            raise ValueError("OpenCode memory limit must be between 256 MiB and 4 GiB.")
        if (
            isinstance(self.cpu_quota_percent, bool)
            or not isinstance(self.cpu_quota_percent, int)
            or not 10 <= self.cpu_quota_percent <= 400
        ):
            raise ValueError("OpenCode CPU quota must be between 10 and 400 percent.")
        if (
            isinstance(self.max_tasks, bool)
            or not isinstance(self.max_tasks, int)
            or not 16 <= self.max_tasks <= 512
        ):
            raise ValueError("OpenCode task limit must be between 16 and 512.")
        if (
            isinstance(self.max_runtime_seconds, bool)
            or not isinstance(self.max_runtime_seconds, (int, float))
            or not math.isfinite(self.max_runtime_seconds)
            or not 0.1 <= self.max_runtime_seconds <= 86400
        ):
            raise ValueError("OpenCode runtime limit must be between 0.1 seconds and 24 hours.")

    @staticmethod
    def _validated_directory(value: str | os.PathLike[str], label: str) -> Path:
        candidate = Path(value)
        if candidate.is_symlink():
            raise OpenCodeRuntimeError(f"OpenCode {label} must not be a symlink.")
        try:
            resolved = candidate.resolve(strict=True)
            info = resolved.stat()
        except (OSError, RuntimeError) as exc:
            raise OpenCodeRuntimeError(f"OpenCode {label} is unavailable.") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise OpenCodeRuntimeError(f"OpenCode {label} must be a directory.")
        if not os.access(resolved, os.R_OK | os.X_OK):
            raise OpenCodeRuntimeError(f"OpenCode {label} is not accessible.")
        return resolved

    @staticmethod
    def _validated_executable(value: str | os.PathLike[str]) -> Path:
        candidate = Path(value)
        if not candidate.is_absolute() or candidate.is_symlink():
            raise OpenCodeRuntimeError("OpenCode executable must be an absolute, non-symlink path.")
        try:
            resolved = candidate.resolve(strict=True)
            info = resolved.stat()
        except (OSError, RuntimeError) as exc:
            raise OpenCodeRuntimeError("OpenCode executable is unavailable.") from exc
        if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
            raise OpenCodeRuntimeError("OpenCode executable must be a regular executable file.")
        return resolved

    @staticmethod
    def _available_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            listener.bind(("127.0.0.1", 0))
            return int(listener.getsockname()[1])

    @staticmethod
    def _write_mcp_opencode_config(path: Path, port: int, token: str) -> None:
        """Write the per-run OpenCode MCP configuration outside the project workspace."""
        if (
            isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
            or not isinstance(token, str) or not token or len(token) > 256
        ):
            raise ValueError("The per-run MCP configuration is invalid.")
        try:
            parent = path.parent.lstat()
        except OSError as exc:
            raise OpenCodeRuntimeError("The private OpenCode config directory is unavailable.") from exc
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid()
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise OpenCodeRuntimeError("The OpenCode config directory must be private and owned by this user.")

        payload = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "platform": {
                    "type": "remote",
                    "url": f"http://127.0.0.1:{port}/mcp",
                    "enabled": True,
                    "headers": {"Authorization": f"Bearer {token}"},
                    "oauth": False,
                    "timeout": 5000,
                }
            },
        }
        encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise OpenCodeRuntimeError("The OpenCode MCP config file is not private.")
            view = memoryview(encoded)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("short write while creating OpenCode MCP config")
                view = view[written:]
            os.fsync(descriptor)
        except BaseException:
            try:
                path.unlink()
            except OSError:
                pass
            raise
        finally:
            os.close(descriptor)

    def start(
        self,
        executable: str | os.PathLike[str],
        workspace: str | os.PathLike[str],
        *,
        mcp_files: ProjectFiles | None = None,
    ) -> RuntimeSnapshot:
        with self._lock:
            if self._closed:
                raise OpenCodeRuntimeError("This OpenCode runtime has been closed.")
            if self._process is not None:
                raise OpenCodeRuntimeError("This OpenCode runtime has already been started.")

            if mcp_files is not None and not isinstance(mcp_files, ProjectFiles):
                raise ValueError("OpenCode MCP access requires a ProjectFiles instance.")
            binary = self._validated_executable(executable)
            working_directory = self._validated_directory(workspace, "workspace")
            if mcp_files is not None:
                try:
                    mcp_root = Path(mcp_files.root).resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise ValueError("The MCP workspace root is unavailable.") from exc
                if mcp_root != working_directory:
                    raise ValueError("The MCP workspace root must match the isolated workspace.")
            try:
                bwrap = resolve_bwrap(self.bwrap_executable)
                systemd_run = resolve_systemd_run(self.systemd_run_executable)
            except SandboxUnavailable as exc:
                raise OpenCodeRuntimeError(
                    "OpenCode requires Bubblewrap and systemd-run for isolation and hard resource limits."
                ) from exc
            temporary = tempfile.TemporaryDirectory(prefix="ai-platform-opencode-")
            root = Path(temporary.name)
            runtime_root = root / "runtime"
            runtime_root.mkdir(mode=0o700)
            home = runtime_root / "home"
            config = runtime_root / "config"
            data = runtime_root / "data"
            state = runtime_root / "state"
            temp = runtime_root / "tmp"
            for directory in (home, config, data, state, temp):
                directory.mkdir(mode=0o700)

            port = self._available_loopback_port()
            socket_path = runtime_root / "opencode.sock"
            mcp_socket_path: Path | None = None
            mcp_token: str | None = None
            mcp_port: int | None = None
            mcp_server: MCPHTTPServer | None = None
            mcp_thread: threading.Thread | None = None
            if mcp_files is not None:
                mcp_socket_dir = runtime_root / "mcp"
                mcp_socket_dir.mkdir(mode=0o700)
                mcp_socket_path = mcp_socket_dir / "mcp.sock"
                mcp_token = secrets.token_urlsafe(32)
                mcp_port = self._available_loopback_port()
                while mcp_port == port:
                    mcp_port = self._available_loopback_port()
                try:
                    mcp_server = MCPHTTPServer(mcp_socket_path, mcp_token, mcp_files)
                    mcp_thread = threading.Thread(
                        target=mcp_server.serve_forever,
                        name="opencode-mcp-server",
                        daemon=True,
                    )
                    mcp_thread.start()
                    self._write_mcp_opencode_config(config / "opencode.json", mcp_port, mcp_token)
                except (OSError, ValueError, OpenCodeRuntimeError) as exc:
                    if mcp_server is not None:
                        if mcp_thread is not None and mcp_thread.is_alive():
                            mcp_server.close()
                            mcp_thread.join(timeout=2)
                        else:
                            mcp_server.server_close()
                    temporary.cleanup()
                    raise OpenCodeRuntimeError("OpenCode MCP server could not be initialized safely.") from exc
            environment = build_sandbox_environment()
            if mcp_socket_path is not None:
                # The config file contains the per-run bearer token. Only its
                # private path is passed in the environment, never the token.
                environment["OPENCODE_CONFIG"] = "/run/ai-platform/config/opencode.json"
            bridge_path = Path(__file__).with_name("_opencode_bridge.py")
            try:
                command = build_filesystem_sandbox_command(
                    bwrap=bwrap,
                    executable=binary,
                    arguments=[
                        "serve",
                        "--hostname",
                        "127.0.0.1",
                        "--port",
                        str(port),
                    ],
                    workspace=working_directory,
                    runtime_root=runtime_root,
                    network_isolated=True,
                    bridge_script=bridge_path,
                    python_executable=Path(sys.executable).resolve(strict=True),
                    python_prefix=Path(sys.prefix).resolve(strict=True),
                    api_socket_path=socket_path,
                    internal_port=port,
                    mcp_bridge_script=(
                        Path(__file__).with_name("_mcp_loopback_bridge.py")
                        if mcp_socket_path is not None else None
                    ),
                    mcp_socket_path=mcp_socket_path,
                    mcp_port=mcp_port,
                )
            except (SandboxUnavailable, OSError, ValueError) as exc:
                if mcp_server is not None:
                    mcp_server.close()
                if mcp_thread is not None:
                    mcp_thread.join(timeout=2)
                temporary.cleanup()
                raise OpenCodeRuntimeError(
                    "OpenCode cannot start because its network/filesystem sandbox could not be built."
                ) from exc
            guardian_path = Path(__file__).with_name("_opencode_guardian.py")
            status_path = root / "guardian-status.json"
            scope_command = [
                str(systemd_run),
                "--user",
                "--scope",
                "--property=MemoryAccounting=yes",
                "--property=CPUAccounting=yes",
                "--property=TasksAccounting=yes",
                f"--property=MemoryMax={self.max_memory_bytes}",
                "--property=MemorySwapMax=0",
                f"--property=CPUQuota={self.cpu_quota_percent}%",
                f"--property=TasksMax={self.max_tasks}",
                "--",
                sys.executable,
                str(guardian_path),
                str(status_path),
            ]
            scope_environment = {
                key: os.environ[key]
                for key in (
                    "PATH", "HOME", "LANG", "LC_ALL", "XDG_RUNTIME_DIR",
                    "DBUS_SESSION_BUS_ADDRESS", "SYSTEMD_BUS_ADDRESS",
                )
                if key in os.environ
            }
            scope_environment.setdefault("PATH", os.defpath)
            scope_environment.setdefault("LANG", "C.UTF-8")
            scope_environment.setdefault("LC_ALL", "C.UTF-8")
            try:
                guardian = subprocess.Popen(
                    scope_command,
                    cwd=working_directory,
                    env=scope_environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    close_fds=True,
                    start_new_session=True,
                    bufsize=0,
                )
                assert guardian.stdin is not None
                guardian.stdin.write(
                    json.dumps(
                        {
                            "command": command,
                            "cwd": str(working_directory),
                            "environment": environment,
                            "termination_grace_seconds": self.termination_grace_seconds,
                            "max_runtime_seconds": self.max_runtime_seconds,
                        },
                        separators=(",", ":"),
                    ).encode("utf-8") + b"\n"
                )
                guardian.stdin.flush()
                deadline = time.monotonic() + 5.0
                while not status_path.exists() and guardian.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                if not status_path.exists():
                    raise OpenCodeRuntimeError("OpenCode guardian did not complete its startup handshake.")
                response = json.loads(status_path.read_text(encoding="utf-8"))
                status_path.unlink()
                if not isinstance(response, dict) or not isinstance(response.get("pid"), int):
                    raise OpenCodeRuntimeError("OpenCode guardian could not start the server process.")
                child_pid = response["pid"]
            except (OSError, ValueError, subprocess.SubprocessError, OpenCodeRuntimeError) as exc:
                try:
                    if "guardian" in locals() and guardian.stdin is not None:
                        guardian.stdin.close()
                        guardian.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    if "guardian" in locals() and guardian.poll() is None:
                        guardian.kill()
                        guardian.wait()
                if mcp_server is not None:
                    mcp_server.close()
                if mcp_thread is not None:
                    mcp_thread.join(timeout=2)
                temporary.cleanup()
                if isinstance(exc, OpenCodeRuntimeError):
                    raise
                raise OpenCodeRuntimeError(
                    "OpenCode resource-limited guardian could not be started."
                ) from exc

            self._temporary = temporary
            self._process = guardian
            self._child_pid = child_pid
            self._port = port
            self._socket_path = socket_path
            self._mcp_server = mcp_server
            self._mcp_thread = mcp_thread
            self._mcp_token = mcp_token
            self._mcp_port = mcp_port
            assert guardian.stdout is not None
            assert guardian.stderr is not None
            self._threads = [
                threading.Thread(
                    target=self._drain,
                    args=(guardian.stdout, self._stdout),
                    name="opencode-stdout",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._drain,
                    args=(guardian.stderr, self._stderr),
                    name="opencode-stderr",
                    daemon=True,
                ),
            ]
            for thread in self._threads:
                thread.start()
            return self.snapshot()

    def _drain(self, stream, destination: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    return
                with self._lock:
                    destination.extend(chunk)
                    overflow = len(destination) - self.max_output_bytes
                    if overflow > 0:
                        del destination[:overflow]
        except (OSError, ValueError):
            return

    def snapshot(self) -> RuntimeSnapshot:
        with self._lock:
            process = self._process
            if process is None or self._port is None:
                raise OpenCodeRuntimeError("OpenCode runtime has not been started.")
            stdout = bytes(self._stdout).decode("utf-8", "replace")
            stderr = bytes(self._stderr).decode("utf-8", "replace")
            return RuntimeSnapshot(
                pid=self._child_pid or process.pid,
                port=self._port,
                socket_path=str(self._socket_path) if self._socket_path is not None else "",
                running=process.poll() is None,
                returncode=process.poll(),
                stdout=stdout,
                stderr=stderr,
            )

    def wait_until_ready(
        self,
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.1,
    ) -> OpenCodeHealth:
        """Wait for the authenticated OpenCode health endpoint or fail closed.

        This verifies only that the expected local server API is responding.
        It does not verify agent permissions, sandboxing, or provider readiness.
        """
        for value, label, minimum, maximum in (
            (timeout, "readiness timeout", 0.05, 60.0),
            (poll_interval, "readiness poll interval", 0.01, 1.0),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not minimum <= value <= maximum
            ):
                raise ValueError(
                    f"OpenCode {label} must be between {minimum:g} and {maximum:g} seconds."
                )

        with self._lock:
            process = self._process
            socket_path = self._socket_path
        if process is None or socket_path is None:
            raise OpenCodeRuntimeError("OpenCode runtime has not been started.")

        deadline = time.monotonic() + float(timeout)
        last_error: OpenCodeError | None = None
        while True:
            returncode = process.poll()
            if returncode is not None:
                raise OpenCodeRuntimeError(
                    f"OpenCode server exited before becoming ready (exit code {returncode})."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = f" Last probe: {last_error}" if last_error is not None else ""
                raise OpenCodeRuntimeError(
                    "OpenCode server did not become healthy before the readiness deadline."
                    + detail
                )
            try:
                client = OpenCodeHTTPClient(
                    unix_socket_path=socket_path,
                    timeout=min(0.5, remaining),
                )
                return client.health()
            except OpenCodeError as exc:
                last_error = exc
            time.sleep(min(float(poll_interval), max(0.0, deadline - time.monotonic())))

    def api_socket_path(self) -> Path:
        """Return the private Unix socket path used by the host-side adapter."""
        with self._lock:
            if self._process is None or self._socket_path is None:
                raise OpenCodeRuntimeError("OpenCode runtime has not been started.")
            if self._process.poll() is not None:
                raise OpenCodeRuntimeError("OpenCode server process is not running.")
            return self._socket_path

    def mcp_connection(self) -> tuple[str, str]:
        """Return the sandbox-local MCP URL and its per-run bearer token."""
        with self._lock:
            if (
                self._process is None or self._process.poll() is not None
                or self._mcp_server is None or self._mcp_port is None
                or self._mcp_token is None
            ):
                raise OpenCodeRuntimeError("OpenCode MCP access is not enabled for this runtime.")
            return f"http://127.0.0.1:{self._mcp_port}/mcp", self._mcp_token

    def _stop_mcp_server(self) -> None:
        with self._lock:
            server = self._mcp_server
            thread = self._mcp_thread
            self._mcp_server = None
            self._mcp_thread = None
            self._mcp_token = None
            self._mcp_port = None
        if server is not None:
            server.close()
        if thread is not None:
            thread.join(timeout=2)

    def wait(self, timeout: float | None = None) -> RuntimeSnapshot:
        with self._lock:
            process = self._process
        if process is None:
            raise OpenCodeRuntimeError("OpenCode runtime has not been started.")
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise
        for thread in self._threads:
            thread.join(timeout=1)
        self._stop_mcp_server()
        return self.snapshot()

    def stop(self) -> RuntimeSnapshot:
        with self._lock:
            process = self._process
            grace = self.termination_grace_seconds
        if process is None:
            raise OpenCodeRuntimeError("OpenCode runtime has not been started.")

        # The guardian owns the OpenCode process group. Closing its control
        # channel after a stop request also makes cleanup happen if this app
        # disappears before the request is fully handled.
        if process.stdin is not None and not process.stdin.closed:
            try:
                process.stdin.write(b'{"command":"stop"}\n')
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=grace + 5.0)
        except subprocess.TimeoutExpired:
            child_pid = self._child_pid
            if child_pid is not None:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.kill()
            process.wait(timeout=grace + 1.0)
        for thread in self._threads:
            thread.join(timeout=1)
        self._stop_mcp_server()
        return self.snapshot()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            process = self._process
        if process is not None:
            self.stop()
        self._stop_mcp_server()
        with self._lock:
            for thread in self._threads:
                thread.join(timeout=1)
            if self._temporary is not None:
                self._temporary.cleanup()
                self._temporary = None
            self._closed = True

    def __enter__(self) -> "OpenCodeRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
