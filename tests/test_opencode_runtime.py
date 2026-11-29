from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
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
        self.fake_bwrap = self.root / "bwrap-test-double"
        self.fake_bwrap.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "mounts = {}\n"
            "for index, value in enumerate(args[:-2]):\n"
            "    if value in ('--ro-bind', '--bind') and index + 2 < len(args):\n"
            "        mounts[args[index + 2]] = args[index + 1]\n"
            "separator = args.index('--')\n"
            "command = args[separator + 1:]\n"
            "command[0] = mounts.get(command[0], command[0])\n"
            "os.execvpe(command[0], command, os.environ)\n",
            encoding="utf-8",
        )
        self.fake_bwrap.chmod(0o700)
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

    def make_runtime(self, **kwargs) -> OpenCodeRuntime:
        return OpenCodeRuntime(bwrap_executable=self.fake_bwrap, **kwargs)

    def _write_executable(self, source: str) -> None:
        self.executable.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        self.executable.chmod(self.executable.stat().st_mode | stat.S_IXUSR)

    def test_launch_uses_loopback_ephemeral_port_and_scrubbed_environment(self) -> None:
        runtime = self.make_runtime()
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
            self.assertEqual(payload["home"], "/run/ai-platform/home")
            self.assertEqual(payload["config"], "/run/ai-platform/config")
            self.assertEqual(payload["data"], "/run/ai-platform/data")
            self.assertEqual(payload["state"], "/run/ai-platform/state")
            self.assertEqual(payload["password"], "[REDACTED]")
            self.assertFalse(payload["api_key_present"])
            with self.assertRaises(OpenCodeRuntimeError):
                runtime.connection_details()
        finally:
            runtime.close()



    def test_application_crash_disconnects_guardian_and_kills_server(self) -> None:
        self._write_executable("import time\ntime.sleep(60)\n")
        pid_file = self.root / "crash-pids.json"
        repo_root = Path(__file__).resolve().parents[1]
        app_source = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "from ai_platform.opencode_runtime import OpenCodeRuntime\n"
            "runtime = OpenCodeRuntime(bwrap_executable=" + repr(str(self.fake_bwrap))
            + ", termination_grace_seconds=0.1)\n"
            "started = runtime.start(" + repr(str(self.executable)) + ", "
            + repr(str(self.workspace)) + ")\n"
            "Path(" + repr(str(pid_file)) + ").write_text(json.dumps({"
            "'child': started.pid, 'guardian': runtime._process.pid"
            "}))\n"
            "os._exit(0)\n"
        )
        app_script = self.root / "crashing-app.py"
        app_script.write_text(app_source, encoding="utf-8")
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(repo_root) + (os.pathsep + existing if existing else "")
        app = subprocess.Popen([sys.executable, str(app_script)], env=env)
        self.assertEqual(app.wait(timeout=5), 0)

        deadline = time.monotonic() + 5
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(pid_file.exists(), "crashing app did not publish process IDs")
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        child_pid = pids["child"]
        guardian_pid = pids["guardian"]

        def process_running(pid: int) -> bool:
            stat_path = Path(f"/proc/{pid}/stat")
            if not stat_path.exists():
                return False
            fields = stat_path.read_text(encoding="utf-8").split()
            return fields[2] != "Z"

        deadline = time.monotonic() + 5
        while process_running(child_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(process_running(child_pid), "guardian left OpenCode running after app exit")
        deadline = time.monotonic() + 5
        while process_running(guardian_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(process_running(guardian_pid), "guardian did not exit after cleanup")

    def test_wait_until_ready_requires_authenticated_healthy_api(self) -> None:
        source = (
            "import base64, json, os, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "expected = 'Basic ' + base64.b64encode(("
            "'opencode:' + os.environ['OPENCODE_SERVER_PASSWORD']"
            ").encode()).decode()\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path != '/global/health': self.send_error(404); return\n"
            "        if self.headers.get('Authorization') != expected: self.send_error(401); return\n"
            "        body = json.dumps({'healthy': True, 'version': '1.2.3'}).encode()\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "    def log_message(self, *_): pass\n"
            "HTTPServer(('127.0.0.1', port), Handler).serve_forever()\n"
        )
        self._write_executable(source)
        runtime = self.make_runtime()
        try:
            runtime.start(self.executable, self.workspace)
            health = runtime.wait_until_ready(timeout=3, poll_interval=0.02)
            self.assertTrue(health.healthy)
            self.assertEqual(health.version, "1.2.3")
        finally:
            runtime.close()

    def test_wait_until_ready_fails_when_process_exits_early(self) -> None:
        runtime = self.make_runtime()
        try:
            runtime.start(self.executable, self.workspace)
            with self.assertRaisesRegex(OpenCodeRuntimeError, "exited before becoming ready"):
                runtime.wait_until_ready(timeout=3, poll_interval=0.02)
        finally:
            runtime.close()

    def test_wait_until_ready_enforces_deadline(self) -> None:
        runtime = self.make_runtime()
        try:
            runtime.start(self.executable, self.workspace)
            with self.assertRaisesRegex(OpenCodeRuntimeError, "readiness deadline"):
                runtime.wait_until_ready(timeout=0.05, poll_interval=0.01)
        finally:
            runtime.close()

    def test_wait_until_ready_validates_time_limits(self) -> None:
        runtime = self.make_runtime()
        for kwargs in (
            {"timeout": True},
            {"timeout": float("inf")},
            {"timeout": 0.01},
            {"poll_interval": 0},
            {"poll_interval": 2},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                runtime.wait_until_ready(**kwargs)

    def test_output_buffers_are_bounded(self) -> None:
        self._write_executable(
            "import sys\n"
            "sys.stdout.write('A' * 8192)\n"
            "sys.stderr.write('B' * 8192)\n"
            "sys.stdout.flush(); sys.stderr.flush()\n"
        )
        runtime = self.make_runtime(max_output_bytes=128)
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
        runtime = self.make_runtime(termination_grace_seconds=0.1)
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
        child_pid_path = repr(str(child_pid_file))
        parent_source = (
            "import os, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
            "child = os.fork()\n"
            "if child == 0:\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    with open(" + child_pid_path + ", 'w') as stream: "
            "stream.write(str(os.getpid()))\n"
            "    time.sleep(60)\n"
            "    os._exit(0)\n"
            "while not os.path.exists(" + child_pid_path + "): "
            "time.sleep(0.01)\n"
            "time.sleep(60)\n"
        )
        self._write_executable(parent_source)
        runtime = self.make_runtime(termination_grace_seconds=0.1)
        try:
            runtime.start(self.executable, self.workspace)
            import time
            deadline = time.monotonic() + 5
            while (
                (not child_pid_file.exists() or child_pid_file.stat().st_size == 0)
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertTrue(
                child_pid_file.exists() and child_pid_file.stat().st_size > 0,
                "child process did not publish its PID",
            )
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
        runtime = self.make_runtime()
        try:
            runtime.start(self.executable, self.workspace)
            snapshot = runtime.wait(timeout=5)
            self.assertIn("[REDACTED]", snapshot.stdout)
            self.assertNotIn(runtime._password, snapshot.stdout)
        finally:
            runtime.close()

    def test_start_fails_closed_when_bubblewrap_is_missing(self) -> None:
        runtime = OpenCodeRuntime(bwrap_executable=self.root / "missing-bwrap")
        with self.assertRaisesRegex(OpenCodeRuntimeError, "required Bubblewrap sandbox"):
            runtime.start(self.executable, self.workspace)
        self.assertIsNone(runtime._process)
        runtime.close()

    def test_rejects_symlinked_or_invalid_paths(self) -> None:
        runtime = self.make_runtime()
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
        runtime = self.make_runtime()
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
