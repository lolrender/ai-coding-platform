from __future__ import annotations

import math
import os
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .opencode import OpenCodeError, OpenCodeHealth, OpenCodeHTTPClient


class OpenCodeRuntimeError(Exception):
    """A fail-closed OpenCode process lifecycle error."""


@dataclass(frozen=True, slots=True)
class RuntimeSnapshot:
    pid: int
    port: int
    running: bool
    returncode: int | None
    stdout: str
    stderr: str


@dataclass(slots=True)
class OpenCodeRuntime:
    """Supervise one OpenCode server process without enabling agent execution.

    This is process lifecycle plumbing, not an OS sandbox. The supplied
    workspace is the child working directory; this class does not restrict
    filesystem access, network access, child-process behavior, or resources.
    """

    max_output_bytes: int = 64 * 1024
    termination_grace_seconds: float = 2.0
    _process: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _temporary: tempfile.TemporaryDirectory[str] | None = field(default=None, init=False, repr=False)
    _password: str | None = field(default=None, init=False, repr=False)
    _port: int | None = field(default=None, init=False, repr=False)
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

    def start(
        self,
        executable: str | os.PathLike[str],
        workspace: str | os.PathLike[str],
    ) -> RuntimeSnapshot:
        with self._lock:
            if self._closed:
                raise OpenCodeRuntimeError("This OpenCode runtime has been closed.")
            if self._process is not None:
                raise OpenCodeRuntimeError("This OpenCode runtime has already been started.")

            binary = self._validated_executable(executable)
            working_directory = self._validated_directory(workspace, "workspace")
            temporary = tempfile.TemporaryDirectory(prefix="ai-platform-opencode-")
            root = Path(temporary.name)
            home = root / "home"
            config = root / "config"
            data = root / "data"
            state = root / "state"
            temp = root / "tmp"
            for directory in (home, config, data, state, temp):
                directory.mkdir(mode=0o700)

            password = secrets.token_urlsafe(32)
            port = self._available_loopback_port()
            environment = {
                "PATH": os.defpath,
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(config),
                "XDG_DATA_HOME": str(data),
                "XDG_STATE_HOME": str(state),
                "TMPDIR": str(temp),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "OPENCODE_SERVER_USERNAME": "opencode",
                "OPENCODE_SERVER_PASSWORD": password,
            }
            command = [
                str(binary),
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(port),
            ]
            try:
                process = subprocess.Popen(
                    command,
                    cwd=working_directory,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    close_fds=True,
                    start_new_session=True,
                    bufsize=0,
                )
            except (OSError, ValueError) as exc:
                temporary.cleanup()
                raise OpenCodeRuntimeError("OpenCode server process could not be started.") from exc

            self._temporary = temporary
            self._process = process
            self._password = password
            self._port = port
            assert process.stdout is not None
            assert process.stderr is not None
            self._threads = [
                threading.Thread(
                    target=self._drain,
                    args=(process.stdout, self._stdout),
                    name="opencode-stdout",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._drain,
                    args=(process.stderr, self._stderr),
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
            if self._password:
                stdout = stdout.replace(self._password, "[REDACTED]")
                stderr = stderr.replace(self._password, "[REDACTED]")
            return RuntimeSnapshot(
                pid=process.pid,
                port=self._port,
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
            port = self._port
            password = self._password
        if process is None or port is None or password is None:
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
                    port,
                    password,
                    timeout=min(0.5, remaining),
                )
                return client.health()
            except OpenCodeError as exc:
                last_error = exc
            time.sleep(min(float(poll_interval), max(0.0, deadline - time.monotonic())))

    def connection_details(self) -> tuple[str, int, str]:
        """Return the loopback endpoint and per-process password to trusted adapter code."""
        with self._lock:
            if self._process is None or self._password is None or self._port is None:
                raise OpenCodeRuntimeError("OpenCode runtime has not been started.")
            if self._process.poll() is not None:
                raise OpenCodeRuntimeError("OpenCode server process is not running.")
            return "127.0.0.1", self._port, self._password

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
        return self.snapshot()

    def stop(self) -> RuntimeSnapshot:
        with self._lock:
            process = self._process
            grace = self.termination_grace_seconds
        if process is None:
            raise OpenCodeRuntimeError("OpenCode runtime has not been started.")

        # The session leader can exit on SIGTERM while a descendant ignores it.
        # Waiting only for the leader would leave that descendant running.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass

        # Reap any remaining members of the dedicated process group even when
        # the original leader has already exited. This is best-effort cleanup;
        # it is not a substitute for an OS supervisor surviving app crashes.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        if process.poll() is None:
            process.wait(timeout=grace)
        for thread in self._threads:
            thread.join(timeout=1)
        return self.snapshot()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            process = self._process
        if process is not None:
            self.stop()
        with self._lock:
            for thread in self._threads:
                thread.join(timeout=1)
            if self._temporary is not None:
                self._temporary.cleanup()
                self._temporary = None
            self._password = None
            self._closed = True

    def __enter__(self) -> "OpenCodeRuntime":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
