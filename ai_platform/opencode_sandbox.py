from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


class SandboxUnavailable(RuntimeError):
    """The required Linux filesystem sandbox cannot be established."""


_ALLOWED_RUNTIME_DIRS = ("home", "config", "data", "state", "tmp")
_SANDBOX_RUNTIME_ROOT = "/run/ai-platform"


def resolve_bwrap(value: str | os.PathLike[str] | None = None) -> Path:
    """Resolve a trusted bubblewrap executable or fail closed."""
    candidate = Path(value) if value is not None else Path(shutil.which("bwrap") or "")
    if not candidate.is_absolute():
        raise SandboxUnavailable("Bubblewrap (bwrap) is not installed or not an absolute path.")
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailable("Bubblewrap (bwrap) is unavailable.") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise SandboxUnavailable("Bubblewrap must be a regular executable file.")
    return resolved


def _directory(value: str | os.PathLike[str], label: str) -> Path:
    candidate = Path(value)
    if not candidate.is_absolute() or candidate.is_symlink():
        raise SandboxUnavailable(f"The {label} path must be absolute and must not be a symlink.")
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailable(f"The {label} directory is unavailable.") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise SandboxUnavailable(f"The {label} path must be a directory.")
    return resolved


def build_filesystem_sandbox_command(
    *,
    bwrap: str | os.PathLike[str],
    executable: str | os.PathLike[str],
    arguments: list[str],
    workspace: str | os.PathLike[str],
    runtime_root: str | os.PathLike[str],
    username: str,
    password: str,
) -> list[str]:
    """Build a fail-closed, filesystem-confined Linux command.

    The sandbox exposes the host /usr tree read-only, a small read-only set of
    system configuration files, the selected writable workspace, and private
    ephemeral runtime directories. It deliberately does not isolate networking
    in this increment; network policy is a separate gate.
    """
    bwrap_path = resolve_bwrap(bwrap)
    workspace_path = _directory(workspace, "workspace")
    runtime_path = _directory(runtime_root, "runtime")
    binary_path = Path(executable)
    if not binary_path.is_absolute() or binary_path.is_symlink():
        raise SandboxUnavailable("The OpenCode executable must be absolute and must not be a symlink.")
    try:
        binary_path = binary_path.resolve(strict=True)
        binary_info = binary_path.stat()
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailable("The OpenCode executable is unavailable.") from exc
    if not stat.S_ISREG(binary_info.st_mode) or not os.access(binary_path, os.X_OK):
        raise SandboxUnavailable("The OpenCode executable must be a regular executable file.")
    if not isinstance(arguments, list) or not all(isinstance(arg, str) and "\x00" not in arg for arg in arguments):
        raise SandboxUnavailable("OpenCode arguments must be a list of strings.")
    if (not isinstance(username, str) or not username or "\x00" in username
            or not isinstance(password, str) or not password or "\x00" in password):
        raise SandboxUnavailable("OpenCode sandbox credentials are invalid.")

    protected_roots = {
        Path("/"), Path("/home"), Path("/root"), Path("/tmp"), Path("/var"),
        Path("/usr"), Path("/etc"), Path("/opt"), Path("/run"), Path("/proc"),
        Path("/dev"), Path("/sys"), Path("/boot"), Path("/mnt"), Path("/media"),
    }
    home_path = Path.home().resolve()
    if workspace_path in protected_roots or workspace_path == home_path:
        raise SandboxUnavailable("The workspace path is too broad to expose safely.")
    if runtime_path in protected_roots or runtime_path == home_path:
        raise SandboxUnavailable("The private runtime path is too broad to expose safely.")
    if (
        workspace_path == runtime_path
        or workspace_path.is_relative_to(runtime_path)
        or runtime_path.is_relative_to(workspace_path)
    ):
        raise SandboxUnavailable("Workspace and runtime directories must be separate.")

    for name in _ALLOWED_RUNTIME_DIRS:
        directory = runtime_path / name
        try:
            info = directory.lstat()
        except OSError as exc:
            raise SandboxUnavailable("The private runtime directory layout is incomplete.") from exc
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise SandboxUnavailable("Private runtime directories must be real directories.")

    command = [
        str(bwrap_path),
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--disable-userns",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib", "/lib64",
        "--dir", "/etc",
        "--dir", "/etc/ssl",
        "--dir", "/etc/ssl/certs",
        "--ro-bind-try", "/etc/ssl/certs", "/etc/ssl/certs",
        "--ro-bind-try", "/etc/ssl/cert.pem", "/etc/ssl/cert.pem",
        "--ro-bind-try", "/etc/hosts", "/etc/hosts",
        "--ro-bind-try", "/etc/resolv.conf", "/etc/resolv.conf",
        "--ro-bind-try", "/etc/nsswitch.conf", "/etc/nsswitch.conf",
        "--ro-bind-try", "/etc/passwd", "/etc/passwd",
        "--ro-bind-try", "/etc/group", "/etc/group",
        "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--tmpfs", "/run",
        "--dir", _SANDBOX_RUNTIME_ROOT,
        "--bind", str(runtime_path), _SANDBOX_RUNTIME_ROOT,
        "--dir", "/workspace",
        "--bind", str(workspace_path), "/workspace",
        "--chdir", "/workspace",
    ]

    if binary_path.is_relative_to(Path("/usr")):
        sandbox_executable = str(binary_path)
    else:
        command.extend([
            "--dir", "/opt",
            "--dir", "/opt/ai-platform",
            "--ro-bind", str(binary_path), "/opt/ai-platform/opencode",
        ])
        sandbox_executable = "/opt/ai-platform/opencode"

    command.extend(["--", sandbox_executable, *arguments])
    return command


def build_sandbox_environment(*, username: str, password: str) -> dict[str, str]:
    """Return the complete child environment without exposing secrets in argv."""
    if (
        not isinstance(username, str) or not username or "\x00" in username
        or not isinstance(password, str) or not password or "\x00" in password
    ):
        raise SandboxUnavailable("OpenCode sandbox credentials are invalid.")
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": f"{_SANDBOX_RUNTIME_ROOT}/home",
        "XDG_CONFIG_HOME": f"{_SANDBOX_RUNTIME_ROOT}/config",
        "XDG_DATA_HOME": f"{_SANDBOX_RUNTIME_ROOT}/data",
        "XDG_STATE_HOME": f"{_SANDBOX_RUNTIME_ROOT}/state",
        "TMPDIR": f"{_SANDBOX_RUNTIME_ROOT}/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "OPENCODE_SERVER_USERNAME": username,
        "OPENCODE_SERVER_PASSWORD": password,
    }
