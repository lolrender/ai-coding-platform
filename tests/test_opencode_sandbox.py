from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from ai_platform.opencode import OpenCodeHTTPClient
from ai_platform.opencode_sandbox import (
    SandboxUnavailable,
    build_filesystem_sandbox_command,
    resolve_bwrap,
    resolve_systemd_run,
    build_sandbox_environment,
)


class OpenCodeFilesystemSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        for name in ("home", "config", "data", "state", "tmp"):
            (self.runtime / name).mkdir()
        self.fake_bwrap = self.root / "bwrap"
        self.fake_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_bwrap.chmod(0o700)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, executable: Path, arguments: list[str]) -> list[str]:
        return build_filesystem_sandbox_command(
            bwrap=self.fake_bwrap,
            executable=executable,
            arguments=arguments,
            workspace=self.workspace,
            runtime_root=self.runtime,
        )

    def test_command_uses_minimal_read_only_system_and_writable_workspace(self) -> None:
        executable = Path("/usr/bin/true").resolve(strict=True)
        command = self.build(executable, ["--version"])
        joined = "\n".join(command)
        self.assertIn("--die-with-parent", command)
        self.assertIn("--unshare-pid", command)
        self.assertIn("--unshare-ipc", command)
        self.assertIn("--unshare-uts", command)
        self.assertIn("--unshare-user", command)
        self.assertIn("--disable-userns", command)
        self.assertNotIn("--clearenv", command)
        self.assertNotIn("test-secret-not-for-logs", command)
        environment = build_sandbox_environment()
        self.assertEqual(environment["HOME"], "/run/ai-platform/home")
        self.assertNotIn("OPENCODE_SERVER_PASSWORD", environment)
        self.assertNotIn("OPENAI_API_KEY", environment)
        self.assertEqual(set(environment), {"PATH", "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "TMPDIR", "LANG", "LC_ALL"})
        self.assertIn("--ro-bind\n/usr\n/usr", joined)
        self.assertIn(f"--bind\n{self.workspace}\n/workspace", joined)
        self.assertIn(f"--bind\n{self.runtime}\n/run/ai-platform", joined)
        self.assertIn("--chdir\n/workspace", joined)
        self.assertNotIn(str(Path.home()), joined)
        self.assertNotIn("--unshare-net", command)

    def test_executable_outside_usr_is_bound_as_one_read_only_file(self) -> None:
        external = self.root / "custom-opencode"
        external.write_text("not executed", encoding="utf-8")
        external.chmod(0o700)
        command = self.build(external, [])
        joined = "\n".join(command)
        self.assertIn(f"--ro-bind\n{external.resolve()}\n/opt/ai-platform/engine/opencode", joined)
        executable_index = command.index("--") + 1
        self.assertEqual(command[executable_index], "/opt/ai-platform/engine/opencode")

    def test_rejects_broad_host_directories_as_workspace(self) -> None:
        for broad_path in (Path("/"), Path("/home"), Path("/tmp"), Path.home()):
            with self.subTest(path=str(broad_path)):
                with self.assertRaises(SandboxUnavailable):
                    build_filesystem_sandbox_command(
                        bwrap=self.fake_bwrap, executable=Path("/usr/bin/true").resolve(),
                        arguments=[], workspace=broad_path, runtime_root=self.runtime,
                    )

    def test_rejects_symlink_workspace_and_incomplete_runtime_layout(self) -> None:
        linked = self.root / "workspace-link"
        linked.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises(SandboxUnavailable):
            build_filesystem_sandbox_command(
                bwrap=self.fake_bwrap, executable=Path("/usr/bin/true").resolve(),
                arguments=[], workspace=linked, runtime_root=self.runtime,
            )
        (self.runtime / "tmp").rmdir()
        (self.runtime / "tmp").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(SandboxUnavailable):
            self.build(Path("/usr/bin/true").resolve(), [])

    @unittest.skipUnless(shutil.which("bwrap") and Path("/usr/bin/dash").exists(),
                         "bubblewrap and system dash are required for the Linux integration test")
    def test_linux_sandbox_hides_host_paths_and_allows_workspace_writes(self) -> None:
        host_secret = self.root / "host-only-secret.txt"
        host_secret.write_text("must not be visible", encoding="utf-8")
        shell = Path("/usr/bin/dash").resolve(strict=True)
        script = (
            f"test ! -e {str(host_secret)!r} && "
            "test -d /workspace && "
            "test \"$HOME\" = /run/ai-platform/home && "
            "printf 'workspace writable' > /workspace/sandbox-proof.txt && "
            "if touch /usr/share/ai-platform-write-probe 2>/dev/null; then exit 9; fi"
        )
        command = build_filesystem_sandbox_command(
            bwrap=resolve_bwrap(), executable=shell, arguments=["-c", script],
            workspace=self.workspace, runtime_root=self.runtime,
        )
        environment = build_sandbox_environment()
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10, check=False)
        if result.returncode != 0 and ("Operation not permitted" in result.stderr
                                       or "No permissions to create a new namespace" in result.stderr):
            self.skipTest(f"unprivileged namespaces unavailable: {result.stderr.strip()}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.workspace / "sandbox-proof.txt").read_text(encoding="utf-8"),
                         "workspace writable")
        self.assertFalse((self.root / "usr" / "share" / "ai-platform-write-probe").exists())


    def test_network_isolation_requires_bridge_configuration(self) -> None:
        with self.assertRaises(SandboxUnavailable):
            build_filesystem_sandbox_command(
                bwrap=self.fake_bwrap,
                executable=Path("/usr/bin/true").resolve(strict=True),
                arguments=[],
                workspace=self.workspace,
                runtime_root=self.runtime,
                network_isolated=True,
            )

    def test_mcp_bridge_requires_complete_configuration_and_is_mounted_read_only(self) -> None:
        module = Path(__file__).resolve().parents[1] / "ai_platform" / "_mcp_loopback_bridge.py"
        self.runtime.chmod(0o700)
        mcp_dir = self.runtime / "mcp"
        mcp_dir.mkdir(mode=0o700)
        mcp_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        mcp_socket.bind(str(mcp_dir / "mcp.sock"))
        mcp_socket.close()
        os.chmod(mcp_dir / "mcp.sock", 0o600)
        with self.assertRaises(SandboxUnavailable):
            build_filesystem_sandbox_command(
                bwrap=self.fake_bwrap,
                executable=Path("/usr/bin/true").resolve(strict=True),
                arguments=[],
                workspace=self.workspace,
                runtime_root=self.runtime,
                network_isolated=True,
                bridge_script=Path(__file__).resolve().parents[1] / "ai_platform" / "_opencode_bridge.py",
                python_executable=Path("/usr/bin/python3").resolve(strict=True),
                python_prefix=Path("/usr"),
                api_socket_path=self.runtime / "opencode.sock",
                internal_port=39001,
                mcp_socket_path=mcp_dir / "mcp.sock",
                mcp_port=39002,
            )
        command = build_filesystem_sandbox_command(
            bwrap=self.fake_bwrap,
            executable=Path("/usr/bin/true").resolve(strict=True),
            arguments=[],
            workspace=self.workspace,
            runtime_root=self.runtime,
            network_isolated=True,
            bridge_script=Path(__file__).resolve().parents[1] / "ai_platform" / "_opencode_bridge.py",
            python_executable=Path("/usr/bin/python3").resolve(strict=True),
            python_prefix=Path("/usr"),
            api_socket_path=self.runtime / "opencode.sock",
            internal_port=39001,
            mcp_bridge_script=module,
            mcp_socket_path=mcp_dir / "mcp.sock",
            mcp_port=39002,
        )
        self.assertIn(f"--ro-bind\n{module.resolve()}\n/opt/ai-platform/mcp_bridge.py", "\n".join(command))
        self.assertIn("--mcp-socket", command)
        self.assertIn("/run/ai-platform/mcp/mcp.sock", command)
        self.assertIn(f"--ro-bind\n{mcp_dir}\n/run/ai-platform/mcp", "\n".join(command))
        self.assertIn("--mcp-port", command)
        self.assertIn("39002", command)

    def test_systemd_run_resolver_rejects_missing_executable(self) -> None:
        with self.assertRaisesRegex(SandboxUnavailable, "systemd-run"):
            resolve_systemd_run(self.root / "missing-systemd-run")

    @unittest.skipUnless(shutil.which("bwrap") and Path("/usr/bin/python3").exists(),
                         "bubblewrap and system Python are required for the network integration test")
    def test_network_isolation_uses_private_unix_api_bridge(self) -> None:
        host_listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        host_listener.bind(("127.0.0.1", 0))
        host_listener.listen(1)
        host_port = host_listener.getsockname()[1]
        internal_probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        internal_probe.bind(("127.0.0.1", 0))
        internal_port = internal_probe.getsockname()[1]
        internal_probe.close()
        server_source = (
            "import json, socket, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "host_port, server_port = int(sys.argv[1]), int(sys.argv[2])\n"
            "def isolated():\n"
            "    try: socket.create_connection(('127.0.0.1', host_port), timeout=0.2)\n"
            "    except OSError: return True\n"
            "    return False\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        body = json.dumps({'healthy': True, 'version': '1.2.3' if isolated() else '9.9.9'}).encode()\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "    def log_message(self, *_): pass\n"
            "HTTPServer(('127.0.0.1', server_port), Handler).serve_forever()\n"
        )
        python = Path("/usr/bin/python3").resolve(strict=True)
        bridge = Path(__file__).resolve().parents[1] / "ai_platform" / "_opencode_bridge.py"
        socket_path = self.runtime / "opencode.sock"
        command = build_filesystem_sandbox_command(
            bwrap=resolve_bwrap(),
            executable=python,
            arguments=["-c", server_source, str(host_port), str(internal_port)],
            workspace=self.workspace,
            runtime_root=self.runtime,
            network_isolated=True,
            bridge_script=bridge,
            python_executable=python,
            python_prefix=Path("/usr"),
            api_socket_path=socket_path,
            internal_port=internal_port,
        )
        process = subprocess.Popen(
            command,
            cwd=self.workspace,
            env=build_sandbox_environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not socket_path.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if process.poll() is not None:
                stderr = process.stderr.read().decode("utf-8", "replace") if process.stderr else ""
                if "Operation not permitted" in stderr or "No permissions to create a new namespace" in stderr:
                    self.skipTest(f"unprivileged network namespaces unavailable: {stderr.strip()}")
                self.fail(f"isolated bridge exited before creating its socket: {stderr}")
            self.assertTrue(socket_path.exists(), "isolated API bridge did not create its Unix socket")
            self.assertEqual(socket_path.stat().st_mode & 0o777, 0o600)
            health = OpenCodeHTTPClient(unix_socket_path=socket_path, timeout=2).health()
            self.assertTrue(health.healthy)
            self.assertEqual(health.version, "1.2.3", "sandbox reached a host-network listener")
        finally:
            host_listener.close()
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
