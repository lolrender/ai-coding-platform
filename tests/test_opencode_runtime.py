from __future__ import annotations

import http.client
import json
import os
import stat
import subprocess
import sys
import time
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from ai_platform.files import ProjectFiles
from ai_platform.mcp_server import MCP_PROTOCOL_VERSION
from ai_platform.opencode_runtime import OpenCodeRuntime, OpenCodeRuntimeError
from ai_platform.opencode import OpenCodeHTTPClient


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
            "import os, sys, tempfile\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "mounts = {}\n"
            "for index, value in enumerate(args[:-2]):\n"
            "    if value in ('--ro-bind', '--bind') and index + 2 < len(args):\n"
            "        mounts[args[index + 2]] = args[index + 1]\n"
            "def mapped(path):\n"
            "    for target, source in sorted(mounts.items(), key=lambda pair: len(pair[0]), reverse=True):\n"
            "        if path == target or path.startswith(target + '/'):\n"
            "            return source + path[len(target):]\n"
            "    return path\n"
            "separator = args.index('--')\n"
            "command = args[separator + 1:]\n"
            "command[0] = mapped(command[0])\n"
            "command[3] = mapped(command[3])\n"
            "for option in ('--socket', '--mcp-socket', '--mcp-bridge-module'):\n"
            "    if option in command:\n"
            "        option_index = command.index(option)\n"
            "        command[option_index + 1] = mapped(command[option_index + 1])\n"
            "if '--mcp-socket' in command:\n"
            "    bridge_source = Path(command[3]).read_text(encoding='utf-8')\n"
            "    socket_path = command[command.index('--mcp-socket') + 1]\n"
            "    module_path = command[command.index('--mcp-bridge-module') + 1]\n"
            "    bridge_source = bridge_source.replace('\\\"/run/ai-platform/mcp/mcp.sock\\\"', repr(socket_path))\n"
            "    bridge_source = bridge_source.replace('\\\"/opt/ai-platform/mcp_bridge.py\\\"', repr(module_path))\n"
            "    descriptor, bridge_copy = tempfile.mkstemp(prefix='opencode-bridge-test-', suffix='.py')\n"
            "    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream: stream.write(bridge_source)\n"
            "    command[3] = bridge_copy\n"
            "child_separator = command.index('--')\n"
            "command[child_separator + 1] = mapped(command[child_separator + 1])\n"
            "environment = os.environ.copy()\n"
            "for key in ('HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'TMPDIR', 'OPENCODE_CONFIG'):\n"
            "    if environment.get(key): environment[key] = mapped(environment[key])\n"
            "cwd = mapped(args[args.index('--chdir') + 1])\n"
            "os.chdir(cwd)\n"
            "os.execvpe(command[0], command, environment)\n",
            encoding="utf-8",
        )
        self.fake_bwrap.chmod(0o700)
        self.fake_systemd_run = self.root / "systemd-run-test-double"
        self.systemd_log = self.root / "systemd-run-args.json"
        self.fake_systemd_run.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "with open(" + repr(str(self.systemd_log)) + ", 'w') as stream: json.dump(args, stream)\n"
            "separator = args.index('--')\n"
            "command = args[separator + 1:]\n"
            "os.execvpe(command[0], command, os.environ)\n",
            encoding="utf-8",
        )
        self.fake_systemd_run.chmod(0o700)
        self._write_executable(
            "import json, os, resource, sys\n"
            "print(json.dumps({"
            "'args': sys.argv[1:], "
            "'home': os.environ.get('HOME'), "
            "'config': os.environ.get('XDG_CONFIG_HOME'), "
            "'opencode_config': os.environ.get('OPENCODE_CONFIG'), "
            "'data': os.environ.get('XDG_DATA_HOME'), "
            "'state': os.environ.get('XDG_STATE_HOME'), "
            "'password': os.environ.get('OPENCODE_SERVER_PASSWORD'), "
            "'api_key_present': 'OPENAI_API_KEY' in os.environ, "
            "'nofile': resource.getrlimit(resource.RLIMIT_NOFILE)[0], "
            "'core': resource.getrlimit(resource.RLIMIT_CORE)[0], "
            "'fsize': resource.getrlimit(resource.RLIMIT_FSIZE)[0]"
            "}), flush=True)\n"
            "import time; time.sleep(0.25)\n"
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_runtime(self, **kwargs) -> OpenCodeRuntime:
        return OpenCodeRuntime(
            bwrap_executable=self.fake_bwrap,
            systemd_run_executable=self.fake_systemd_run,
            **kwargs,
        )

    def _write_executable(self, source: str) -> None:
        self.executable.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
        self.executable.chmod(self.executable.stat().st_mode | stat.S_IXUSR)

    def test_launch_uses_loopback_ephemeral_port_and_scrubbed_environment(self) -> None:
        runtime = self.make_runtime()
        try:
            started = runtime.start(self.executable, self.workspace)
            self.assertGreater(started.port, 0)
            socket_path = runtime.api_socket_path()
            self.assertEqual(str(socket_path), started.socket_path)
            socket_deadline = time.monotonic() + 5
            while not socket_path.exists() and time.monotonic() < socket_deadline:
                time.sleep(0.01)
            self.assertTrue(socket_path.exists())
            finished = runtime.wait(timeout=5)
            payload = json.loads(finished.stdout.strip())
            self.assertEqual(
                payload["args"],
                ["serve", "--hostname", "127.0.0.1", "--port", str(started.port)],
            )
            # The fake Bubblewrap launcher translates sandbox mount paths back
            # to host paths so the test executable can access its temporary dirs.
            runtime_root = Path(started.socket_path).parent
            self.assertEqual(payload["home"], str(runtime_root / "home"))
            self.assertEqual(payload["config"], str(runtime_root / "config"))
            self.assertIsNone(payload["opencode_config"])
            self.assertEqual(payload["data"], str(runtime_root / "data"))
            self.assertEqual(payload["state"], str(runtime_root / "state"))
            self.assertIsNone(payload["password"])
            self.assertFalse(payload["api_key_present"])
            self.assertEqual(payload["nofile"], 256)
            self.assertEqual(payload["core"], 0)
            self.assertEqual(payload["fsize"], 256 * 1024 * 1024)
            scope_args = json.loads(self.systemd_log.read_text(encoding="utf-8"))
            self.assertIn("--property=MemoryAccounting=yes", scope_args)
            self.assertIn("--property=CPUAccounting=yes", scope_args)
            self.assertIn("--property=TasksAccounting=yes", scope_args)
            self.assertIn("--property=MemoryMax=1073741824", scope_args)
            self.assertIn("--property=MemorySwapMax=0", scope_args)
            self.assertIn("--property=CPUQuota=150%", scope_args)
            self.assertIn("--property=TasksMax=128", scope_args)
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
            + ", systemd_run_executable=" + repr(str(self.fake_systemd_run))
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

    def test_runtime_rejects_mcp_files_for_a_different_workspace(self) -> None:
        other = self.root / "other-workspace"
        other.mkdir()
        files = ProjectFiles(other, max_file_bytes=1024, max_dir_entries=100, max_path_length=4096)
        runtime = self.make_runtime()
        with self.assertRaisesRegex(ValueError, "must match the isolated workspace"):
            runtime.start(self.executable, self.workspace, mcp_files=files)
        runtime.close()

    def test_runtime_starts_and_stops_optional_read_only_mcp_service(self) -> None:
        source = """import http.client
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

config_path = os.environ.get("OPENCODE_CONFIG")
if not config_path:
    raise SystemExit("OpenCode MCP config path was not set")
config = json.loads(Path(config_path).read_text(encoding="utf-8"))
mcp = config.get("mcp", {}).get("platform", {})
if mcp.get("type") != "remote" or mcp.get("enabled") is not True:
    raise SystemExit("OpenCode MCP config was not loaded")
if any("Bearer " in value for value in os.environ.values()):
    raise SystemExit("MCP bearer token leaked into child environment")

parsed = urlsplit(mcp["url"])
headers = {
    "Authorization": mcp["headers"]["Authorization"],
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=3)


def mcp_post(message, session_id=None):
    request_headers = dict(headers)
    if session_id:
        request_headers.update({
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": "2025-11-25",
        })
    connection.request("POST", parsed.path, body=json.dumps(message), headers=request_headers)
    response = connection.getresponse()
    body = response.read()
    return response.status, response.getheader("Mcp-Session-Id"), json.loads(body) if body else None


status, session_id, initialized = mcp_post({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "opencode-v1-test", "version": "1.19.4"},
    },
})
if status != 200 or not session_id or initialized["result"]["protocolVersion"] != "2025-11-25":
    raise SystemExit("OpenCode MCP initialization failed")
status, _, _ = mcp_post(
    {"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id
)
if status != 202:
    raise SystemExit("OpenCode MCP initialized notification failed")
status, _, listed = mcp_post(
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session_id
)
names = sorted(item["name"] for item in listed["result"]["tools"])
if status != 200 or names != ["list_workspace_files", "read_workspace_file"]:
    raise SystemExit("OpenCode MCP tool catalog is not the expected read-only set")
connection.close()

port = int(sys.argv[sys.argv.index("--port") + 1])


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/global/health":
            body = {"healthy": True, "version": "1.19.4"}
        elif self.path == "/mcp":
            body = {"platform": {"status": "connected"}}
        elif self.path == "/experimental/tool/ids":
            body = ["platform_list_workspace_files", "platform_read_workspace_file"]
        else:
            self.send_error(404)
            return
        encoded = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_):
        pass


HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""
        self._write_executable(source)
        (self.workspace / "visible.txt").write_text("workspace read only", encoding="utf-8")
        files = ProjectFiles(
            self.workspace, max_file_bytes=4096, max_dir_entries=100, max_path_length=4096
        )
        runtime = self.make_runtime()
        mcp_socket = None
        try:
            runtime.start(self.executable, self.workspace, mcp_files=files)
            runtime_root = Path(runtime._temporary.name) / "runtime"
            config_path = runtime_root / "config" / "opencode.json"
            self.assertEqual(stat.S_IMODE(config_path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                config["mcp"]["platform"],
                {
                    "type": "remote",
                    "url": f"http://127.0.0.1:{runtime._mcp_port}/mcp",
                    "enabled": True,
                    "headers": {"Authorization": "Bearer " + runtime._mcp_token},
                    "oauth": False,
                    "timeout": 5000,
                },
            )
            try:
                runtime.wait_until_ready(timeout=5, poll_interval=0.02)
            except OpenCodeRuntimeError as exc:
                snapshot = runtime.snapshot()
                self.fail(
                    f"{exc}; bridge stdout={snapshot.stdout!r}; "
                    f"bridge stderr={snapshot.stderr!r}"
                )
            client = OpenCodeHTTPClient(unix_socket_path=runtime.api_socket_path(), timeout=3)
            client.verify_mcp_connected("platform")
            self.assertEqual(
                client.tool_ids(),
                frozenset({"platform_list_workspace_files", "platform_read_workspace_file"}),
            )
            mcp_socket = Path(runtime._temporary.name) / "runtime" / "mcp" / "mcp.sock"
            self.assertTrue(mcp_socket.exists())
        finally:
            runtime.close()
        self.assertIsNotNone(mcp_socket)
        self.assertFalse(mcp_socket.exists())
        with self.assertRaises(OpenCodeRuntimeError):
            runtime.mcp_connection()

    def test_wait_until_ready_requires_healthy_api(self) -> None:
        source = (
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path != '/global/health': self.send_error(404); return\n"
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
        child_pid_file = self.workspace / "child.pid"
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

    def test_child_environment_contains_no_server_or_provider_credentials(self) -> None:
        self._write_executable(
            "import json, os\n"
            "keys = ('OPENCODE_SERVER_PASSWORD', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY')\n"
            "print(json.dumps({key: key in os.environ for key in keys}), flush=True)\n"
        )
        runtime = self.make_runtime()
        try:
            runtime.start(self.executable, self.workspace)
            snapshot = runtime.wait(timeout=5)
            payload = json.loads(snapshot.stdout.strip())
            self.assertTrue(all(value is False for value in payload.values()))
        finally:
            runtime.close()

    def test_start_fails_closed_when_bubblewrap_is_missing(self) -> None:
        runtime = OpenCodeRuntime(
            bwrap_executable=self.root / "missing-bwrap",
            systemd_run_executable=self.fake_systemd_run,
        )
        with self.assertRaisesRegex(OpenCodeRuntimeError, "Bubblewrap and systemd-run"):
            runtime.start(self.executable, self.workspace)
        self.assertIsNone(runtime._process)
        runtime.close()

    def test_start_fails_closed_when_systemd_resource_scope_is_missing(self) -> None:
        runtime = OpenCodeRuntime(
            bwrap_executable=self.fake_bwrap,
            systemd_run_executable=self.root / "missing-systemd-run",
        )
        with self.assertRaisesRegex(OpenCodeRuntimeError, "systemd-run"):
            runtime.start(self.executable, self.workspace)
        self.assertIsNone(runtime._process)
        runtime.close()

    def test_runtime_enforces_wall_clock_deadline(self) -> None:
        self._write_executable("import time\ntime.sleep(60)\n")
        runtime = self.make_runtime(max_runtime_seconds=0.2, termination_grace_seconds=0.1)
        try:
            runtime.start(self.executable, self.workspace)
            finished = runtime.wait(timeout=5)
            self.assertFalse(finished.running)
        finally:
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
            {"max_memory_bytes": 128 * 1024 * 1024},
            {"max_memory_bytes": True},
            {"cpu_quota_percent": 0},
            {"max_tasks": 8},
            {"max_runtime_seconds": 0},
            {"max_runtime_seconds": float("inf")},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                OpenCodeRuntime(**kwargs)


if __name__ == "__main__":
    unittest.main()
