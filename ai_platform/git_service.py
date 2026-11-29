from __future__ import annotations

import array
import fcntl
import json
import os
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_platform.config import Config
from ai_platform.security import AppError


GIT_GLOBAL_FLAGS = ["--no-pager", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"]
GIT_SAFETY_C = [
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.pager=cat",
    "-c",
    "core.attributesFile=/dev/null",
    "-c",
    "core.excludesFile=/dev/null",
    "-c",
    "color.ui=false",
    "-c",
    "diff.noprefix=false",
    "-c",
    "submodule.recurse=false",
]


def _ensure_git_env_dirs(config: Config) -> tuple[Path, Path, Path]:
    base = Path(config.data_dir) / "git_env"
    home = base / "home"
    xdg = base / "xdg"
    tmp = Path(config.data_dir) / "tmp"

    for d in (base, home, xdg, tmp):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return home, xdg, tmp


def _build_env(config: Config, path: str | None = None) -> dict[str, str]:
    home, xdg, tmp = _ensure_git_env_dirs(config)
    env: dict[str, str] = {}
    env["PATH"] = path if path is not None else os.environ.get("PATH", "/usr/bin:/bin")
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(xdg)
    env["TMPDIR"] = str(tmp)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["TZ"] = "UTC"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    return env


def is_prohibited_config_key(key: str, val: str) -> bool:
    key_lower = key.strip().lower()
    val_str = val.strip()
    val_lower = val_str.lower()

    if key_lower == "include.path":
        return True
    if key_lower.startswith("includeif.") and key_lower.endswith(".path"):
        return True
    if key_lower == "core.worktree":
        return True
    if key_lower == "extensions.worktreeconfig":
        return val_lower not in ("", "false", "0", "no", "off")
    if key_lower == "core.fsmonitor":
        return val_lower not in ("", "false", "0", "no")
    if key_lower == "core.hookspath":
        return val_str not in ("", "/dev/null")
    if key_lower == "core.attributesfile":
        return val_str not in ("", "/dev/null")
    if key_lower == "diff.external":
        return True
    if key_lower.startswith("diff.") and key_lower.endswith(".command"):
        return True
    if key_lower.startswith("diff.") and key_lower.endswith(".textconv"):
        return True
    if key_lower.startswith("filter.") and key_lower.endswith(".clean"):
        return True
    if key_lower.startswith("filter.") and key_lower.endswith(".smudge"):
        return True
    if key_lower.startswith("filter.") and key_lower.endswith(".process"):
        return True
    if key_lower == "core.sshcommand":
        return True
    if key_lower == "credential.helper" or (key_lower.startswith("credential.") and key_lower.endswith(".helper")):
        return True
    if key_lower == "gpg.program" or (key_lower.startswith("gpg.") and key_lower.endswith(".program")):
        return True
    return False


def scan_git_config_output(
    output: bytes,
    truncated: bool,
    max_bytes: int,
    max_entries: int,
) -> tuple[bool, str | None]:
    if truncated or len(output) > max_bytes:
        return False, "unsafe_repository_configuration"

    records = output.split(b"\x00")
    if records and records[-1] == b"":
        records.pop()

    if len(records) > max_entries:
        return False, "unsafe_repository_configuration"

    for rec in records:
        if not rec:
            continue
        if b"\n" in rec:
            key_b, val_b = rec.split(b"\n", 1)
        else:
            key_b = rec
            val_b = b""
        try:
            key_str = key_b.decode("utf-8")
            val_str = val_b.decode("utf-8")
        except UnicodeDecodeError:
            return False, "unsafe_repository_configuration"

        if is_prohibited_config_key(key_str, val_str):
            return False, "unsafe_repository_configuration"

    return True, None


@dataclass(frozen=True)
class GitExecutableIdentity:
    path: str
    st_dev: int
    st_ino: int
    st_mode: int
    st_uid: int
    st_gid: int
    st_nlink: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int


@dataclass(frozen=True)
class GitDirectoryIdentity:
    path: str
    st_dev: int
    st_ino: int
    st_mode: int
    st_uid: int
    st_gid: int
    st_nlink: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int


@dataclass(frozen=True)
class GitExecutableBinding:
    path: str
    executable: GitExecutableIdentity
    directory_chain: tuple[GitDirectoryIdentity, ...]


def _stat_identity_fields(st: os.stat_result) -> tuple[int, int, int, int, int, int, int, int, int]:
    return (
        st.st_dev,
        st.st_ino,
        st.st_mode,
        st.st_uid,
        st.st_gid,
        st.st_nlink,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def _executable_identity_matches(identity: GitExecutableIdentity, st: os.stat_result) -> bool:
    return (
        _stat_identity_fields(st)
        == (
            identity.st_dev,
            identity.st_ino,
            identity.st_mode,
            identity.st_uid,
            identity.st_gid,
            identity.st_nlink,
            identity.st_size,
            identity.st_mtime_ns,
            identity.st_ctime_ns,
        )
        and stat.S_ISREG(st.st_mode)
    )


def _directory_identity_matches(identity: GitDirectoryIdentity, st: os.stat_result) -> bool:
    return (
        _stat_identity_fields(st)
        == (
            identity.st_dev,
            identity.st_ino,
            identity.st_mode,
            identity.st_uid,
            identity.st_gid,
            identity.st_nlink,
            identity.st_size,
            identity.st_mtime_ns,
            identity.st_ctime_ns,
        )
        and stat.S_ISDIR(st.st_mode)
    )


def _directory_component_allowed(st: os.stat_result) -> bool:
    if not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_mode & 0o022:
        return False
    return st.st_uid == 0 or st.st_uid == os.geteuid()


def _capture_directory_identity(path: str, st: os.stat_result) -> GitDirectoryIdentity:
    return GitDirectoryIdentity(
        path=path,
        st_dev=st.st_dev,
        st_ino=st.st_ino,
        st_mode=st.st_mode,
        st_uid=st.st_uid,
        st_gid=st.st_gid,
        st_nlink=st.st_nlink,
        st_size=st.st_size,
        st_mtime_ns=st.st_mtime_ns,
        st_ctime_ns=st.st_ctime_ns,
    )


def _capture_executable_identity(path: str, st: os.stat_result) -> GitExecutableIdentity:
    return GitExecutableIdentity(
        path=path,
        st_dev=st.st_dev,
        st_ino=st.st_ino,
        st_mode=st.st_mode,
        st_uid=st.st_uid,
        st_gid=st.st_gid,
        st_nlink=st.st_nlink,
        st_size=st.st_size,
        st_mtime_ns=st.st_mtime_ns,
        st_ctime_ns=st.st_ctime_ns,
    )


def _canonical_directory_components(executable_path: str) -> tuple[str, ...] | None:
    if not os.path.isabs(executable_path):
        return None
    components: list[str] = []
    current = os.path.dirname(executable_path)
    while True:
        components.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    components.reverse()
    return tuple(components)


def _capture_directory_chain(executable_path: str) -> tuple[GitDirectoryIdentity, ...] | None:
    components = _canonical_directory_components(executable_path)
    if not components:
        return None
    identities: list[GitDirectoryIdentity] = []
    for component in components:
        try:
            st = os.lstat(component)
        except OSError:
            return None
        if not _directory_component_allowed(st):
            return None
        identities.append(_capture_directory_identity(component, st))
    return tuple(identities)


def _capture_executable_binding(candidate: str | None) -> GitExecutableBinding | None:
    if not candidate or not os.path.isabs(candidate):
        return None
    try:
        canonical = os.path.realpath(candidate, strict=True)
    except (OSError, TypeError):
        return None
    if not os.path.isabs(canonical):
        return None
    try:
        st = os.lstat(canonical)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if st.st_mode & 0o022:
        return None
    if not st.st_mode & 0o111:
        return None
    executable = _capture_executable_identity(canonical, st)
    chain = _capture_directory_chain(canonical)
    if chain is None:
        return None
    return GitExecutableBinding(path=canonical, executable=executable, directory_chain=chain)


def _resolve_git_binding(path_value: str | None = None) -> GitExecutableBinding | None:
    import shutil

    search_path = path_value if path_value is not None else os.environ.get("PATH", "/usr/bin:/bin")
    try:
        candidate = shutil.which("git", path=search_path)
    except Exception:
        candidate = None
    return _capture_executable_binding(candidate)


def _validate_executable_binding(binding: GitExecutableBinding) -> bool:
    try:
        st = os.lstat(binding.path)
    except OSError:
        return False
    if not _executable_identity_matches(binding.executable, st):
        return False
    if st.st_mode & 0o022 or not st.st_mode & 0o111:
        return False
    for identity in binding.directory_chain:
        try:
            component_st = os.lstat(identity.path)
        except OSError:
            return False
        if not _directory_identity_matches(identity, component_st):
            return False
        if not _directory_component_allowed(component_st):
            return False
    return True


def _config_file_signature(st: os.stat_result) -> tuple[int, int, int, int, int, int, int, int, int]:
    return _stat_identity_fields(st)


def _open_flags_no_follow() -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _prctl(option: int, arg: int) -> bool:
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(option, arg, 0, 0, 0) == 0
    except Exception:
        return False


def _set_parent_death_signal(signum: int) -> bool:
    return _prctl(1, int(signum))


_SUPERVISOR_BOOTSTRAP = (
    "import sys;"
    f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r});"
    "from ai_platform.git_service import _git_supervisor_main as _m;"
    "_m()"
)
_SUPERVISOR_POLL_SECONDS = 0.02
_SUPERVISOR_HANDSHAKE_TIMEOUT_SECONDS = 5.0
_SUPERVISOR_CLEANUP_TIMEOUT_SECONDS = 5.0
_SUPERVISOR_CLEANUP_GRACE_SECONDS = 8.0
_SUPERVISOR_STATUS_LIMIT_BYTES = 64 * 1024
_SUPERVISOR_PIPE_MESSAGE_LIMIT_BYTES = 64 * 1024
_SUPERVISOR_CONTROL_FD_LIMIT = 8


class _SupervisionError(Exception):
    pass


@dataclass
class _SupervisionResult:
    stdout: bytes
    stderr: bytes
    returncode: int
    truncated: bool
    timed_out: bool
    cleanup_ok: bool
    reason: str | None = None


def _close_fd(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> bool:
    try:
        while data:
            written = os.write(fd, data)
            data = data[written:]
        return True
    except OSError:
        return False


def _write_json_fd(fd: int, payload: dict[str, Any]) -> bool:
    try:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        return False
    if len(data) > _SUPERVISOR_PIPE_MESSAGE_LIMIT_BYTES:
        return False
    return _write_all(fd, data)


def _read_json_fd(fd: int, timeout: float) -> dict[str, Any] | None:
    chunks: list[bytes] = []
    size = 0
    deadline = time.monotonic() + timeout
    try:
        os.set_blocking(fd, False)
    except OSError:
        return None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            readable, _, _ = select.select([fd], [], [], min(0.05, remaining))
        except OSError:
            return None
        if not readable:
            continue
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        except OSError:
            return None
        if not chunk:
            break
        size += len(chunk)
        if size > _SUPERVISOR_PIPE_MESSAGE_LIMIT_BYTES:
            return None
        chunks.append(chunk)
    if not chunks:
        return None
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _signal_pidfd_kill(fd: int) -> bool:
    try:
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except (OSError, AttributeError, ValueError):
        return False
    return True


def _pidfd_exited(fd: int | None) -> bool:
    if fd is None:
        return False
    try:
        readable, _, _ = select.select([fd], [], [], 0)
    except (OSError, ValueError):
        return False
    return bool(readable)


def _wait_pidfd(fd: int, deadline: float) -> bool:
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _pidfd_exited(fd)
        try:
            readable, _, _ = select.select([fd], [], [], min(0.05, remaining))
        except (OSError, ValueError):
            return False
        if readable:
            return True


def _reap_specific(pid: int, deadline: float) -> int | None:
    while True:
        try:
            reaped, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return None
        except OSError:
            return None
        if reaped == pid:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(_SUPERVISOR_POLL_SECONDS)


def _cleanup_inner(inner_pid: int | None, inner_pidfd: int | None) -> tuple[bool, int | None]:
    if inner_pid is None:
        return True, None
    signaled = False
    if inner_pidfd is not None:
        signaled = _signal_pidfd_kill(inner_pidfd)
    if not signaled:
        try:
            os.kill(inner_pid, signal.SIGKILL)
        except ProcessLookupError:
            signaled = True
        except OSError:
            pass
    deadline = time.monotonic() + _SUPERVISOR_CLEANUP_TIMEOUT_SECONDS
    if inner_pidfd is not None:
        _wait_pidfd(inner_pidfd, deadline)
    status = _reap_specific(inner_pid, deadline)
    if status is None:
        return False, None
    if inner_pidfd is not None and not _pidfd_exited(inner_pidfd):
        return False, status
    return True, status


def _write_identity_map(path: str, inner_id: int, outer_id: int) -> bool:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return _write_all(fd, f"{inner_id} {outer_id} 1\n".encode("ascii"))
    finally:
        _close_fd(fd)


def _deny_setgroups() -> bool:
    try:
        fd = os.open("/proc/self/setgroups", os.O_WRONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return _write_all(fd, b"deny")
    finally:
        _close_fd(fd)


def _map_has_single_mapping(path: str, inner_id: int, outer_id: int) -> bool:
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) != 3:
            continue
        try:
            if (
                int(fields[0]) == inner_id
                and int(fields[1]) == outer_id
                and int(fields[2]) == 1
            ):
                return True
        except ValueError:
            continue
    return False


def _identity_matches(expected_uid: int, expected_gid: int) -> bool:
    if (
        os.getuid() != expected_uid
        or os.geteuid() != expected_uid
        or os.getresuid() != (expected_uid, expected_uid, expected_uid)
        or os.getgid() != expected_gid
        or os.getegid() != expected_gid
        or os.getresgid() != (expected_gid, expected_gid, expected_gid)
    ):
        return False
    return _map_has_single_mapping(
        "/proc/self/uid_map", expected_uid, expected_uid
    ) and _map_has_single_mapping("/proc/self/gid_map", expected_gid, expected_gid)


def _control_send_with_fd(sock: socket.socket, payload: bytes, fd: int) -> bool:
    try:
        fds = array.array("i", [fd])
        sent = sock.sendmsg([payload], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])
        return sent == len(payload)
    except OSError:
        return False


def _control_recv_with_fd(sock: socket.socket, timeout: float) -> tuple[bytes | None, list[int]]:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, []
        try:
            readable, _, _ = select.select([sock], [], [], min(0.05, remaining))
        except OSError:
            return None, []
        if not readable:
            continue
        try:
            data, ancdata, flags, _ = sock.recvmsg(
                4096,
                socket.CMSG_SPACE(
                    array.array("i").itemsize * _SUPERVISOR_CONTROL_FD_LIMIT
                ),
            )
        except BlockingIOError:
            continue
        except OSError:
            return None, []
        received: list[int] = []
        for level, kind, payload in ancdata:
            if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
                continue
            values = array.array("i")
            values.frombytes(payload[: len(payload) - (len(payload) % values.itemsize)])
            received.extend(values)
        if flags & socket.MSG_CTRUNC:
            for fd in received:
                _close_fd(fd)
            return None, []
        return data, received


def _accept_supervisor_ready(
    data: bytes | None, received: list[int]
) -> tuple[bool, int | None]:
    if data == b"ready" and len(received) == 1:
        return True, received[0]
    for fd in received:
        _close_fd(fd)
    return False, None


def _control_send(sock: socket.socket, payload: bytes) -> bool:
    try:
        sock.sendall(payload)
        return True
    except OSError:
        return False


def _write_supervisor_status(fd: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    try:
        while data:
            written = os.write(fd, data)
            data = data[written:]
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _git_inner_main(
    cmd: list[str],
    cwd: str,
    expected_uid: int,
    expected_gid: int,
    lifeline_r: int,
    ready_w: int,
    go_r: int,
    result_w: int,
    stdin_fd: int,
) -> None:
    try:
        if not _set_parent_death_signal(signal.SIGKILL):
            return
        try:
            readable, _, _ = select.select([lifeline_r], [], [], 0)
        except OSError:
            return
        if readable:
            return
        if (
            os.getpid() != 1
            or os.getuid() != expected_uid
            or os.getgid() != expected_gid
            or not _identity_matches(expected_uid, expected_gid)
        ):
            return
        if not _write_json_fd(
            ready_w,
            {"pid": os.getpid(), "uid": os.getuid(), "gid": os.getgid()},
        ):
            return
        _close_fd(ready_w)
        ready_w = -1
        try:
            readable, _, _ = select.select(
                [go_r], [], [], _SUPERVISOR_HANDSHAKE_TIMEOUT_SECONDS
            )
        except OSError:
            return
        if not readable:
            return
        try:
            start = os.read(go_r, 1)
        except OSError:
            return
        if start != b"1":
            return
        _close_fd(go_r)
        go_r = -1
        try:
            spawned = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=stdin_fd if stdin_fd >= 0 else subprocess.DEVNULL,
                stdout=None,
                stderr=None,
                close_fds=True,
            )
        except Exception:
            _write_json_fd(result_w, {"reason": "invocation_failed"})
            return
        try:
            returncode = spawned.wait()
        except Exception:
            _write_json_fd(result_w, {"reason": "invocation_failed"})
            return
        _write_json_fd(result_w, {"returncode": returncode})
    finally:
        for fd in (lifeline_r, ready_w, go_r, result_w, stdin_fd):
            if fd >= 0:
                _close_fd(fd)


def _git_supervisor_main() -> None:
    status_fd = -1
    control: socket.socket | None = None
    inner_pid: int | None = None
    inner_pidfd: int | None = None
    inner_reaped = False
    lifeline_w = -1
    ready_r = -1
    go_w = -1
    result_r = -1
    stdin_fd = -1
    outcome = "supervisor_failed"
    returncode: int | None = None
    reason: str | None = None
    cleanup_ok = False

    try:
        payload = json.loads(sys.argv[1])
        status_fd = int(payload["status_fd"])
        control_fd = int(payload["control_fd"])
        app_pid = int(payload["app_pid"])
        stdin_fd = int(payload.get("stdin_fd", -1))
        if stdin_fd < -1:
            raise _SupervisionError("invalid_stdin_descriptor")
        cmd = [str(arg) for arg in payload["cmd"]]
        cwd = str(payload["cwd"])
        timeout = float(payload["timeout"])
        control = socket.socket(fileno=control_fd)

        if not _set_parent_death_signal(signal.SIGKILL):
            reason = "parent_death_signal_unavailable"
            raise _SupervisionError(reason)
        if os.getppid() != app_pid:
            reason = "parent_changed"
            raise _SupervisionError(reason)

        uid = os.geteuid()
        gid = os.getegid()
        if not (
            hasattr(os, "unshare")
            and hasattr(os, "CLONE_NEWUSER")
            and hasattr(os, "CLONE_NEWPID")
            and hasattr(os, "pidfd_open")
            and hasattr(signal, "pidfd_send_signal")
        ):
            reason = "namespace_primitives_unavailable"
            raise _SupervisionError(reason)
        if (
            os.getuid() != uid
            or os.getresuid() != (uid, uid, uid)
            or os.getgid() != gid
            or os.getresgid() != (gid, gid, gid)
        ):
            reason = "identity_not_uniform"
            raise _SupervisionError(reason)

        try:
            os.unshare(os.CLONE_NEWUSER)
        except OSError:
            reason = "user_namespace_unavailable"
            raise _SupervisionError(reason)
        if not _deny_setgroups():
            reason = "userns_setgroups_failed"
            raise _SupervisionError(reason)
        if not _write_identity_map("/proc/self/uid_map", uid, uid):
            reason = "userns_uid_map_failed"
            raise _SupervisionError(reason)
        if not _write_identity_map("/proc/self/gid_map", gid, gid):
            reason = "userns_gid_map_failed"
            raise _SupervisionError(reason)
        if not _identity_matches(uid, gid):
            reason = "identity_mapping_unverified"
            raise _SupervisionError(reason)
        try:
            if not os.access(cwd, os.R_OK | os.X_OK):
                reason = "workspace_inaccessible"
                raise _SupervisionError(reason)
        except OSError:
            reason = "workspace_inaccessible"
            raise _SupervisionError(reason)

        try:
            os.unshare(os.CLONE_NEWPID)
        except OSError:
            reason = "pid_namespace_unavailable"
            raise _SupervisionError(reason)

        lifeline_r, lifeline_w = os.pipe()
        ready_r, ready_w = os.pipe()
        go_r, go_w = os.pipe()
        result_r, result_w = os.pipe()
        inner_pid = os.fork()
        if inner_pid == 0:
            for fd in (status_fd, control_fd, lifeline_w, ready_r, go_w, result_r):
                _close_fd(fd)
            _git_inner_main(cmd, cwd, uid, gid, lifeline_r, ready_w, go_r, result_w, stdin_fd)
            os._exit(127)

        _close_fd(stdin_fd)
        stdin_fd = -1
        _close_fd(lifeline_r)
        lifeline_r = -1
        _close_fd(ready_w)
        ready_w = -1
        _close_fd(go_r)
        go_r = -1
        _close_fd(result_w)
        result_w = -1

        try:
            inner_pidfd = os.pidfd_open(inner_pid)
        except OSError:
            reason = "inner_pidfd_unavailable"
            raise _SupervisionError(reason)

        ready = _read_json_fd(ready_r, _SUPERVISOR_HANDSHAKE_TIMEOUT_SECONDS)
        _close_fd(ready_r)
        ready_r = -1
        if (
            not isinstance(ready, dict)
            or ready.get("pid") != 1
            or ready.get("uid") != uid
            or ready.get("gid") != gid
        ):
            reason = "inner_not_ready"
            raise _SupervisionError(reason)

        if not _control_send_with_fd(control, b"ready", inner_pidfd):
            reason = "ready_handshake_failed"
            raise _SupervisionError(reason)
        start, extra_fds = _control_recv_with_fd(
            control, _SUPERVISOR_HANDSHAKE_TIMEOUT_SECONDS
        )
        for fd in extra_fds:
            _close_fd(fd)
        if start != b"start":
            reason = "handshake_failed"
            raise _SupervisionError(reason)
        control.close()
        control = None

        try:
            os.write(go_w, b"1")
        except OSError:
            reason = "start_forward_failed"
            raise _SupervisionError(reason)
        _close_fd(go_w)
        go_w = -1

        deadline = (
            time.monotonic()
            + max(timeout, 0.0)
            + _SUPERVISOR_CLEANUP_GRACE_SECONDS
        )
        if not _wait_pidfd(inner_pidfd, deadline):
            reason = "inner_timeout"
            if not _signal_pidfd_kill(inner_pidfd):
                reason = "inner_kill_failed"
            if not _wait_pidfd(
                inner_pidfd,
                time.monotonic() + _SUPERVISOR_CLEANUP_TIMEOUT_SECONDS,
            ):
                reason = "inner_not_reaped"
                raise _SupervisionError(reason)
            outcome = "timeout"

        reaped_status = _reap_specific(
            inner_pid, time.monotonic() + _SUPERVISOR_CLEANUP_TIMEOUT_SECONDS
        )
        if reaped_status is None:
            reason = "inner_reap_failed"
            raise _SupervisionError(reason)
        inner_reaped = True
        if not _pidfd_exited(inner_pidfd):
            reason = "inner_exit_unverified"
            raise _SupervisionError(reason)

        result = _read_json_fd(result_r, 0.5)
        _close_fd(result_r)
        result_r = -1
        cleanup_ok = True
        if outcome == "timeout":
            pass
        elif isinstance(result, dict) and result.get("reason") == "invocation_failed":
            outcome = "invocation_failed"
            reason = "spawn_failed"
        elif isinstance(result, dict) and isinstance(result.get("returncode"), int):
            outcome = "exited"
            returncode = result["returncode"]
        else:
            outcome = "inner_killed"
            reason = "missing_inner_result"
    except _SupervisionError as exc:
        if reason is None:
            reason = str(exc)
        if inner_pid is not None and not inner_reaped:
            cleaned, _ = _cleanup_inner(inner_pid, inner_pidfd)
            inner_reaped = cleaned
            cleanup_ok = cleaned
            if not cleaned:
                outcome = "cleanup_failed"
            elif outcome == "supervisor_failed":
                outcome = "handshake_failed"
        else:
            cleanup_ok = False
            if outcome == "supervisor_failed":
                outcome = (
                    "cleanup_failed"
                    if inner_pid is not None and inner_reaped
                    else "setup_failed"
                )
    except Exception:
        reason = "supervisor_exception"
        if inner_pid is not None and not inner_reaped:
            cleaned, _ = _cleanup_inner(inner_pid, inner_pidfd)
            inner_reaped = cleaned
            cleanup_ok = cleaned
            if not cleaned:
                outcome = "cleanup_failed"
            else:
                outcome = "supervisor_failed"
        else:
            cleanup_ok = False
            outcome = (
                "cleanup_failed"
                if inner_pid is not None and inner_reaped
                else "supervisor_failed"
            )
    finally:
        if inner_pid is not None and not inner_reaped:
            cleaned, _ = _cleanup_inner(inner_pid, inner_pidfd)
            inner_reaped = cleaned
            if not cleaned:
                outcome = "cleanup_failed"
                cleanup_ok = False
        for fd in (lifeline_w, ready_r, go_w, result_r, inner_pidfd, stdin_fd):
            if fd >= 0:
                _close_fd(fd)
        if control is not None:
            try:
                control.close()
            except OSError:
                pass
        if status_fd >= 0:
            _write_supervisor_status(
                status_fd,
                {
                    "outcome": outcome,
                    "returncode": returncode,
                    "reason": reason,
                    "cleanup_ok": cleanup_ok,
                },
            )


def _read_supervisor_status(fd: int) -> dict[str, Any] | None:
    chunks: list[bytes] = []
    size = 0
    while True:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            break
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > _SUPERVISOR_STATUS_LIMIT_BYTES:
            return None
    if not chunks:
        return None
    try:
        payload = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _run_supervised_command(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    max_bytes: int,
    stdin_fd: int | None = None,
) -> _SupervisionResult:
    status_r = -1
    status_w = -1
    control_parent: socket.socket | None = None
    control_child: socket.socket | None = None
    proc: subprocess.Popen | None = None
    inner_fd: int | None = None
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    total = 0
    truncated = False
    aborted_output = False
    timed_out = False
    cleanup_ok = False
    reason: str | None = None
    returncode = -1
    started = False
    fds: list[Any] = []

    try:
        status_r, status_w = os.pipe()
        os.set_blocking(status_r, False)
        control_parent, control_child = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_SEQPACKET
        )
        payload = json.dumps(
            {
                "cmd": cmd,
                "cwd": str(cwd),
                "timeout": timeout,
                "status_fd": status_w,
                "control_fd": control_child.fileno(),
                "app_pid": os.getpid(),
                "stdin_fd": stdin_fd if stdin_fd is not None else -1,
            }
        )
        supervisor_cmd = [sys.executable, "-c", _SUPERVISOR_BOOTSTRAP, payload]
        try:
            proc = subprocess.Popen(
                supervisor_cmd,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(
                    (status_w, control_child.fileno(), stdin_fd)
                    if stdin_fd is not None
                    else (status_w, control_child.fileno())
                ),
                start_new_session=True,
            )
        except Exception as exc:
            raise _SupervisionError("supervisor_spawn_failed") from exc
        _close_fd(status_w)
        status_w = -1
        control_child.close()
        control_child = None

        if proc.stdout:
            os.set_blocking(proc.stdout.fileno(), False)
            fds.append(proc.stdout)
        if proc.stderr:
            os.set_blocking(proc.stderr.fileno(), False)
            fds.append(proc.stderr)

        handshake_deadline = time.monotonic() + _SUPERVISOR_HANDSHAKE_TIMEOUT_SECONDS
        ready_data: bytes | None = None
        while time.monotonic() < handshake_deadline:
            if proc.poll() is not None:
                break
            wait_time = max(
                0.001,
                min(0.1, handshake_deadline - time.monotonic()),
            )
            data, received = _control_recv_with_fd(control_parent, wait_time)
            if data is not None or received:
                accepted, accepted_fd = _accept_supervisor_ready(data, received)
                if accepted:
                    ready_data = data
                    inner_fd = accepted_fd
                break
        if ready_data is None and proc.poll() is not None:
            data, received = _control_recv_with_fd(control_parent, 0.05)
            if data is not None or received:
                accepted, accepted_fd = _accept_supervisor_ready(data, received)
                if accepted:
                    ready_data = data
                    inner_fd = accepted_fd

        if ready_data == b"ready" and inner_fd is not None:
            started = _control_send(control_parent, b"start")
            if not started:
                reason = "handshake_failed"
        else:
            reason = "handshake_failed"
        try:
            control_parent.close()
        except OSError:
            pass
        control_parent = None

        if started:
            start_time = time.monotonic()
            deadline = start_time + timeout
            outer_deadline = start_time + timeout + _SUPERVISOR_CLEANUP_GRACE_SECONDS
            while fds:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    reason = "timeout"
                    break
                if now >= outer_deadline:
                    reason = "supervisor_hung"
                    break
                wait_time = min(
                    0.05,
                    max(0.001, min(deadline, outer_deadline) - now),
                )
                readable, _, _ = select.select(fds, [], [], wait_time)

                if proc.stdout in readable:
                    try:
                        chunk = proc.stdout.read(4096)
                        if not chunk:
                            fds.remove(proc.stdout)
                        else:
                            remaining = max_bytes - total
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                            total += len(chunk)
                            stdout_chunks.append(chunk)
                            if total >= max_bytes:
                                truncated = True
                                aborted_output = True
                                break
                    except BlockingIOError:
                        pass
                    except OSError:
                        if proc.stdout in fds:
                            fds.remove(proc.stdout)

                if proc.stderr in readable:
                    try:
                        chunk = proc.stderr.read(4096)
                        if not chunk:
                            fds.remove(proc.stderr)
                        else:
                            remaining = max_bytes - total
                            if len(chunk) > remaining:
                                chunk = chunk[:remaining]
                            total += len(chunk)
                            stderr_chunks.append(chunk)
                            if total >= max_bytes:
                                truncated = True
                                aborted_output = True
                                break
                    except BlockingIOError:
                        pass
                    except OSError:
                        if proc.stderr in fds:
                            fds.remove(proc.stderr)

                if proc.poll() is not None and not readable:
                    break

            if timed_out or aborted_output:
                if inner_fd is None or not _signal_pidfd_kill(inner_fd):
                    try:
                        proc.kill()
                    except OSError:
                        pass

        try:
            proc.wait(timeout=_SUPERVISOR_CLEANUP_GRACE_SECONDS)
        except (subprocess.TimeoutExpired, OSError):
            if reason is None:
                reason = "supervisor_hung"
            if inner_fd is not None:
                _signal_pidfd_kill(inner_fd)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass

        status = _read_supervisor_status(status_r)
        inner_exited = _pidfd_exited(inner_fd)
        outer_reaped = proc.returncode is not None
        outcome = status.get("outcome") if isinstance(status, dict) else None
        if status is None:
            cleanup_ok = False
            if reason is None:
                reason = "missing_supervisor_status"
        else:
            cleanup_ok = (
                bool(status.get("cleanup_ok"))
                and inner_exited
                and outer_reaped
            )
            if not cleanup_ok and reason is None:
                reason = status.get("reason") or "cleanup_failed"
            if outcome == "exited":
                if not started:
                    cleanup_ok = False
                    reason = "handshake_failed"
                elif timed_out or aborted_output:
                    pass
                else:
                    value = status.get("returncode")
                    if isinstance(value, int):
                        returncode = value
                    else:
                        cleanup_ok = False
                        reason = "invalid_supervisor_status"
            elif outcome == "timeout":
                if started:
                    timed_out = True
                else:
                    cleanup_ok = False
                    reason = "handshake_failed"
            elif outcome == "invocation_failed":
                reason = "invocation_failed"
            elif outcome in (
                "handshake_failed",
                "setup_failed",
                "cleanup_failed",
                "supervisor_failed",
            ):
                cleanup_ok = False
                reason = status.get("reason") or outcome
            elif outcome == "inner_killed":
                if not (timed_out or aborted_output):
                    reason = "invocation_failed"
            else:
                cleanup_ok = False
                reason = status.get("reason") or "supervisor_failed"

        if aborted_output or timed_out:
            returncode = -1
    except _SupervisionError:
        raise
    except Exception:
        cleanup_ok = False
        if reason is None:
            reason = "supervisor_io_failed"
        if inner_fd is not None:
            _signal_pidfd_kill(inner_fd)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
    finally:
        if control_child is not None:
            try:
                control_child.close()
            except OSError:
                pass
        if control_parent is not None:
            try:
                control_parent.close()
            except OSError:
                pass
        for stream in (
            proc.stdout if proc is not None else None,
            proc.stderr if proc is not None else None,
        ):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        _close_fd(status_w)
        _close_fd(status_r)
        if not cleanup_ok and inner_fd is not None:
            _signal_pidfd_kill(inner_fd)
            _wait_pidfd(
                inner_fd,
                time.monotonic() + _SUPERVISOR_CLEANUP_TIMEOUT_SECONDS,
            )
        if proc is not None and proc.returncode is None:
            if inner_fd is not None:
                _signal_pidfd_kill(inner_fd)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        if inner_fd is not None:
            _close_fd(inner_fd)
            inner_fd = None

    return _SupervisionResult(
        stdout=b"".join(stdout_chunks),
        stderr=b"".join(stderr_chunks),
        returncode=returncode,
        truncated=truncated,
        timed_out=timed_out,
        cleanup_ok=cleanup_ok,
        reason=reason,
    )


import threading


class GitSafetyGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._verified = False
        self._failed = False
        self._reason: str | None = "not_verified"
        self._executable_binding: GitExecutableBinding | None = None

    def is_verified(self) -> bool:
        with self._lock:
            return self._verified and not self._failed

    def is_failed(self) -> bool:
        with self._lock:
            return self._failed or not self._verified

    def reason(self) -> str | None:
        with self._lock:
            return self._reason

    def fail(self, reason: str = "failed") -> None:
        with self._lock:
            self._failed = True
            self._verified = False
            self._reason = reason

    def _reset_for_testing(
        self,
        verified: bool = False,
        failed: bool = False,
        reason: str | None = "not_verified",
        executable_binding: GitExecutableBinding | None = None,
    ) -> None:
        with self._lock:
            self._verified = verified
            self._failed = failed
            self._reason = reason
            self._executable_binding = executable_binding

    def _set_verified_for_testing(self, runner: "GitRunner") -> None:
        binding = GitExecutableBinding(
            path=runner.git,
            executable=runner.executable_identity,
            directory_chain=runner.directory_chain_identity,
        )
        with self._lock:
            self._executable_binding = binding
            self._verified = True
            self._failed = False
            self._reason = None

    def _verified_binding(self) -> GitExecutableBinding | None:
        with self._lock:
            return self._executable_binding

    def _binding_for_runner(self, runner: "GitRunner | None") -> GitExecutableBinding | None:
        if runner is not None:
            if (
                runner.git
                and runner.executable_identity is not None
                and runner.directory_chain_identity is not None
                and runner.executable_identity.path == runner.git
            ):
                return GitExecutableBinding(
                    path=runner.git,
                    executable=runner.executable_identity,
                    directory_chain=runner.directory_chain_identity,
                )
            return None
        return _resolve_git_binding(None)

    @staticmethod
    def _probe_succeeded(result: _SupervisionResult, expected_returncode: int = 0) -> bool:
        return (
            bool(result.cleanup_ok)
            and not result.timed_out
            and result.reason != "invocation_failed"
            and result.returncode == expected_returncode
        )

    def _revalidate(self, binding: GitExecutableBinding) -> bool:
        return _validate_executable_binding(binding)

    def _run_verification(
        self, config: Config, runner: "GitRunner | None" = None
    ) -> tuple[bool, str, GitExecutableBinding | None]:
        binding = self._binding_for_runner(runner)
        if binding is None:
            return False, "git_not_installed", None
        path_env = runner.path_env if runner is not None else os.environ.get("PATH", "/usr/bin:/bin")

        try:
            home_dir, xdg_dir, tmp_dir = _ensure_git_env_dirs(config)
        except Exception:
            return False, "environment_initialization_failed", binding

        probe_dir = None
        try:
            import tempfile

            env = _build_env(config, path=path_env)
            if not self._revalidate(binding):
                return False, "git_executable_changed", binding

            version_cmd = [binding.path] + GIT_GLOBAL_FLAGS + ["--version"]
            res = _run_supervised_command(
                version_cmd,
                tmp_dir,
                env,
                timeout=5.0,
                max_bytes=min(config.max_git_output_bytes, 65536),
            )
            if not self._probe_succeeded(res) or b"git version" not in res.stdout.lower():
                return False, "git_probe_failed", binding

            if not self._revalidate(binding):
                return False, "git_executable_changed", binding

            probe_dir = Path(tempfile.mkdtemp(prefix="git_probe_", dir=str(tmp_dir)))
            repo_dir = probe_dir / "repo"
            repo_dir.mkdir(mode=0o700, exist_ok=True)

            init_cmd = [binding.path] + GIT_GLOBAL_FLAGS + ["init", str(repo_dir)]
            res = _run_supervised_command(
                init_cmd,
                probe_dir,
                env,
                timeout=5.0,
                max_bytes=min(config.max_git_output_bytes, 65536),
            )
            if not self._probe_succeeded(res):
                return False, "probe_init_failed", binding

            marker_file = probe_dir / "marker_hook.txt"
            hook_file = repo_dir / ".git" / "hooks" / "pre-commit"
            hook_file.parent.mkdir(mode=0o700, exist_ok=True)
            hook_file.write_text(f"#!/bin/sh\ntouch {marker_file}\nexit 0\n")
            hook_file.chmod(0o755)

            if not self._revalidate(binding):
                return False, "git_executable_changed", binding

            commit_cmd = [binding.path] + GIT_GLOBAL_FLAGS + GIT_SAFETY_C + [
                "-c",
                "user.name=Git-Safety-Probe",
                "-c",
                "user.email=safety@invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-m",
                "safety-probe",
            ]
            res = _run_supervised_command(
                commit_cmd,
                repo_dir,
                env,
                timeout=5.0,
                max_bytes=min(config.max_git_output_bytes, 65536),
            )
            if not self._probe_succeeded(res):
                return False, "probe_commit_failed", binding
            if marker_file.exists():
                return False, "hook_neutralization_failed", binding

            script = probe_dir / "spawn_child.sh"
            script.write_text("#!/bin/sh\nsleep 10 &\nexit 0\n")
            script.chmod(0o755)
            probe_result = _run_supervised_command(
                [str(script)],
                probe_dir,
                env,
                timeout=2.0,
                max_bytes=min(config.max_git_output_bytes, 65536),
            )
            if (
                not probe_result.cleanup_ok
                or probe_result.timed_out
                or probe_result.returncode != 0
                or probe_result.reason == "invocation_failed"
            ):
                return False, "process_cleanup_probe_failed", binding

            if not self._revalidate(binding):
                return False, "git_executable_changed", binding
        except Exception:
            return False, "probe_execution_failed", binding
        finally:
            if probe_dir is not None:
                try:
                    shutil.rmtree(probe_dir, ignore_errors=True)
                except Exception:
                    pass

        return True, "", binding

    def verify(self, config: Config, runner: "GitRunner | None" = None) -> bool:
        with self._lock:
            if self._failed:
                return False
            if self._verified:
                return True

            success, reason, binding = self._run_verification(config, runner)
            if success and binding is not None:
                self._executable_binding = binding
                self._verified = True
                self._failed = False
                self._reason = None
                return True
            self._failed = True
            self._verified = False
            self._reason = reason
            return False


GATE = GitSafetyGate()


def _git_input_signature(fd: int, max_bytes: int) -> tuple[int, ...]:
    # Standard streams are replaced by the supervisor's own control streams.
    if isinstance(fd, bool) or not isinstance(fd, int) or fd < 3:
        raise AppError(400, "invalid_git_input", "The Git input descriptor is invalid.")
    try:
        info = os.fstat(fd)
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        os.pread(fd, 0, 0)
    except OSError as exc:
        raise AppError(400, "invalid_git_input", "The Git input descriptor is not readable.") from exc
    access_mode = flags & os.O_ACCMODE
    if (
        not stat.S_ISREG(info.st_mode)
        or (hasattr(os, "O_PATH") and flags & os.O_PATH)
        or access_mode not in (os.O_RDONLY, os.O_RDWR)
        or info.st_uid != os.geteuid()
        or info.st_nlink > 1
        or info.st_mode & 0o077
        or offset != 0
    ):
        raise AppError(400, "invalid_git_input", "Git input must be an owned, private regular file positioned at the beginning.")
    if info.st_size > max_bytes:
        raise AppError(413, "git_input_too_large", "Git input exceeds the configured size limit.")
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


@dataclass
class GitResult:
    stdout: bytes
    stderr: bytes
    returncode: int
    truncated: bool = False


class GitRunner:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.path_env = os.environ.get("PATH", "/usr/bin:/bin")
        binding = _resolve_git_binding(self.path_env)
        if binding is None:
            self.git = None
            self.executable_identity: GitExecutableIdentity | None = None
            self.directory_chain_identity: tuple[GitDirectoryIdentity, ...] | None = None
        else:
            self.git = binding.path
            self.executable_identity = binding.executable
            self.directory_chain_identity = binding.directory_chain

    def available(self) -> bool:
        return bool(self.git)

    def _set_executable_for_testing(self, path: str | None) -> bool:
        self.git = path
        binding = _capture_executable_binding(path)
        if binding is None:
            self.executable_identity = None
            self.directory_chain_identity = None
            return False
        self.git = binding.path
        self.executable_identity = binding.executable
        self.directory_chain_identity = binding.directory_chain
        return True

    def _runner_binding(self) -> GitExecutableBinding | None:
        if (
            not self.git
            or self.executable_identity is None
            or self.directory_chain_identity is None
            or self.executable_identity.path != self.git
        ):
            return None
        return GitExecutableBinding(
            path=self.git,
            executable=self.executable_identity,
            directory_chain=self.directory_chain_identity,
        )

    def run(
        self,
        cwd: Path,
        args: list[str],
        timeout: float | None = None,
        max_bytes: int | None = None,
        *,
        stdin_fd: int | None = None,
        commit_timestamp: int | None = None,
    ) -> GitResult:
        input_signature = (
            _git_input_signature(stdin_fd, self.config.max_git_input_bytes)
            if stdin_fd is not None
            else None
        )
        if not GATE.is_verified():
            if not GATE.verify(self.config, runner=self):
                raise AppError(503, "git_unavailable", "Git is unavailable.")
        if not self.git:
            raise AppError(200, "git_not_installed", "Git is not installed.")  # handled by caller
        verified = GATE._verified_binding()
        runner_binding = self._runner_binding()
        if verified is None or runner_binding is None or runner_binding != verified:
            GATE.fail("git_executable_changed")
            raise AppError(503, "git_unavailable", "Git is unavailable.")
        if not _validate_executable_binding(verified):
            GATE.fail("git_executable_changed")
            raise AppError(503, "git_unavailable", "Git is unavailable.")
        timeout = timeout if timeout is not None else self.config.git_timeout_seconds
        max_bytes = max_bytes if max_bytes is not None else self.config.max_git_output_bytes
        cmd = [self.git] + GIT_GLOBAL_FLAGS + GIT_SAFETY_C + args
        env = _build_env(self.config, path=self.path_env)
        if commit_timestamp is not None:
            if (
                isinstance(commit_timestamp, bool)
                or not isinstance(commit_timestamp, int)
                or not 0 <= commit_timestamp <= 253402300799
            ):
                raise AppError(400, "invalid_git_timestamp", "The synthetic Git commit timestamp is invalid.")
            env.update({
                "GIT_AUTHOR_NAME": "AI Coding Platform",
                "GIT_AUTHOR_EMAIL": "noreply@localhost",
                "GIT_AUTHOR_DATE": f"@{commit_timestamp} +0000",
                "GIT_COMMITTER_NAME": "AI Coding Platform",
                "GIT_COMMITTER_EMAIL": "noreply@localhost",
                "GIT_COMMITTER_DATE": f"@{commit_timestamp} +0000",
            })
        try:
            try:
                result = _run_supervised_command(cmd, cwd, env, timeout, max_bytes, stdin_fd=stdin_fd)
            except _SupervisionError as exc:
                raise AppError(503, "git_unavailable", "Git invocation failed.") from exc
            except Exception as exc:
                raise AppError(503, "git_unavailable", "Git invocation failed.") from exc
        finally:
            if stdin_fd is not None and input_signature is not None:
                try:
                    os.lseek(stdin_fd, 0, os.SEEK_SET)
                    after_signature = _git_input_signature(stdin_fd, self.config.max_git_input_bytes)
                except (OSError, AppError) as exc:
                    raise AppError(409, "git_input_changed", "Git input changed while the command was running.") from exc
                if after_signature != input_signature:
                    raise AppError(409, "git_input_changed", "Git input changed while the command was running.")
        if not result.cleanup_ok:
            GATE.fail("process_reaping_failed")
            raise AppError(503, "git_unavailable", "Git process cleanup failed.")
        if result.timed_out:
            raise AppError(504, "git_timeout", "Git command timed out.")
        if result.reason == "invocation_failed":
            raise AppError(503, "git_unavailable", "Git invocation failed.")

        return GitResult(
            stdout=result.stdout[:max_bytes],
            stderr=result.stderr[:max_bytes],
            returncode=result.returncode,
            truncated=result.truncated,
        )



def _find_nearest_git_marker(project_root: Path) -> tuple[Path | None, Path | None, bool]:
    current = project_root
    while True:
        marker = current / ".git"
        try:
            os.lstat(marker)
        except FileNotFoundError:
            pass
        except OSError:
            return None, None, True
        else:
            return current, marker, False
        parent = current.parent
        if parent == current:
            return None, None, False
        current = parent


def _worktree_config_reason(git_dir: Path) -> str | None:
    worktree_config = git_dir / "config.worktree"
    try:
        os.lstat(worktree_config)
    except FileNotFoundError:
        return None
    except OSError:
        return "unsafe_repository_configuration"
    return "unsafe_repository_configuration"


def _validate_config_identity(git_dir: Path, runner: "GitRunner", project_root: Path) -> str | None:
    config_file = git_dir / "config"
    try:
        config_st = os.lstat(config_file)
    except FileNotFoundError:
        return "unsupported_repository_layout"
    except OSError:
        return "unsafe_repository_configuration"
    if stat.S_ISLNK(config_st.st_mode) or not stat.S_ISREG(config_st.st_mode):
        return "unsupported_repository_layout"
    if config_st.st_nlink != 1:
        return "unsupported_repository_layout"
    try:
        git_st = os.lstat(git_dir)
    except OSError:
        return "unsupported_repository_layout"
    if not stat.S_ISDIR(git_st.st_mode):
        return "unsupported_repository_layout"
    if config_st.st_uid != os.geteuid() or git_st.st_uid != os.geteuid():
        return "unsafe_repository_ownership"
    if config_st.st_mode & 0o022 or git_st.st_mode & 0o022:
        return "unsafe_repository_configuration"

    try:
        fd = os.open(str(config_file), _open_flags_no_follow())
    except OSError:
        return "unsafe_repository_configuration"
    try:
        opened_st = os.fstat(fd)
        if _config_file_signature(opened_st) != _config_file_signature(config_st):
            return "unsafe_repository_configuration"
        try:
            cfg = runner.run(
                project_root,
                ["config", "--file", str(config_file), "--no-includes", "--null", "--list"],
                max_bytes=runner.config.max_git_config_bytes,
            )
        except AppError as exc:
            if exc.status == 504:
                raise
            if exc.status == 503 and getattr(exc, "code", None) == "git_unavailable":
                raise
            return "unsafe_repository_configuration"
        except Exception:
            return "unsafe_repository_configuration"

        if cfg.returncode != 0 or cfg.truncated:
            return "unsafe_repository_configuration"
        safe, reason = scan_git_config_output(
            cfg.stdout,
            cfg.truncated,
            runner.config.max_git_config_bytes,
            runner.config.max_git_config_entries,
        )
        if not safe:
            return reason or "unsafe_repository_configuration"

        try:
            post_fd_st = os.fstat(fd)
            post_path_st = os.lstat(config_file)
        except OSError:
            return "unsafe_repository_configuration"
        if _config_file_signature(post_fd_st) != _config_file_signature(opened_st):
            return "unsafe_repository_configuration"
        if _config_file_signature(post_path_st) != _config_file_signature(config_st):
            return "unsafe_repository_configuration"
        if _config_file_signature(post_path_st) != _config_file_signature(post_fd_st):
            return "unsafe_repository_configuration"
        return None
    finally:
        os.close(fd)


def _marker_layout_reason(marker: Path, *, root_marker: bool) -> str | None:
    try:
        marker_st = os.lstat(marker)
    except OSError:
        return "unsupported_repository_layout" if root_marker else "not_repository_root"
    if stat.S_ISLNK(marker_st.st_mode) or not stat.S_ISDIR(marker_st.st_mode):
        return "unsupported_repository_layout" if root_marker else "not_repository_root"
    if marker_st.st_uid != os.geteuid():
        return "unsafe_repository_ownership"
    if marker_st.st_mode & 0o022:
        return "unsafe_repository_configuration"
    return None


def _bare_probe(runner: "GitRunner", project_root: Path) -> bool:
    try:
        rb = runner.run(project_root, ["rev-parse", "--is-bare-repository"])
    except AppError as exc:
        if exc.status in (503, 504):
            raise
        return False
    except Exception:
        return False
    return rb.stdout.strip() == b"true"


def classify_repo(runner: GitRunner, project_root: Path):
    if not runner.available():
        return {"available": False, "reason": "git_not_installed"}
    if not GATE.is_verified():
        if not GATE.verify(runner.config, runner=runner):
            raise AppError(503, "git_unavailable", "Git is unavailable.")

    try:
        canonical_root = Path(os.path.realpath(project_root, strict=True))
    except OSError:
        return {"available": False, "reason": "not_repository"}
    repository_root, marker, discovery_failed = _find_nearest_git_marker(canonical_root)
    if discovery_failed:
        return {"available": False, "reason": "not_repository"}
    if marker is None:
        if _bare_probe(runner, canonical_root):
            return {"available": False, "reason": "bare_repository"}
        return {"available": False, "reason": "not_repository"}

    root_marker = repository_root == canonical_root
    layout_reason = _marker_layout_reason(marker, root_marker=root_marker)
    if layout_reason is not None:
        return {"available": False, "reason": layout_reason}

    git_dir = marker
    worktree_reason = _worktree_config_reason(git_dir)
    if worktree_reason is not None:
        return {"available": False, "reason": worktree_reason}
    config_reason = _validate_config_identity(git_dir, runner, canonical_root)
    if config_reason is not None:
        return {"available": False, "reason": config_reason}

    if _bare_probe(runner, canonical_root):
        return {"available": False, "reason": "bare_repository"}

    try:
        r = runner.run(canonical_root, ["rev-parse", "--is-inside-work-tree"])
        inside = r.stdout.strip()
    except AppError as exc:
        if exc.status in (503, 504):
            raise
        msg = str(getattr(exc, "message", "")).lower()
        if "dubious" in msg or "safe.directory" in msg or "ownership" in msg:
            return {"available": False, "reason": "unsafe_repository_ownership"}
        inside = b"false"
    if inside != b"true":
        return {"available": False, "reason": "not_repository"}

    try:
        r2 = runner.run(canonical_root, ["rev-parse", "--show-toplevel"])
        toplevel = r2.stdout.strip().decode("utf-8", "replace")
    except AppError as exc:
        if exc.status in (503, 504):
            raise
        msg = str(getattr(exc, "message", "")).lower()
        if "dubious" in msg or "ownership" in msg:
            return {"available": False, "reason": "unsafe_repository_ownership"}
        return {"available": False, "reason": "not_repository"}
    except Exception as exc:
        msg = str(exc).lower()
        if "dubious" in msg or "ownership" in msg:
            return {"available": False, "reason": "unsafe_repository_ownership"}
        return {"available": False, "reason": "not_repository"}

    try:
        if Path(os.path.realpath(toplevel, strict=True)) != canonical_root:
            return {"available": False, "reason": "not_repository_root"}
    except Exception:
        return {"available": False, "reason": "not_repository_root"}

    try:
        rv = runner.run(canonical_root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    except AppError as exc:
        if exc.status in (503, 504):
            raise
        msg = str(getattr(exc, "message", "")).lower()
        if "dubious" in msg or "safe.directory" in msg or "ownership" in msg:
            return {"available": False, "reason": "unsafe_repository_ownership"}
        rv = None
    if rv is not None:
        unborn = rv.returncode != 0 or not rv.stdout.strip()
    else:
        unborn = False
    return {"available": True, "unborn": unborn}

def _parse_status_porcelain_v2(output: bytes) -> dict[str, Any]:
    """Parse NUL-delimited porcelain v2 status without losing path boundaries."""
    branch = None
    head = None
    upstream = None
    ahead = 0
    behind = 0
    detached = False
    entries: list[dict[str, object]] = []
    unsupported = 0
    records = output.split(b"\x00")
    index = 0

    def decode_path(raw: bytes) -> str | None:
        if not raw:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    while index < len(records):
        record = records[index]
        if not record:
            index += 1
            continue

        if record.startswith(b"# branch.head "):
            value = record[len(b"# branch.head "):]
            try:
                branch = value.decode("utf-8")
                detached = branch == "(detached)"
            except UnicodeDecodeError:
                branch = None
                detached = False
            index += 1
            continue

        if record.startswith(b"# branch.oid "):
            try:
                head = record[len(b"# branch.oid "):].decode("ascii")
            except UnicodeDecodeError:
                head = None
            index += 1
            continue

        if record.startswith(b"# branch.upstream "):
            try:
                upstream = record[len(b"# branch.upstream "):].decode("utf-8")
            except UnicodeDecodeError:
                upstream = None
            index += 1
            continue

        if record.startswith(b"# branch.ab "):
            fields = record.split(b" ")
            if len(fields) == 4 and fields[2].startswith(b"+") and fields[3].startswith(b"-"):
                ahead_raw = fields[2][1:]
                behind_raw = fields[3][1:]
                if ahead_raw.isdigit() and behind_raw.isdigit():
                    ahead = int(ahead_raw)
                    behind = int(behind_raw)
                else:
                    ahead = 0
                    behind = 0
            else:
                ahead = 0
                behind = 0
            index += 1
            continue

        # Porcelain v2 allows new optional headers; unknown headers are ignored.
        if record.startswith(b"# "):
            index += 1
            continue

        kind = record[:1]
        orig_path: str | None = None
        if kind == b"?":
            if not record.startswith(b"? "):
                unsupported += 1
                index += 1
                continue
            path_raw = record[2:]
            entry_kind = "untracked"
            xy = b"??"
            submodule = False
            unmerged = False
        elif kind in (b"1", b"2", b"u"):
            maxsplit = 10 if kind == b"u" else 9 if kind == b"2" else 8
            fields = record.split(b" ", maxsplit)
            expected_fields = 11 if kind == b"u" else 10 if kind == b"2" else 9
            if len(fields) != expected_fields or fields[0] != kind:
                unsupported += 1
                index += 1
                continue
            xy = fields[1]
            sub_field = fields[2]
            path_raw = fields[-1]
            entry_kind = "tracked"
            submodule = sub_field.startswith(b"S")
            unmerged = kind == b"u"
            if kind == b"2":
                if index + 1 >= len(records):
                    unsupported += 1
                    index += 1
                    continue
                orig_path = decode_path(records[index + 1])
                if orig_path is None:
                    unsupported += 1
                    index += 2
                    continue
                index += 1
        else:
            unsupported += 1
            index += 1
            continue

        path_value = decode_path(path_raw)
        if path_value is None or len(xy) != 2:
            unsupported += 1
            index += 1
            continue
        try:
            index_status = xy[:1].decode("ascii")
            worktree_status = xy[1:2].decode("ascii")
        except UnicodeDecodeError:
            unsupported += 1
            index += 1
            continue

        entries.append({
            "path": path_value,
            "orig_path": orig_path,
            "index_status": index_status,
            "worktree_status": worktree_status,
            "untracked": entry_kind == "untracked",
            "unmerged": unmerged,
            "submodule": submodule,
        })
        index += 1

    return {
        "branch": branch,
        "head": head,
        "detached": detached,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "unsupported_path_count": unsupported,
        "entries": entries,
    }


def get_status(runner: GitRunner, project_root: Path, config: Config):
    cls = classify_repo(runner, project_root)
    if not cls.get("available"):
        return {"available": False, "reason": cls.get("reason")}
    try:
        res = runner.run(project_root, ["status", "--porcelain=v2", "-z", "--branch", "--untracked-files=all", "--ignore-submodules=all", "--find-renames"])
    except AppError as e:
        if e.status in (504, 503) or e.code == "git_timeout":
            raise e
        return {"available": False, "reason": "git_unavailable"}
    if res.truncated or len(res.stdout) >= config.max_git_output_bytes:
        return {
            "available": True,
            "unborn": cls.get("unborn", False),
            "branch": None,
            "head": None,
            "detached": False,
            "upstream": None,
            "ahead": 0,
            "behind": 0,
            "truncated": True,
            "unsupported_path_count": 0,
            "entries": [],
        }

    parsed = _parse_status_porcelain_v2(res.stdout)
    entries = parsed["entries"]
    if len(entries) > config.max_git_status_entries:
        entries = entries[: config.max_git_status_entries]
        truncated = True
    else:
        truncated = False

    return {
        "available": True,
        "unborn": cls.get("unborn", False),
        "branch": parsed["branch"],
        "head": parsed["head"],
        "detached": parsed["detached"],
        "upstream": parsed["upstream"],
        "ahead": parsed["ahead"],
        "behind": parsed["behind"],
        "truncated": truncated,
        "unsupported_path_count": parsed["unsupported_path_count"],
        "entries": entries,
    }

def get_log(runner: GitRunner, project_root: Path, config: Config, limit: int = 20):
    cls = classify_repo(runner, project_root)
    if not cls.get("available"):
        return {"available": False, "reason": cls.get("reason")}
    if cls.get("unborn"):
        return {"available": True, "unborn": True, "truncated": False, "entries": []}
    if limit < 1 or limit > config.max_git_log_entries:
        raise AppError(400, "invalid_query", "Invalid limit.")
    try:
        res = runner.run(
            project_root,
            [
                "log",
                "-z",
                "--no-show-signature",
                "--no-use-mailmap",
                "--no-color",
                f"--max-count={limit}",
                "--format=%H%x00%h%x00%P%x00%an%x00%ae%x00%aI%x00%s",
            ],
        )
    except AppError as e:
        if e.status == 504:
            raise e
        if e.status == 503:
            raise e
        return {"available": False, "reason": "git_unavailable"}
    if res.truncated or len(res.stdout) >= config.max_git_output_bytes:
        return {"available": True, "unborn": False, "truncated": True, "entries": []}
    entries = []
    for rec in res.stdout.split(b"\x00\x00"):
        if not rec:
            continue
        parts = rec.split(b"\x00")
        if len(parts) < 7:
            continue
        try:
            sha = parts[0].decode("ascii")
            short_sha = parts[1].decode("ascii")
            parents = parts[2].decode("ascii").split() if parts[2] else []
            entries.append({
                "sha": sha,
                "short_sha": short_sha,
                "parents": parents,
                "author_name": parts[3].decode("utf-8", "replace"),
                "author_email": parts[4].decode("utf-8", "replace"),
                "timestamp": parts[5].decode("utf-8", "replace"),
                "subject": parts[6].decode("utf-8", "replace"),
            })
        except Exception:
            continue
    if len(entries) > limit:
        entries = entries[:limit]
    return {"available": True, "unborn": False, "truncated": False, "entries": entries}


def get_diff(runner: GitRunner, project_root: Path, config: Config, mode: str = "worktree", path: str | None = None):
    cls = classify_repo(runner, project_root)
    if not cls.get("available"):
        return {"available": False, "reason": cls.get("reason")}
    if mode not in ("worktree", "staged"):
        raise AppError(400, "invalid_query", "Invalid mode.")
    if path is not None:
        # validate basic
        if path.startswith("/") or ".." in path.split("/"):
            raise AppError(400, "invalid_path", "Invalid path.")
    try:
        numstat_args = ["diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv", "--no-color"]
        if mode == "staged":
            numstat_args.append("--cached")
        if path:
            numstat_args.extend(["--", path])
        ns = runner.run(project_root, numstat_args)
    except AppError as e:
        if e.status == 504:
            raise e
        if e.code == "git_output_too_large":
            raise AppError(413, "git_output_too_large", "Git output too large.")
        if e.status == 503:
            raise e
        return {"available": False, "reason": "git_unavailable"}
    if len(ns.stdout) > config.max_git_output_bytes:
        raise AppError(413, "git_output_too_large", "Git output too large.")
    files = []
    parts = ns.stdout.split(b"\x00")
    i = 0
    while i < len(parts):
        p = parts[i]
        if not p:
            i += 1
            continue
        try:
            sp = p.split(b"\t")
            if len(sp) >= 3:
                a, d, fp = sp[0], sp[1], sp[2]
                binary = (a == b"-" or d == b"-")
                files.append({"path": fp.decode("utf-8", "replace"), "old_path": None, "additions": 0 if binary else (int(a) if a.isdigit() else 0), "deletions": 0 if binary else (int(d) if d.isdigit() else 0), "binary": binary})
        except Exception:
            pass
        i += 1
        if len(files) >= config.max_diff_files:
            raise AppError(413, "git_output_too_large", "Git output too large.")
    try:
        diff_args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
        if mode == "staged":
            diff_args.append("--cached")
        if path:
            diff_args.extend(["--", path])
        dr = runner.run(project_root, diff_args)
    except AppError as e:
        if e.status == 504:
            raise e
        if e.code == "git_output_too_large":
            raise AppError(413, "git_output_too_large", "Git output too large.")
        if e.status == 503:
            raise e
        return {"available": False, "reason": "git_unavailable"}
    if dr.truncated or len(dr.stdout) > config.max_git_output_bytes or len(dr.stdout) > config.max_diff_bytes:
        raise AppError(413, "git_output_too_large", "Git output too large.")
    try:
        text = dr.stdout.decode("utf-8")
    except Exception:
        raise AppError(415, "git_diff_unsupported_encoding", "Unsupported encoding.")
    return {"available": True, "mode": mode, "path": path, "unborn": cls.get("unborn", False), "files": files, "text": text}
