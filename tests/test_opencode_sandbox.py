from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_platform.opencode_sandbox import (
    SandboxUnavailable,
    build_filesystem_sandbox_command,
    resolve_bwrap,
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
        self.fake_bwrap.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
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
            username="opencode",
            password="test-secret-not-for-logs",
        )

    def test_command_uses_minimal_read_only_system_and_writable_workspace(self) -> None:
        executable = Path("/usr/bin/true").resolve(strict=True)
        command = self.build(executable, ["--version"])
        joined = "\n".join(command)
        self.assertIn("--die-with-parent", command)
        self.assertIn("--unshare-pid", command)
        self.assertIn("--unshare-ipc", command)
        self.assertIn("--unshare-uts", command)
        self.assertIn("--disable-userns", command)
        self.assertNotIn("--clearenv", command)
        self.assertNotIn("test-secret-not-for-logs", command)
        environment = build_sandbox_environment(username="opencode", password="test-secret-not-for-logs")
        self.assertEqual(environment["HOME"], "/run/ai-platform/home")
        self.assertEqual(environment["OPENCODE_SERVER_PASSWORD"], "test-secret-not-for-logs")
        self.assertEqual(set(environment), {"PATH", "HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "TMPDIR", "LANG", "LC_ALL", "OPENCODE_SERVER_USERNAME", "OPENCODE_SERVER_PASSWORD"})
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
        self.assertIn(f"--ro-bind\n{external.resolve()}\n/opt/ai-platform/opencode", joined)
        self.assertEqual(command[-2], "/opt/ai-platform/opencode")

    def test_rejects_broad_host_directories_as_workspace(self) -> None:
        for broad_path in (Path("/"), Path("/home"), Path("/tmp"), Path.home()):
            with self.subTest(path=str(broad_path)):
                with self.assertRaises(SandboxUnavailable):
                    build_filesystem_sandbox_command(
                        bwrap=self.fake_bwrap, executable=Path("/usr/bin/true").resolve(),
                        arguments=[], workspace=broad_path, runtime_root=self.runtime,
                        username="opencode", password="secret",
                    )

    def test_rejects_symlink_workspace_and_incomplete_runtime_layout(self) -> None:
        linked = self.root / "workspace-link"
        linked.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises(SandboxUnavailable):
            build_filesystem_sandbox_command(
                bwrap=self.fake_bwrap, executable=Path("/usr/bin/true").resolve(),
                arguments=[], workspace=linked, runtime_root=self.runtime,
                username="opencode", password="secret",
            )
        (self.runtime / "tmp").rmdir()
        (self.runtime / "tmp").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(SandboxUnavailable):
            self.build(Path("/usr/bin/true").resolve(), [])

    @unittest.skipUnless(shutil.which("bwrap") and Path("/usr/bin/python3").exists(),
                         "bubblewrap and system Python are required for the Linux integration test")
    def test_linux_sandbox_hides_host_paths_and_allows_workspace_writes(self) -> None:
        host_secret = self.root / "host-only-secret.txt"
        host_secret.write_text("must not be visible", encoding="utf-8")
        python = Path("/usr/bin/python3").resolve(strict=True)
        script = "\n".join([
            "from pathlib import Path",
            f"secret = Path({str(host_secret)!r})",
            "assert not secret.exists(), 'host temporary path leaked'",
            "assert Path('/workspace').is_dir()",
            "assert Path.home() == Path('/run/ai-platform/home')",
            "Path('/workspace/sandbox-proof.txt').write_text('workspace writable')",
            "try:",
            "    Path('/usr/share/ai-platform-write-probe').write_text('no')",
            "except OSError:",
            "    pass",
            "else:",
            "    raise AssertionError('system tree is writable')",
        ])
        command = build_filesystem_sandbox_command(
            bwrap=resolve_bwrap(), executable=python, arguments=["-c", script],
            workspace=self.workspace, runtime_root=self.runtime,
            username="opencode", password="test-secret-not-for-logs",
        )
        environment = build_sandbox_environment(username="opencode", password="test-secret-not-for-logs")
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=10, check=False)
        if result.returncode != 0 and ("Operation not permitted" in result.stderr
                                       or "No permissions to create a new namespace" in result.stderr):
            self.skipTest(f"unprivileged namespaces unavailable: {result.stderr.strip()}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.workspace / "sandbox-proof.txt").read_text(encoding="utf-8"),
                         "workspace writable")
        self.assertFalse((self.root / "usr" / "share" / "ai-platform-write-probe").exists())


if __name__ == "__main__":
    unittest.main()
