from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from ai_platform.opencode_runtime import OpenCodeRuntime, OpenCodeRuntimeError


class OpenCodeRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.executable = self.root / "fake-opencode"
        self._write_executable(
            "import json, os, sys\n"
            "print(json.dumps({"
            "'args': sys.argv[1:], "
            "'home': os.environ.get('HOME'), "
            "'config': os.environ.get('XDG_CONFIG_HOME'), "
            "'data': os.environ.get('XDG_DATA_HOME'), "
            "'state': os.environ.get('XDG_STATE_HOME'), "
            "'password': os.environ.get('OPENCODE_SERVER_PASSWORD'), "
            "'api_key_present': 'OPENAI_API_KEY' in os.environ"
            "}), flush=True)\n"
            "import time; time.sleep(0.25)\n"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _write_executable(self, source: str) -> None:
        self.executable.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        self.executable.chmod(self.executable.stat().st_mode | stat.S_IXUSR)

    def test_launch_uses_loopback_ephemeral_port_and_scrubbed_environment(self) -> None:
        runtime = OpenCodeRuntime()
        try:
            started = runtime.start(self.executable, self.workspace)
            self.assertGreater(started.port, 0)
            host, port, password = runtime.connection_details()
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, started.port)
            self.assertGreaterEqual(len(password), 32)
            finished = runtime.wait(timeout=5)
            payload = json.loads(finished.stdout.strip())
            self.assertEqual(
                payload["args"],
                ["serve", "--hostname", "127.0.0.1", "--port", str(started.port)],
            )
            self.assertNotEqual(payload["home"], str(Path.home()))
            isolated_root = Path(payload["home"]).parent
            self.assertEqual(Path(payload["config"]).parent, isolated_root)
            self.assertEqual(Path(payload["data"]).parent, isolated_root)
            self.assertEqual(Path(payload["state"]).parent, isolated_root)
            self.assertEqual(payload["password"], "[REDACTED]")
            self.assertFalse(payload["api_key_present"])
            with self.assertRaises(OpenCodeRuntimeError):
                runtime.connection_details()
        finally:
            runtime.close()

    def test_output_buffers_are_bounded(self) -> None:
        self._write_executable(
            "import sys\n"
            "sys.stdout.write('A' * 8192)\n"
            "sys.stderr.write('B' * 8192)\n"
            "sys.stdout.flush(); sys.stderr.flush()\n"
        )
        runtime = OpenCodeRuntime(max_output_bytes=128)
        try:
            runtime.start(self.executable, self.workspace)
            snapshot = runtime.wait(timeout=5)
            self.assertLessEqual(len(snapshot.stdout.encode()), 128)
            self.assertLessEqual(len(snapshot.stderr.encode()), 128)
            self.assertEqual(snapshot.stdout, "A" * 128)
            self.assertEqual(snapshot.stderr, "B" * 128)
        finally:
            runtime.close()

    def test_stop_terminates_the_process_group(self) -> None:
        self._write_executable("import time\ntime.sleep(60)\n")
        runtime = OpenCodeRuntime(termination_grace_seconds=0.1)
        try:
            started = runtime.start(self.executable, self.workspace)
            stopped = runtime.stop()
            self.assertFalse(stopped.running)
            self.assertIsNotNone(stopped.returncode)
            self.assertEqual(stopped.pid, started.pid)
        finally:
            runtime.close()


    def test_stop_kills_descendants_that_outlive_the_session_leader(self) -> None:
        child_pid_file = self.root / "child.pid"
        parent_source = (
            "import os, signal, sys, time\\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\\n"
            "child = os.fork()\\n"
            "if child == 0:\\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
            "    with open("
            + JSON.stringify(String(child_pid_file))
            + ", 'w') as stream: stream.write(str(os.getpid()))\\n"
            "    time.sleep(60)\\n"
            "    os._exit(0)\\n"
            "while not os.path.exists("
            + JSON.stringify(String(child_pid_file))
            + "): time.sleep(0.01)\\n"
            "time.sleep(60)\\n"
        )
        self._write_executable(parent_source)
        runtime = OpenCodeRuntime(termination_grace_seconds=0.1)
        try:
            runtime.start(self.executable, self.workspace)
            deadline = __import__("time").monotonic() + 5
            while not child_pid_file.exists() and __import__("time").monotonic() < deadline:
                __import__("time").sleep(0.01)
            self.assertTrue(child_pid_file.exists(), "child process did not start")
            child_pid = int(child_pid_file.read_text(encoding="utf-8"))
            stopped = runtime.stop()
            self.assertFalse(stopped.running)
            # A killed child may briefly remain as a zombie until collected.
            stat_path = Path(f"/proc/{child_pid}/stat")
            if stat_path.exists():
                fields = stat_path.read_text(encoding="utf-8").split()
                self.assertEqual(fields[2], "Z")
        finally:
            runtime.close()

    def test_password_is_redacted_from_captured_output(self) -> None:
        self._write_executable(
            "import os\n"
            "print(os.environ['OPENCODE_SERVER_PASSWORD'], flush=True)\n"
        )
        runtime = OpenCodeRuntime()
        try:
            runtime.start(self.executable, self.workspace)
            snapshot = runtime.wait(timeout=5)
            self.assertIn("[REDACTED]", snapshot.stdout)
            self.assertNotIn(runtime._password, snapshot.stdout)
        finally:
            runtime.close()

    def test_rejects_symlinked_or_invalid_paths(self) -> None:
        runtime = OpenCodeRuntime()
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start("relative/opencode", self.workspace)
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start(self.executable, self.root / "missing")
        link = self.root / "workspace-link"
        link.symlink_to(self.workspace, target_is_directory=True)
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start(self.executable, link)
        executable_link = self.root / "opencode-link"
        executable_link.symlink_to(self.executable)
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start(executable_link, self.workspace)
        runtime.close()

    def test_runtime_cannot_be_restarted_or_reused_after_close(self) -> None:
        runtime = OpenCodeRuntime()
        runtime.start(self.executable, self.workspace)
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start(self.executable, self.workspace)
        runtime.close()
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.start(self.executable, self.workspace)

    def test_configuration_limits_are_validated(self) -> None:
        for kwargs in (
            {"max_output_bytes": 0},
            {"max_output_bytes": True},
            {"max_output_bytes": 4 * 1024 * 1024 + 1},
            {"termination_grace_seconds": 0},
            {"termination_grace_seconds": float("nan")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                OpenCodeRuntime(**kwargs)


if __name__ == "__main__":
    unittest.main()
