from __future__ import annotations

import json
import os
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


def main() -> int:
    try:
        status_fd = int(sys.argv[1])
        config_line = sys.stdin.readline(65537)
        if not config_line or len(config_line) > 65536:
            raise ValueError("missing or oversized guardian configuration")
        config = json.loads(config_line)
        command = config["command"]
        cwd = config["cwd"]
        environment = config["environment"]
        grace = float(config["termination_grace_seconds"])
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(item, str) for item in command)
            or not isinstance(cwd, str)
            or not isinstance(environment, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in environment.items())
            or not 0.05 <= grace <= 30
        ):
            raise ValueError("invalid guardian configuration")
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
        try:
            os.write(status_fd, b'{"error":"startup_failed"}\n')
            os.close(status_fd)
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
        os.write(status_fd, (json.dumps({"pid": child.pid}) + "\n").encode("utf-8"))
    finally:
        os.close(status_fd)

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)
    disconnected = False
    while child.poll() is None and not _shutdown_requested:
        ready, _, _ = select.select([sys.stdin], [], [], 0.1)
        if ready:
            command_line = sys.stdin.readline(4097)
            if not command_line:
                disconnected = True
                break
            try:
                request = json.loads(command_line)
            except json.JSONDecodeError:
                disconnected = True
                break
            if request.get("command") == "stop":
                disconnected = True
                break

    # Also reap descendants if the session leader exits on its own.
    _terminate_group(child, grace)
    returncode = child.wait()
    for thread in forwarders:
        thread.join(timeout=2)
    return returncode if 0 <= returncode <= 255 else 1


if __name__ == "__main__":
    raise SystemExit(main())
