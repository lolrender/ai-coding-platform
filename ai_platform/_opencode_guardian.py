from __future__ import annotations

import json
import os
import resource
import select
import signal
import subprocess
import sys
import threading
import time


_shutdown_requested = False


def _request_shutdown(_signum, _frame) -> None:
    global _shutdown_requested
    _shutdown_requested = True


def _forward(source, destination) -> None:
    writable = destination
    try:
        while True:
            chunk = source.read(4096)
            if not chunk:
                return
            if writable is not None:
                try:
                    writable.write(chunk)
                    writable.flush()
                except (BrokenPipeError, OSError, ValueError):
                    # The application may have crashed and closed its log
                    # pipes. Keep draining the child so it cannot block.
                    writable = None
    except (OSError, ValueError):
        return


def _terminate_group(child: subprocess.Popen[bytes], grace: float) -> None:
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

    deadline = time.monotonic() + grace
    while True:
        if child.poll() is None:
            try:
                child.wait(timeout=min(0.05, max(0.0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
        time.sleep(min(0.02, remaining))

    if child.poll() is None:
        child.wait(timeout=grace + 1.0)


def _apply_process_limits() -> None:
    """Apply inherited per-process limits in addition to the cgroup scope."""
    for limit, requested in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 256),
        (resource.RLIMIT_FSIZE, 256 * 1024 * 1024),
    ):
        _soft, hard = resource.getrlimit(limit)
        value = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
        resource.setrlimit(limit, (value, value))


def _write_status(path: str, payload: dict[str, object]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if os.write(descriptor, data) != len(data):
            raise OSError("short write while publishing guardian status")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main() -> int:
    status_path = ""
    try:
        if len(sys.argv) != 2:
            raise ValueError("invalid guardian status path")
        status_path = sys.argv[1]
        if not os.path.isabs(status_path):
            raise ValueError("guardian status path must be absolute")
        config_line = sys.stdin.readline(65537)
        if not config_line or len(config_line) > 65536:
            raise ValueError("missing or oversized guardian configuration")
        config = json.loads(config_line)
        command = config["command"]
        cwd = config["cwd"]
        environment = config["environment"]
        grace = float(config["termination_grace_seconds"])
        max_runtime = float(config["max_runtime_seconds"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(item, str) for item in command)
            or not isinstance(cwd, str)
            or not isinstance(environment, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in environment.items())
            or not 0.05 <= grace <= 30
            or not 0.1 <= max_runtime <= 86400
        ):
            raise ValueError("invalid guardian configuration")
        _apply_process_limits()
        child = subprocess.Popen(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
            bufsize=0,
        )
    except Exception:
        if status_path:
            try:
                _write_status(status_path, {"error": "startup_failed"})
            except OSError:
                pass
        return 1

    assert child.stdout is not None
    assert child.stderr is not None
    forwarders = [
        threading.Thread(target=_forward, args=(child.stdout, sys.stdout.buffer), daemon=True),
        threading.Thread(target=_forward, args=(child.stderr, sys.stderr.buffer), daemon=True),
    ]
    for thread in forwarders:
        thread.start()

    try:
        _write_status(status_path, {"pid": child.pid})
    except OSError:
        _terminate_group(child, grace)
        return 1

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)
    deadline = time.monotonic() + max_runtime
    while child.poll() is None and not _shutdown_requested and time.monotonic() < deadline:
        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
        if ready:
            command_line = sys.stdin.readline(4097)
            if not command_line:
                break
            try:
                request = json.loads(command_line)
            except json.JSONDecodeError:
                break
            if not isinstance(request, dict) or request.get("command") == "stop":
                break

    _terminate_group(child, grace)
    returncode = child.wait()
    for thread in forwarders:
        thread.join(timeout=2)
    return returncode if 0 <= returncode <= 255 else 1


if __name__ == "__main__":
    raise SystemExit(main())
