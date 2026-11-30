from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


class SandboxUnavailable(RuntimeError):
    """The required Linux filesystem sandbox cannot be established."""


_ALLOWED_RUNTIME_DIRS = ("home", "config", "data", "state", "tmp")
_SANDBOX_RUNTIME_ROOT = "/run/ai-platform"


def resolve_systemd_run(value: str | os.PathLike[str] | None = None) -> Path:
    """Resolve systemd-run; hard cgroup limits are mandatory for runtime launch."""
    candidate = Path(value) if value is not None else Path(shutil.which("systemd-run") or "")
    if not candidate.is_absolute():
        raise SandboxUnavailable("systemd-run is unavailable; hard resource limits cannot be enforced.")
    try:
        resolved = candidate.resolve(strict=True)
        info = resolved.stat()
    except (OSError, RuntimeError) as exc:
        raise SandboxUnavailable("systemd-run is unavailable; hard resource limits cannot be enforced.") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise SandboxUnavailable("systemd-run must be a regular executable file.")
    return resolved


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
    network_isolated: bool = False,
    bridge_script: str | os.PathLike[str] | None = None,
    python_executable: str | os.PathLike[str] | None = None,
    python_prefix: str | os.PathLike[str] | None = None,
    api_socket_path: str | os.PathLike[str] | None = None,
    internal_port: int | None = None,
    mcp_bridge_script: str | os.PathLike[str] | None = None,
    mcp_socket_path: str | os.PathLike[str] | None = None,
    mcp_port: int | None = None,
) -> list[str]:
    """Build a fail-closed, filesystem-confined Linux command.

    The sandbox exposes the host /usr tree read-only, a small read-only set of
    system configuration files, the selected writable workspace, and private
    ephemeral runtime directories. When requested, it also creates a network
    namespace with loopback-only access and launches a Unix-socket API bridge.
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

    if network_isolated and (
        bridge_script is None or python_executable is None or python_prefix is None
        or api_socket_path is None or isinstance(internal_port, bool)
        or not isinstance(internal_port, int) or not 1 <= internal_port <= 65535
    ):
        raise SandboxUnavailable("Network isolation requires a private API bridge and interpreter.")
    if (mcp_bridge_script is None) != (mcp_socket_path is None) or (
        mcp_bridge_script is None
    ) != (mcp_port is None):
        raise SandboxUnavailable("MCP isolation requires a bridge module, private socket, and port together.")
    if mcp_socket_path is not None:
        socket_path = Path(mcp_socket_path)
        if (
            not network_isolated
            or socket_path != runtime_path / "mcp" / "mcp.sock"
            or isinstance(mcp_port, bool)
            or not isinstance(mcp_port, int)
            or not 1 <= mcp_port <= 65535
        ):
            raise SandboxUnavailable("The MCP bridge configuration is invalid.")
        try:
            socket_info = socket_path.lstat()
            parent_info = socket_path.parent.lstat()
        except OSError as exc:
            raise SandboxUnavailable("The private MCP socket is unavailable.") from exc
        if (
            not stat.S_ISSOCK(socket_info.st_mode)
            or socket_info.st_uid != os.geteuid()
            or stat.S_IMODE(socket_info.st_mode) != 0o600
            or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o077
        ):
            raise SandboxUnavailable("The MCP socket must be a mode-0600 socket in a private runtime directory.")
    command = [
        str(bwrap_path),
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-user",
        "--disable-userns",
        *(["--unshare-net"] if network_isolated else []),
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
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

    if mcp_socket_path is not None:
        command.extend(["--ro-bind", str(Path(mcp_socket_path).parent), "/run/ai-platform/mcp"])

    if binary_path.is_relative_to(Path("/usr")):
        sandbox_executable = str(binary_path)
    else:
        command.extend([
            "--dir", "/opt",
            "--dir", "/opt/ai-platform",
            "--dir", "/opt/ai-platform/engine",
            "--ro-bind", str(binary_path), "/opt/ai-platform/engine/opencode",
        ])
        sandbox_executable = "/opt/ai-platform/engine/opencode"

    if network_isolated:
        bridge_path = Path(bridge_script)  # type: ignore[arg-type]
        python_path = Path(python_executable)  # type: ignore[arg-type]
        prefix_path = Path(python_prefix)  # type: ignore[arg-type]
        socket_path = Path(api_socket_path)  # type: ignore[arg-type]
        for path, label in ((bridge_path, "bridge script"), (python_path, "Python interpreter")):
            if not path.is_absolute() or path.is_symlink():
                raise SandboxUnavailable(f"The {label} path must be absolute and must not be a symlink.")
            try:
                resolved_path = path.resolve(strict=True)
                info = resolved_path.stat()
            except (OSError, RuntimeError) as exc:
                raise SandboxUnavailable(f"The {label} is unavailable.") from exc
            if not stat.S_ISREG(info.st_mode):
                raise SandboxUnavailable(f"The {label} must be a regular file.")
        try:
            bridge_path = bridge_path.resolve(strict=True)
            python_path = python_path.resolve(strict=True)
            prefix_path = prefix_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise SandboxUnavailable("The bridge interpreter layout is unavailable.") from exc
        if not prefix_path.is_dir() or not python_path.is_relative_to(prefix_path):
            raise SandboxUnavailable("The Python interpreter must be contained in its prefix directory.")
        if socket_path != runtime_path / "opencode.sock":
            raise SandboxUnavailable("The API socket must be inside the private runtime directory.")
        if binary_path.is_relative_to(Path("/usr")):
            command.extend(["--dir", "/opt", "--dir", "/opt/ai-platform"])
        command.extend(["--ro-bind", str(bridge_path), "/opt/ai-platform/bridge.py"])
        if mcp_bridge_script is not None:
            mcp_module_path = Path(mcp_bridge_script)
            if not mcp_module_path.is_absolute() or mcp_module_path.is_symlink():
                raise SandboxUnavailable("The MCP bridge module path must be absolute and must not be a symlink.")
            try:
                mcp_module_path = mcp_module_path.resolve(strict=True)
                mcp_module_info = mcp_module_path.stat()
            except (OSError, RuntimeError) as exc:
                raise SandboxUnavailable("The MCP bridge module is unavailable.") from exc
            if not stat.S_ISREG(mcp_module_info.st_mode):
                raise SandboxUnavailable("The MCP bridge module must be a regular file.")
            command.extend(["--ro-bind", str(mcp_module_path), "/opt/ai-platform/mcp_bridge.py"])
        if prefix_path.is_relative_to(Path("/usr")):
            sandbox_python = str(python_path)
        else:
            command.extend([
                "--dir", "/opt/ai-platform/python-runtime",
                "--ro-bind", str(prefix_path), "/opt/ai-platform/python-runtime",
            ])
            sandbox_python = str(
                Path("/opt/ai-platform/python-runtime") / python_path.relative_to(prefix_path)
            )
        command.extend([
            "--", sandbox_python, "-I", "-S", "/opt/ai-platform/bridge.py",
            "--socket", "/run/ai-platform/opencode.sock",
            "--port", str(internal_port),
            *(
                ["--mcp-socket", "/run/ai-platform/mcp/mcp.sock",
                 "--mcp-port", str(mcp_port),
                 "--mcp-bridge-module", "/opt/ai-platform/mcp_bridge.py"]
                if mcp_socket_path is not None else []
            ),
            "--", sandbox_executable, *arguments,
        ])
    else:
        command.extend(["--", sandbox_executable, *arguments])
    return command


def build_sandbox_environment() -> dict[str, str]:
    """Return a minimal environment containing no provider or server credentials."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": f"{_SANDBOX_RUNTIME_ROOT}/home",
        "XDG_CONFIG_HOME": f"{_SANDBOX_RUNTIME_ROOT}/config",
        "XDG_DATA_HOME": f"{_SANDBOX_RUNTIME_ROOT}/data",
        "XDG_STATE_HOME": f"{_SANDBOX_RUNTIME_ROOT}/state",
        "TMPDIR": f"{_SANDBOX_RUNTIME_ROOT}/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
