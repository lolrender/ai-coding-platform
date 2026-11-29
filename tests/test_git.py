from __future__ import annotations

import hashlib
import json
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ai_platform import git_service
from ai_platform.config import Config
from ai_platform.security import AppError
from tests import ServerHarness
from tests.git_helpers import TempGitRepo, gate_state_context, isolated_env


_HOST_PID_HELPER = """
import os
def _host_pid():
    try:
        with open("/proc/self/status", "r") as _status_file:
            for _line in _status_file:
                if _line.startswith("NSpid:"):
                    _parts = _line.split()
                    if len(_parts) >= 2:
                        return int(_parts[1])
    except OSError:
        pass
    return os.getpid()
"""


class BaseGitTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="git_test_data_")
        self.cfg = Config(data_dir=Path(self.temp_dir), static_dir=Path("/tmp"))
        git_service.GATE._reset_for_testing()

    def tearDown(self):
        git_service.GATE._reset_for_testing()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _safe_temp_dir(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="git_safe_", dir=str(Path.home())))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def _pid_state(self, pid: int) -> str | None:
        try:
            data = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return None
        try:
            return data.rsplit(")", 1)[1].split()[0]
        except IndexError:
            return None

    def _assert_pid_dead(self, pid: int, timeout: float = 2.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            except PermissionError as exc:
                self.fail(
                    f"PID {pid} exists but cannot be signaled; "
                    f"PermissionError is not proof of termination: {exc}"
                )
            except OSError as exc:
                self.fail(f"Could not verify that PID {pid} is dead: {exc}")
            time.sleep(0.02)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            self.fail(
                f"PID {pid} exists but cannot be signaled; "
                f"PermissionError is not proof of termination: {exc}"
            )
        except OSError as exc:
            self.fail(f"Could not verify that PID {pid} is dead: {exc}")
        state = self._pid_state(pid)
        if state == "Z":
            self.fail(f"PID {pid} still exists as a zombie after {timeout:.2f}s")
        self.fail(f"PID {pid} is still alive after {timeout:.2f}s (state {state})")


class TestPidDeathAssertion(BaseGitTest):
    def test_process_lookup_error_is_accepted(self):
        with patch("tests.test_git.os.kill", side_effect=ProcessLookupError):
            self._assert_pid_dead(999999, timeout=0.05)

    def test_permission_error_is_rejected(self):
        with patch("tests.test_git.os.kill", side_effect=PermissionError("denied")):
            with self.assertRaises(AssertionError) as ctx:
                self._assert_pid_dead(999999, timeout=0.05)
        self.assertIn("PermissionError", str(ctx.exception))

    def test_live_process_is_rejected(self):
        child = subprocess.Popen(["sleep", "10"])
        try:
            with self.assertRaises(AssertionError) as ctx:
                self._assert_pid_dead(child.pid, timeout=0.05)
            self.assertIn("still alive", str(ctx.exception))
        finally:
            child.kill()
            child.wait()

    def test_zombie_process_is_rejected(self):
        child = subprocess.Popen(["true"])
        try:
            time.sleep(0.2)
            with self.assertRaises(AssertionError) as ctx:
                self._assert_pid_dead(child.pid, timeout=0.05)
            self.assertIn("zombie", str(ctx.exception))
        finally:
            child.wait()


class TestGitSafetyGateLifecycle(BaseGitTest):
    def test_gate_initial_state_fail_closed(self):
        gate = git_service.GitSafetyGate()
        self.assertTrue(gate.is_failed())
        self.assertFalse(gate.is_verified())
        self.assertEqual(gate.reason(), "not_verified")

    def test_gate_genuine_verification_lifecycle(self):
        self.assertFalse(git_service.GATE.is_verified())
        # verify() runs real verification checks against self.cfg
        verified = git_service.GATE.verify(self.cfg)
        self.assertTrue(verified)
        self.assertTrue(git_service.GATE.is_verified())
        self.assertFalse(git_service.GATE.is_failed())
        self.assertIsNone(git_service.GATE.reason())

    def test_gate_probes_use_supervised_path(self):
        calls: list[list[str]] = []
        original = git_service._run_supervised_command

        def recording(command, *args, **kwargs):
            calls.append(list(command))
            return original(command, *args, **kwargs)

        with patch.object(git_service, "_run_supervised_command", side_effect=recording):
            self.assertTrue(git_service.GATE.verify(self.cfg))
        self.assertTrue(any("--version" in command for command in calls))
        self.assertTrue(any("init" in command for command in calls))
        self.assertTrue(any("commit" in command for command in calls))
        self.assertTrue(any(str(command[0]).endswith("spawn_child.sh") for command in calls))

    def test_gate_does_not_use_direct_subprocess_run(self):
        with patch(
            "ai_platform.git_service.subprocess.run",
            side_effect=AssertionError("direct subprocess.run is not allowed"),
        ):
            self.assertTrue(git_service.GATE.verify(self.cfg))

    def test_gate_fails_when_supervised_probe_cleanup_fails(self):
        failed = git_service._SupervisionResult(
            stdout=b"git version 2.0",
            stderr=b"",
            returncode=0,
            truncated=False,
            timed_out=False,
            cleanup_ok=False,
            reason="cleanup_failed",
        )
        with patch.object(git_service, "_run_supervised_command", return_value=failed):
            self.assertFalse(git_service.GATE.verify(self.cfg))
        self.assertTrue(git_service.GATE.is_failed())

    def test_failed_verification_is_permanent(self):
        # Verification fails when git executable is not available
        runner = git_service.GitRunner(self.cfg)
        runner.git = "/nonexistent/path/to/git"
        verified = git_service.GATE.verify(self.cfg, runner=runner)
        self.assertFalse(verified)
        self.assertTrue(git_service.GATE.is_failed())
        self.assertFalse(git_service.GATE.is_verified())
        self.assertEqual(git_service.GATE.reason(), "git_not_installed")

        # Once failed, subsequent verify() calls immediately return False without retrying
        runner.git = shutil.which("git")
        self.assertFalse(git_service.GATE.verify(self.cfg, runner=runner))
        self.assertTrue(git_service.GATE.is_failed())

    def test_gate_fail_closed_raises_503(self):
        git_service.GATE.fail("permanent_test_failure")
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                with self.assertRaises(AppError) as ctx:
                    git_service.classify_repo(runner, repo.project)
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "git_unavailable")

                with self.assertRaises(AppError) as ctx2:
                    runner.run(repo.project, ["rev-parse", "--is-inside-work-tree"])
                self.assertEqual(ctx2.exception.status, 503)
                self.assertEqual(ctx2.exception.code, "git_unavailable")


class TestGitEnvironmentIsolation(BaseGitTest):
    def test_env_dirs_created_with_restrictive_permissions(self):
        home, xdg, tmp = git_service._ensure_git_env_dirs(self.cfg)
        self.assertTrue(home.is_dir())
        self.assertTrue(xdg.is_dir())
        self.assertTrue(tmp.is_dir())

        # Check permissions: 0o700 (rwx------)
        home_mode = home.stat().st_mode & 0o777
        xdg_mode = xdg.stat().st_mode & 0o777
        tmp_mode = tmp.stat().st_mode & 0o777
        self.assertEqual(home_mode, 0o700)
        self.assertEqual(xdg_mode, 0o700)
        self.assertEqual(tmp_mode, 0o700)

    def test_build_env_isolation(self):
        env = git_service._build_env(self.cfg)
        self.assertEqual(env["HOME"], str(Path(self.cfg.data_dir) / "git_env" / "home"))
        self.assertEqual(env["XDG_CONFIG_HOME"], str(Path(self.cfg.data_dir) / "git_env" / "xdg"))
        self.assertEqual(env["TMPDIR"], str(Path(self.cfg.data_dir) / "tmp"))
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(env["GIT_CONFIG_SYSTEM"], "/dev/null")
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_PAGER"], "cat")
        self.assertEqual(env["PAGER"], "cat")
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertEqual(env["GIT_ATTR_NOSYSTEM"], "1")

        # Ensure no forbidden GIT_* or SSH_* variables are present
        forbidden_keys = [
            "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
            "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS", "GIT_SSH_COMMAND", "GIT_PROXY_COMMAND",
            "GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
        ]
        for k in forbidden_keys:
            self.assertNotIn(k, env)


class TestGitRunnerSyntheticIdentity(BaseGitTest):
    def test_commit_tree_uses_fixed_synthetic_identity_and_timestamp(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                with tempfile.TemporaryFile() as tree_input:
                    tree_input.seek(0)
                    tree_result = runner.run(repo.project, ["mktree", "-z"], stdin_fd=tree_input.fileno())
                self.assertEqual(tree_result.returncode, 0, tree_result.stderr.decode("utf-8", "replace"))
                timestamp = 1_700_000_000
                result = runner.run(
                    repo.project,
                    ["commit-tree", tree_result.stdout.strip().decode("ascii"), "-m", "synthetic checkpoint"],
                    commit_timestamp=timestamp,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                commit = runner.run(repo.project, ["cat-file", "-p", result.stdout.strip().decode("ascii")])
                decoded = commit.stdout.decode("utf-8")
                self.assertIn("author AI Coding Platform <noreply@localhost> 1700000000 +0000", decoded)
                self.assertIn("committer AI Coding Platform <noreply@localhost> 1700000000 +0000", decoded)

    def test_commit_timestamp_rejects_invalid_values(self):
        runner = git_service.GitRunner(self.cfg)
        for timestamp in (True, -1, 253402300800, "1700000000"):
            with self.subTest(timestamp=timestamp):
                with self.assertRaises(AppError) as ctx:
                    runner.run(Path(self.temp_dir), ["version"], commit_timestamp=timestamp)
                self.assertEqual(ctx.exception.code, "invalid_git_timestamp")


class TestGitRunnerStdin(BaseGitTest):
    def test_hash_object_consumes_supervised_stdin_as_raw_bytes(self):
        runner = git_service.GitRunner(self.cfg)
        payload = b"\x00raw\xffbytes\r\nwith\nnewlines"
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                with tempfile.TemporaryFile() as source:
                    source.write(payload)
                    source.flush()
                    source.seek(0)
                    result = runner.run(
                        repo.project,
                        ["hash-object", "-w", "--stdin", "--no-filters"],
                        stdin_fd=source.fileno(),
                    )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                object_id = result.stdout.strip().decode("ascii")
                expected = hashlib.sha1(
                    b"blob " + str(len(payload)).encode("ascii") + b"\x00" + payload
                ).hexdigest()
                self.assertEqual(object_id, expected)
                readback = runner.run(repo.project, ["cat-file", "blob", object_id])
                self.assertEqual(readback.returncode, 0)
                self.assertEqual(readback.stdout, payload)

    def test_hash_object_stdin_does_not_run_configured_clean_filter(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env() as env:
            with TempGitRepo() as repo:
                repo.init()
                marker = Path(env["HOME"]) / "clean-filter-marker"
                script = Path(env["HOME"]) / "clean-filter.sh"
                script.write_text(
                    "#!/bin/sh\ntouch " + str(marker) + "\ncat\n",
                    encoding="utf-8",
                )
                os.chmod(script, 0o700)
                subprocess.check_call(
                    ["git", "-C", str(repo.project), "config", "filter.bad.clean", str(script)],
                    env=os.environ,
                )
                (repo.project / ".gitattributes").write_text("*.bin filter=bad\n", encoding="utf-8")
                payload = b"unfiltered\x00payload"
                positive = subprocess.run(
                    [
                        "git", "-C", str(repo.project),
                        "hash-object", "--stdin", "--path=payload.bin",
                    ],
                    input=payload,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=os.environ,
                    check=True,
                )
                self.assertTrue(marker.exists(), "positive control must execute the configured clean filter")
                marker.unlink()
                with tempfile.TemporaryFile() as source:
                    source.write(payload)
                    source.flush()
                    source.seek(0)
                    result = runner.run(
                        repo.project,
                        ["hash-object", "-w", "--stdin", "--no-filters"],
                        stdin_fd=source.fileno(),
                    )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
                self.assertFalse(marker.exists(), "supervised raw object creation must bypass clean filters")
                object_id = result.stdout.strip().decode("ascii")
                readback = runner.run(repo.project, ["cat-file", "blob", object_id])
                self.assertEqual(readback.stdout, payload)

    def test_stdin_rejects_path_only_descriptors(self):
        path_flag = getattr(os, "O_PATH", None)
        if path_flag is None:
            self.skipTest("O_PATH is Linux-specific")
        file_path = Path(self.temp_dir) / "path-only-input"
        file_path.write_bytes(b"payload")
        fd = os.open(file_path, path_flag)
        try:
            with self.assertRaises(AppError) as ctx:
                git_service.GitRunner(self.cfg).run(
                    Path(self.temp_dir),
                    ["hash-object", "--stdin"],
                    stdin_fd=fd,
                )
            self.assertEqual(ctx.exception.code, "invalid_git_input")
        finally:
            os.close(fd)

    def test_stdin_rejects_pipe_descriptors(self):
        runner = git_service.GitRunner(self.cfg)
        read_fd, write_fd = os.pipe()
        try:
            with self.assertRaises(AppError) as ctx:
                runner.run(Path(self.temp_dir), ["hash-object", "--stdin"], stdin_fd=read_fd)
            self.assertEqual(ctx.exception.code, "invalid_git_input")
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_stdin_rejects_nonzero_offset(self):
        runner = git_service.GitRunner(self.cfg)
        with tempfile.TemporaryFile() as source:
            source.write(b"payload")
            source.flush()
            with self.assertRaises(AppError) as ctx:
                runner.run(Path(self.temp_dir), ["hash-object", "--stdin"], stdin_fd=source.fileno())
        self.assertEqual(ctx.exception.code, "invalid_git_input")

    def test_stdin_detects_mutation_while_git_is_running(self):
        runner = git_service.GitRunner(self.cfg)
        git_service.GATE._set_verified_for_testing(runner)
        with tempfile.TemporaryFile() as source:
            source.write(b"original")
            source.flush()
            source.seek(0)

            def mutate_input(*args, **kwargs):
                source.seek(0, os.SEEK_END)
                source.write(b"-changed")
                source.flush()
                return git_service._SupervisionResult(
                    stdout=b"",
                    stderr=b"",
                    returncode=0,
                    truncated=False,
                    timed_out=False,
                    cleanup_ok=True,
                    reason=None,
                )

            with patch("ai_platform.git_service._run_supervised_command", side_effect=mutate_input):
                with self.assertRaises(AppError) as ctx:
                    runner.run(
                        Path(self.temp_dir),
                        ["hash-object", "--stdin"],
                        stdin_fd=source.fileno(),
                    )
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "git_input_changed")
            self.assertEqual(os.lseek(source.fileno(), 0, os.SEEK_CUR), 0)

    def test_stdin_revalidates_unchanged_input_after_supervisor_failure(self):
        runner = git_service.GitRunner(self.cfg)
        git_service.GATE._set_verified_for_testing(runner)
        with tempfile.TemporaryFile() as source:
            source.write(b"stable")
            source.flush()
            source.seek(0)

            def fail_without_mutation(*args, **kwargs):
                raise git_service._SupervisionError("synthetic_failure")

            with patch("ai_platform.git_service._run_supervised_command", side_effect=fail_without_mutation):
                with self.assertRaises(AppError) as ctx:
                    runner.run(
                        Path(self.temp_dir),
                        ["hash-object", "--stdin", "--no-filters"],
                        stdin_fd=source.fileno(),
                    )

            self.assertEqual(ctx.exception.status, 503)
            self.assertEqual(ctx.exception.code, "git_unavailable")
            self.assertEqual(os.lseek(source.fileno(), 0, os.SEEK_CUR), 0)

    def test_stdin_mutation_is_reported_when_supervisor_fails(self):
        runner = git_service.GitRunner(self.cfg)
        git_service.GATE._set_verified_for_testing(runner)
        with tempfile.TemporaryFile() as source:
            source.write(b"original")
            source.flush()
            source.seek(0)

            def mutate_and_fail(*args, **kwargs):
                source.seek(0, os.SEEK_END)
                source.write(b"-changed")
                source.flush()
                raise git_service._SupervisionError("synthetic_failure")

            with patch("ai_platform.git_service._run_supervised_command", side_effect=mutate_and_fail):
                with self.assertRaises(AppError) as ctx:
                    runner.run(
                        Path(self.temp_dir),
                        ["hash-object", "--stdin", "--no-filters"],
                        stdin_fd=source.fileno(),
                    )

            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(ctx.exception.code, "git_input_changed")
            self.assertEqual(os.lseek(source.fileno(), 0, os.SEEK_CUR), 0)

    def test_stdin_enforces_input_size_limit(self):
        small_config = replace(self.cfg, max_git_input_bytes=2)
        runner = git_service.GitRunner(small_config)
        with tempfile.TemporaryFile() as source:
            source.write(b"too large")
            source.flush()
            source.seek(0)
            with self.assertRaises(AppError) as ctx:
                runner.run(Path(self.temp_dir), ["hash-object", "--stdin"], stdin_fd=source.fileno())
        self.assertEqual(ctx.exception.status, 413)
        self.assertEqual(ctx.exception.code, "git_input_too_large")


class TestGitConfigScanStrict(BaseGitTest):
    def test_prohibited_keys_rejected(self):
        prohibited_cases = [
            ("include.path", "/etc/gitconfig"),
            ("includeIf.gitdir:/tmp/.path", "/etc/gitconfig"),
            ("INCLUDEIF.hasconfig:remote.*.url.PATH", "/path"),
            ("core.worktree", "/tmp"),
            ("core.fsmonitor", "/bin/my-fsmonitor"),
            ("core.fsmonitor", "true"),
            ("core.hooksPath", "/home/user/hooks"),
            ("core.attributesFile", "/custom/attributes"),
            ("diff.external", "/usr/bin/extdiff"),
            ("diff.custom.command", "custom-diff-tool"),
            ("diff.tool.textconv", "cat"),
            ("filter.lfs.clean", "git-lfs clean"),
            ("filter.lfs.smudge", "git-lfs smudge"),
            ("filter.lfs.process", "git-lfs filter-process"),
            ("core.sshCommand", "ssh -i id_rsa"),
            ("credential.helper", "store"),
            ("credential.https://example.com.helper", "cache"),
            ("gpg.program", "gpg2"),
            ("CORE.HOOKSPATH", "/tmp/bad"),
            ("Diff.Custom.Command", "/bin/cmd"),
        ]
        for key, val in prohibited_cases:
            payload = f"{key}\n{val}\x00".encode("utf-8")
            safe, reason = git_service.scan_git_config_output(payload, False, 256 * 1024, 2000)
            self.assertFalse(safe, f"Expected {key} to be rejected")
            self.assertEqual(reason, "unsafe_repository_configuration")

    def test_allowed_and_harmless_keys_accepted(self):
        allowed_cases = [
            ("core.bare", "false"),
            ("core.filemode", "true"),
            ("core.repositoryformatversion", "0"),
            ("core.fsmonitor", "false"),
            ("core.fsmonitor", ""),
            ("core.hooksPath", "/dev/null"),
            ("core.hooksPath", ""),
            ("core.attributesFile", "/dev/null"),
            ("core.attributesFile", ""),
            ("diff.algorithm", "histogram"),
            ("diff.renames", "true"),
            ("diff.color", "auto"),
            ("remote.origin.url", "https://github.com/filter.io/repo"),
            ("user.name", "Test User /dev/null"),
            ("user.email", "test@example.com"),
        ]
        records = [f"{k}\n{v}".encode("utf-8") for k, v in allowed_cases]
        payload = b"\x00".join(records) + b"\x00"
        safe, reason = git_service.scan_git_config_output(payload, False, 256 * 1024, 2000)
        self.assertTrue(safe, f"Expected safe config, got reason: {reason}")
        self.assertIsNone(reason)

    def test_truncated_output_rejected(self):
        safe, reason = git_service.scan_git_config_output(b"core.bare\nfalse\x00", True, 256 * 1024, 2000)
        self.assertFalse(safe)
        self.assertEqual(reason, "unsafe_repository_configuration")

    def test_oversized_output_rejected(self):
        safe, reason = git_service.scan_git_config_output(b"a" * 100, False, 50, 2000)
        self.assertFalse(safe)
        self.assertEqual(reason, "unsafe_repository_configuration")

    def test_max_entries_exceeded_rejected(self):
        records = [f"key{i}\nval{i}".encode("utf-8") for i in range(10)]
        payload = b"\x00".join(records) + b"\x00"
        safe, reason = git_service.scan_git_config_output(payload, False, 256 * 1024, 5)
        self.assertFalse(safe)
        self.assertEqual(reason, "unsafe_repository_configuration")

    def test_non_utf8_rejected(self):
        payload = b"key\n\xff\xfe\x00"
        safe, reason = git_service.scan_git_config_output(payload, False, 256 * 1024, 2000)
        self.assertFalse(safe)
        self.assertEqual(reason, "unsafe_repository_configuration")

    def test_worktree_config_extension_rejected(self):
        for value in ("true", "1", "yes", "on", "TRUE"):
            safe, reason = git_service.scan_git_config_output(
                f"extensions.worktreeConfig\n{value}\x00".encode(),
                False,
                256 * 1024,
                2000,
            )
            self.assertFalse(safe, value)
            self.assertEqual(reason, "unsafe_repository_configuration")

    def test_false_like_worktree_config_extension_allowed(self):
        for value in ("", "false", "0", "no", "off"):
            safe, reason = git_service.scan_git_config_output(
                f"extensions.worktreeConfig\n{value}\x00".encode(),
                False,
                256 * 1024,
                2000,
            )
            self.assertTrue(safe, value)
            self.assertIsNone(reason)


class TestGitRequiredFlags(BaseGitTest):
    def test_log_and_diff_commands_include_neutralization_flags(self):
        runner = git_service.GitRunner(self.cfg)
        captured_cmds = []
        original_run = runner.run

        def intercept_run(cwd, args, **kwargs):
            captured_cmds.append(list(args))
            return original_run(cwd, args, **kwargs)

        runner.run = intercept_run
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                repo.commit_file("a.txt", "line1\n")
                git_service.get_log(runner, repo.project, self.cfg, limit=5)
                git_service.get_diff(runner, repo.project, self.cfg, mode="worktree")

        log_cmds = [cmd for cmd in captured_cmds if cmd and cmd[0] == "log"]
        self.assertTrue(len(log_cmds) > 0)
        for cmd in log_cmds:
            self.assertIn("--no-show-signature", cmd)
            self.assertIn("--no-use-mailmap", cmd)
            self.assertIn("--no-color", cmd)

        diff_numstat_cmds = [cmd for cmd in captured_cmds if len(cmd) > 1 and cmd[0] == "diff" and "--numstat" in cmd]
        self.assertTrue(len(diff_numstat_cmds) > 0)
        for cmd in diff_numstat_cmds:
            self.assertIn("--no-color", cmd)


class TestGitStatusParser(BaseGitTest):
    def test_porcelain_v2_preserves_paths_statuses_renames_and_branch_counts(self):
        output = b"".join((
            b"# branch.oid 0123456789abcdef0123456789abcdef01234567\x00",
            b"# branch.head main\x00",
            b"# branch.upstream origin/main\x00",
            b"# branch.ab +2 -3\x00",
            b"1 .M N... 100644 100644 100644 aaaa bbbb modified file.txt\x00",
            b"? untracked file.txt\x00",
            b"2 R. N... 100644 100644 100644 aaaa bbbb R100 renamed file.txt\x00",
            b"old name.txt\x00",
            b"u UU N... 100644 100644 100644 100644 aaaa bbbb cccc conflict file.txt\x00",
        ))

        parsed = git_service._parse_status_porcelain_v2(output)

        self.assertEqual(parsed["branch"], "main")
        self.assertEqual(parsed["head"], "0123456789abcdef0123456789abcdef01234567")
        self.assertEqual(parsed["upstream"], "origin/main")
        self.assertEqual((parsed["ahead"], parsed["behind"]), (2, 3))
        self.assertFalse(parsed["detached"])
        self.assertEqual(parsed["unsupported_path_count"], 0)
        self.assertEqual(
            parsed["entries"],
            [
                {
                    "path": "modified file.txt",
                    "orig_path": None,
                    "index_status": ".",
                    "worktree_status": "M",
                    "untracked": False,
                    "unmerged": False,
                    "submodule": False,
                },
                {
                    "path": "untracked file.txt",
                    "orig_path": None,
                    "index_status": "?",
                    "worktree_status": "?",
                    "untracked": True,
                    "unmerged": False,
                    "submodule": False,
                },
                {
                    "path": "renamed file.txt",
                    "orig_path": "old name.txt",
                    "index_status": "R",
                    "worktree_status": ".",
                    "untracked": False,
                    "unmerged": False,
                    "submodule": False,
                },
                {
                    "path": "conflict file.txt",
                    "orig_path": None,
                    "index_status": "U",
                    "worktree_status": "U",
                    "untracked": False,
                    "unmerged": True,
                    "submodule": False,
                },
            ],
        )

    def test_porcelain_v2_reports_undecodable_paths_as_unsupported(self):
        parsed = git_service._parse_status_porcelain_v2(
            b"? invalid\xffname\x00? valid name.txt\x00"
        )
        self.assertEqual(parsed["unsupported_path_count"], 1)
        self.assertEqual(len(parsed["entries"]), 1)
        self.assertEqual(parsed["entries"][0]["path"], "valid name.txt")

    def test_porcelain_v2_ignores_unknown_optional_headers(self):
        parsed = git_service._parse_status_porcelain_v2(
            b"# branch.head main\x00"
            b"# stash 2\x00"
            b"? file.txt\x00"
        )
        self.assertEqual(parsed["unsupported_path_count"], 0)
        self.assertEqual([entry["path"] for entry in parsed["entries"]], ["file.txt"])

    def test_porcelain_v2_recognizes_detached_head_and_submodule_state(self):
        parsed = git_service._parse_status_porcelain_v2(
            b"# branch.head (detached)\x00"
            b"1 .M S.. 160000 160000 160000 aaaa bbbb module\x00"
        )
        self.assertTrue(parsed["detached"])
        self.assertEqual(parsed["entries"][0]["path"], "module")
        self.assertTrue(parsed["entries"][0]["submodule"])


class TestGitBasic(BaseGitTest):
    def test_git_not_installed_path(self):
        runner = git_service.GitRunner(self.cfg)
        runner.git = None
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                res = git_service.classify_repo(runner, repo.project)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "git_not_installed")

    def test_log_unborn(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                res = git_service.get_log(runner, repo.project, self.cfg, limit=10)
                self.assertEqual(res.get("available"), True)
                self.assertEqual(res.get("unborn"), True)

    def test_diff_modes(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                repo.commit_file("a.txt", "hello\n")
                res = git_service.get_diff(runner, repo.project, self.cfg, mode="worktree")
                self.assertTrue(res.get("available"))
                self.assertEqual(res.get("mode"), "worktree")


    def test_status_preserves_git_timeout_error_code(self):
        runner = git_service.GitRunner(self.cfg)
        timeout_error = AppError(500, "git_timeout", "Synthetic timeout.")

        with patch(
            "ai_platform.git_service.classify_repo",
            return_value={"available": True, "unborn": False},
        ), patch.object(runner, "run", side_effect=timeout_error):
            with self.assertRaises(AppError) as caught:
                git_service.get_status(runner, Path(self.temp_dir), self.cfg)

        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(caught.exception.code, "git_timeout")


class TestGitHttpIntegration(BaseGitTest):
    def _register(self, harness: ServerHarness, repo: TempGitRepo) -> str:
        harness.login()
        return harness.register(str(repo.project))["id"]

    def test_authenticated_status_log_diff_reach_handlers(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                repo.commit_file("a.txt", "one\n")
                repo.commit_file("a.txt", "two\n")
                (repo.project / "a.txt").write_text("three\n")
                project_id = self._register(harness, repo)

                status = harness.request("GET", f"/api/projects/{project_id}/git/status")
                self.assertEqual(status.status, 200)
                status_payload = status.json()
                self.assertTrue(status_payload["available"])
                self.assertIsInstance(status_payload["entries"], list)
                (repo.project / "untracked file.txt").write_text("new\n")
                status = harness.request("GET", f"/api/projects/{project_id}/git/status")
                self.assertEqual(status.status, 200)
                entries = {entry["path"]: entry for entry in status.json()["entries"]}
                self.assertEqual(entries["a.txt"]["index_status"], ".")
                self.assertEqual(entries["a.txt"]["worktree_status"], "M")
                self.assertTrue(entries["untracked file.txt"]["untracked"])

                log = harness.request("GET", f"/api/projects/{project_id}/git/log?limit=5")
                self.assertEqual(log.status, 200)
                log_payload = log.json()
                self.assertTrue(log_payload["available"])
                self.assertFalse(log_payload["unborn"])
                self.assertIsInstance(log_payload["entries"], list)

                diff = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/diff?mode=worktree",
                )
                self.assertEqual(diff.status, 200)
                diff_payload = diff.json()
                self.assertTrue(diff_payload["available"])
                self.assertEqual(diff_payload["mode"], "worktree")
                self.assertIsInstance(diff_payload["files"], list)
                self.assertIsInstance(diff_payload["text"], str)

    def test_worktree_config_returns_stable_unavailable(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                project_id = self._register(harness, repo)
                subprocess.check_call(
                    ["git", "-C", str(repo.project), "config", "extensions.worktreeConfig", "true"],
                    env=os.environ,
                )
                for suffix in ("status", "log?limit=5", "diff?mode=worktree"):
                    response = harness.request(
                        "GET",
                        f"/api/projects/{project_id}/git/{suffix}",
                    )
                    self.assertEqual(response.status, 200, suffix)
                    self.assertEqual(
                        response.json(),
                        {"available": False, "reason": "unsafe_repository_configuration"},
                    )

    def test_executable_change_returns_stable_503(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                project_id = self._register(harness, repo)
                runner = git_service.GitRunner(harness.config)
                self.assertTrue(git_service.GATE.verify(harness.config, runner=runner))
                with patch.object(
                    git_service, "_validate_executable_binding", return_value=False
                ):
                    for suffix in ("status", "log?limit=5", "diff?mode=worktree"):
                        response = harness.request(
                            "GET",
                            f"/api/projects/{project_id}/git/{suffix}",
                        )
                        self.assertEqual(response.status, 503, suffix)
                        self.assertEqual(
                            response.json()["error"]["code"],
                            "git_unavailable",
                        )

    def test_git_endpoints_require_authentication(self):
        with ServerHarness() as harness:
            for suffix in ("status", "log?limit=5", "diff?mode=worktree"):
                response = harness.request(
                    "GET",
                    f"/api/projects/{'0' * 32}/git/{suffix}",
                    cookie=False,
                )
                self.assertEqual(response.status, 401)
                self.assertEqual(
                    response.json()["error"]["code"],
                    "authentication_required",
                )

    def test_non_repository_returns_stable_unavailable(self):
        with ServerHarness() as harness:
            plain = Path(self.temp_dir) / "plain"
            plain.mkdir()
            harness.login()
            project_id = harness.register(str(plain))["id"]
            for suffix in ("status", "log?limit=5", "diff?mode=worktree"):
                response = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/{suffix}",
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    response.json(),
                    {"available": False, "reason": "not_repository"},
                )

    def test_unborn_repository_contract(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                project_id = self._register(harness, repo)

                status = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/status",
                )
                self.assertEqual(status.status, 200)
                status_payload = status.json()
                self.assertTrue(status_payload["available"])
                self.assertTrue(status_payload["unborn"])

                log = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/log?limit=5",
                )
                self.assertEqual(log.status, 200)
                self.assertEqual(
                    log.json(),
                    {"available": True, "unborn": True, "truncated": False, "entries": []},
                )

                staged = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/diff?mode=staged",
                )
                self.assertEqual(staged.status, 200)
                staged_payload = staged.json()
                self.assertTrue(staged_payload["available"])
                self.assertTrue(staged_payload["unborn"])
                self.assertEqual(staged_payload["files"], [])
                self.assertEqual(staged_payload["text"], "")

    def test_invalid_git_queries_return_400(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                repo.commit_file("a.txt", "one\n")
                project_id = self._register(harness, repo)

                for suffix in (
                    "log?limit=0",
                    "log?limit=not-a-number",
                    "diff?mode=bogus",
                    "diff?mode=worktree&path=../escape",
                ):
                    response = harness.request(
                        "GET",
                        f"/api/projects/{project_id}/git/{suffix}",
                    )
                    self.assertEqual(response.status, 400, suffix)

    def test_git_route_method_and_unknown_subroute(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                project_id = self._register(harness, repo)

                post = harness.request(
                    "POST",
                    f"/api/projects/{project_id}/git/status",
                )
                self.assertEqual(post.status, 405)
                self.assertEqual(post.json()["error"]["code"], "method_not_allowed")

                unknown = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/git/bogus",
                )
                self.assertEqual(unknown.status, 404)

    def test_missing_git_returns_stable_unavailable(self):
        with ServerHarness() as harness:
            with TempGitRepo() as repo:
                repo.init()
                project_id = self._register(harness, repo)

                with patch("shutil.which", return_value=None):
                    for suffix in ("status", "log?limit=5", "diff?mode=worktree"):
                        response = harness.request(
                            "GET",
                            f"/api/projects/{project_id}/git/{suffix}",
                        )
                        self.assertEqual(response.status, 200, suffix)
                        self.assertEqual(
                            response.json(),
                            {"available": False, "reason": "git_not_installed"},
                        )


class TestGitSafetyAndClassification(BaseGitTest):
    def test_gate_fail_closed_all_endpoints_503_via_http(self):
        git_service.GATE.fail("test_gate_fail_closed")
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                with self.assertRaises(AppError) as ctx:
                    git_service.classify_repo(runner, repo.project)
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(ctx.exception.code, "git_unavailable")

    def test_classification_states(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            d = Path(tempfile.mkdtemp())
            try:
                res = git_service.classify_repo(runner, d)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "not_repository")
            finally:
                shutil.rmtree(d, ignore_errors=True)

    def test_bare_repo(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            base = Path(tempfile.mkdtemp())
            bare = base / "bare.git"
            try:
                subprocess.check_call(["git", "init", "--bare", str(bare)])
                res = git_service.classify_repo(runner, bare)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "bare_repository")
            finally:
                shutil.rmtree(base, ignore_errors=True)


class TestGitWorktreeConfig(BaseGitTest):
    def test_truthy_extension_rejected_before_repository_probes(self):
        runner = git_service.GitRunner(self.cfg)
        calls: list[list[str]] = []
        original_run = runner.run

        def recording_run(cwd, args, **kwargs):
            calls.append(list(args))
            return original_run(cwd, args, **kwargs)

        runner.run = recording_run
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                subprocess.check_call(
                    ["git", "-C", str(repo.project), "config", "extensions.worktreeConfig", "true"],
                    env=os.environ,
                )
                res = git_service.classify_repo(runner, repo.project)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")
        self.assertFalse(
            any(args and args[0] in ("rev-parse", "status", "log", "diff") for args in calls)
        )

    def test_worktree_config_file_rejected_without_executing_marker(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env() as env:
            with TempGitRepo() as repo:
                repo.init()
                marker = Path(env["HOME"]) / "worktree_marker"
                script = Path(env["HOME"]) / "clean.sh"
                script.write_text("#!/bin/sh\ntouch " + str(marker) + "\ncat\n")
                os.chmod(script, 0o755)
                worktree_config = repo.project / ".git" / "config.worktree"
                worktree_config.write_text(
                    "[filter \"bad\"]\n\tclean = " + str(script) + "\n"
                )
                res = git_service.classify_repo(runner, repo.project)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")
                self.assertFalse(marker.exists())


class TestGitConfigIdentity(BaseGitTest):
    def _runner(self) -> git_service.GitRunner:
        return git_service.GitRunner(self.cfg)

    def test_symlinked_config_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                outside = repo.base / "outside_config"
                os.replace(config, outside)
                os.symlink(outside, config)
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsupported_repository_layout")

    def test_hardlinked_config_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                outside = repo.base / "outside_config"
                shutil.copyfile(config, outside)
                config.unlink()
                os.link(outside, config)
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsupported_repository_layout")

    def test_non_regular_config_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                config.unlink()
                config.mkdir()
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsupported_repository_layout")

    def test_group_writable_config_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                os.chmod(config, 0o664)
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")

    def test_other_writable_config_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                os.chmod(config, 0o646)
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")

    def test_config_identity_metadata_changes_fail_validation(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                git_dir = repo.project / ".git"
                config = git_dir / "config"
                self.assertTrue(git_service.GATE.verify(self.cfg, runner=runner))
                real_fstat = os.fstat
                fields = (
                    "st_dev",
                    "st_ino",
                    "st_mode",
                    "st_uid",
                    "st_gid",
                    "st_nlink",
                    "st_size",
                    "st_mtime_ns",
                    "st_ctime_ns",
                )
                for field in fields:
                    seen: dict[int, int] = {}

                    def fake_fstat(fd, *, field=field):
                        st = real_fstat(fd)
                        try:
                            target = os.readlink(f"/proc/self/fd/{fd}")
                        except OSError:
                            return st
                        if target != str(config):
                            return st
                        seen[fd] = seen.get(fd, 0) + 1
                        if seen[fd] == 1:
                            return st
                        values = {name: getattr(st, name) for name in fields}
                        values[field] += 1
                        return SimpleNamespace(**values)

                    with self.subTest(field=field):
                        with patch(
                            "ai_platform.git_service.os.fstat",
                            side_effect=fake_fstat,
                        ):
                            reason = git_service._validate_config_identity(
                                git_dir, runner, repo.project
                            )
                        self.assertEqual(
                            reason, "unsafe_repository_configuration"
                        )

    def test_group_writable_git_directory_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                os.chmod(repo.project / ".git", 0o775)
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")

    def test_unexpected_config_owner_rejected(self):
        runner = self._runner()
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                config = repo.project / ".git" / "config"
                real_lstat = os.lstat
                expected_uid = os.geteuid() + 1

                def fake_lstat(path):
                    st = real_lstat(path)
                    if os.fspath(path) == str(config):
                        values = list(st)
                        values[4] = expected_uid
                        return os.stat_result(values)
                    return st

                with patch("ai_platform.git_service.os.lstat", side_effect=fake_lstat):
                    res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsafe_repository_ownership")

    def test_config_change_during_scan_rejected_before_status_probes(self):
        runner = self._runner()
        calls: list[list[str]] = []
        original_run = runner.run

        def tampering_run(cwd, args, **kwargs):
            calls.append(list(args))
            result = original_run(cwd, args, **kwargs)
            if args and args[0] == "config":
                config = Path(args[args.index("--file") + 1])
                config.write_text(config.read_text() + "\n[test]\n\tvalue = changed\n")
            return result

        runner.run = tampering_run
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                res = git_service.classify_repo(runner, repo.project)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")
        self.assertFalse(any(args and args[0] in ("status", "log", "diff") for args in calls))


class TestGitParentRepositoryDiscovery(BaseGitTest):
    def test_safe_parent_repository_is_not_repository_root(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                res = git_service.classify_repo(runner, nested)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "not_repository_root")

    def test_unsafe_parent_config_rejected_before_probes(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                config = repo.project / ".git" / "config"
                config.write_text(
                    config.read_text()
                    + "\n[filter \"bad\"]\n\tclean = /bin/false\n"
                )
                calls: list[list[str]] = []
                original_run = runner.run

                def recording_run(cwd, args, **kwargs):
                    calls.append(list(args))
                    return original_run(cwd, args, **kwargs)

                runner.run = recording_run
                res = git_service.classify_repo(runner, nested)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")
                self.assertTrue(any(args and args[0] == "config" for args in calls))
                self.assertFalse(
                    any(
                        args and args[0] in ("rev-parse", "status", "log", "diff")
                        for args in calls
                    )
                )

    def test_parent_worktree_config_rejected(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                (repo.project / ".git" / "config.worktree").write_text(
                    "[filter \"bad\"]\n\tclean = /bin/false\n"
                )
                res = git_service.classify_repo(runner, nested)
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")

    def test_unvalidatable_parent_marker_returns_not_repository_root_without_probes(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                git_dir = repo.project / ".git"
                shutil.rmtree(git_dir)
                git_dir.write_text("gitdir: /somewhere\n")
                git_service.GATE.verify(self.cfg, runner=runner)
                calls: list[list[str]] = []

                def fail_if_called(cwd, args, **kwargs):
                    calls.append(list(args))
                    raise AssertionError("candidate Git probe should not run")

                runner.run = fail_if_called
                res = git_service.classify_repo(runner, nested)
                self.assertEqual(res.get("reason"), "not_repository_root")
                self.assertEqual(calls, [])

    def test_parent_marker_symlink_returns_not_repository_root_without_probes(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                git_dir = repo.project / ".git"
                real_git_dir = repo.project / "gitdir-real"
                shutil.move(str(git_dir), str(real_git_dir))
                git_dir.symlink_to(real_git_dir, target_is_directory=True)
                self.assertTrue(git_service.GATE.verify(self.cfg, runner=runner))
                calls: list[list[str]] = []

                def fail_if_called(cwd, args, **kwargs):
                    calls.append(list(args))
                    raise AssertionError("candidate Git probe should not run")

                runner.run = fail_if_called
                res = git_service.classify_repo(runner, nested)
                self.assertEqual(res.get("reason"), "not_repository_root")
                self.assertEqual(calls, [])

    def test_root_marker_takes_precedence_over_parent(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                nested = repo.project / "nested"
                nested.mkdir()
                (nested / ".git").write_text("gitdir: /somewhere\n")
                res = git_service.classify_repo(runner, nested)
                self.assertEqual(res.get("reason"), "unsupported_repository_layout")


class TestGitExecutableBinding(BaseGitTest):
    def _fake_executable(self, directory: Path, name: str = "git") -> Path:
        script = directory / name
        script.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(script, 0o755)
        return script

    def test_group_writable_parent_directory_rejected(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        script = self._fake_executable(bin_dir)
        os.chmod(bin_dir, 0o775)
        self.assertIsNone(git_service._capture_executable_binding(str(script)))

    def test_world_writable_parent_directory_rejected(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        script = self._fake_executable(bin_dir)
        os.chmod(bin_dir, 0o777)
        self.assertIsNone(git_service._capture_executable_binding(str(script)))

    def test_unexpected_directory_owner_rejected(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        script = self._fake_executable(bin_dir)
        real_lstat = os.lstat
        expected_uid = os.geteuid() + 1

        def fake_lstat(path):
            st = real_lstat(path)
            if os.fspath(path) == str(bin_dir):
                values = list(st)
                values[4] = expected_uid
                return os.stat_result(values)
            return st

        with patch("ai_platform.git_service.os.lstat", side_effect=fake_lstat):
            self.assertIsNone(git_service._capture_directory_chain(str(script)))

    def test_normal_root_owned_system_path_accepted(self):
        binding = git_service._resolve_git_binding()
        self.assertIsNotNone(binding)
        assert binding is not None
        self.assertTrue(git_service._validate_executable_binding(binding))
        for component in binding.directory_chain:
            self.assertIn(component.st_uid, (0, os.geteuid()))
            self.assertEqual(component.st_mode & 0o022, 0)

    def test_private_user_owned_executable_directory_accepted(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        binding = git_service._capture_executable_binding(str(script))
        self.assertIsNotNone(binding)
        assert binding is not None
        self.assertEqual(binding.path, str(script.resolve()))
        self.assertTrue(git_service._validate_executable_binding(binding))

    def test_identity_metadata_changes_fail_validation(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        binding = git_service._capture_executable_binding(str(script))
        self.assertIsNotNone(binding)
        assert binding is not None
        fields = (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_uid",
            "st_gid",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        for field in fields:
            changed = replace(
                binding.executable,
                **{field: getattr(binding.executable, field) + 1},
            )
            with self.subTest(target="executable", field=field):
                self.assertFalse(
                    git_service._validate_executable_binding(
                        replace(binding, executable=changed)
                    )
                )
        for index, component in enumerate(binding.directory_chain):
            for field in fields:
                changed_component = replace(
                    component,
                    **{field: getattr(component, field) + 1},
                )
                chain = list(binding.directory_chain)
                chain[index] = changed_component
                with self.subTest(target="directory", index=index, field=field):
                    self.assertFalse(
                        git_service._validate_executable_binding(
                            replace(binding, directory_chain=tuple(chain))
                        )
                    )

    def test_invalid_executable_candidates_rejected(self):
        self.assertIsNone(git_service._capture_executable_binding("git"))
        self.assertIsNone(git_service._capture_executable_binding("/nonexistent/path/to/git"))
        root = self._safe_temp_dir()
        directory = root / "directory"
        directory.mkdir()
        self.assertIsNone(git_service._capture_executable_binding(str(directory)))
        non_executable = root / "non_executable"
        non_executable.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(non_executable, 0o644)
        self.assertIsNone(git_service._capture_executable_binding(str(non_executable)))
        writable = root / "writable"
        writable.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(writable, 0o775)
        self.assertIsNone(git_service._capture_executable_binding(str(writable)))

    def test_parent_timestamp_change_after_verification_fails_closed(self):
        runner = git_service.GitRunner(self.cfg)
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        self.assertTrue(runner._set_executable_for_testing(str(script)))
        git_service.GATE._set_verified_for_testing(runner)
        current = bin_dir.stat()
        os.utime(bin_dir, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000_000))
        with self.assertRaises(AppError) as ctx:
            runner.run(root, [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(git_service.GATE.reason(), "git_executable_changed")

    def test_gate_without_runner_binds_later_runner(self):
        self.assertTrue(git_service.GATE.verify(self.cfg))
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        runner = git_service.GitRunner(self.cfg)
        self.assertTrue(runner._set_executable_for_testing(str(script)))
        with self.assertRaises(AppError) as ctx:
            runner.run(root, [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(git_service.GATE.reason(), "git_executable_changed")

    def test_sticky_world_writable_tmp_is_not_exempt(self):
        root = Path(tempfile.mkdtemp(prefix="git_tmp_chain_"))
        try:
            script = self._fake_executable(root)
            self.assertIsNone(git_service._capture_executable_binding(str(script)))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_symlink_spelling_is_resolved_to_canonical_chain(self):
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        script = self._fake_executable(bin_dir)
        link_root = Path(tempfile.mkdtemp(prefix="git_link_"))
        try:
            linked_script = link_root / "git"
            os.symlink(script, linked_script)
            binding = git_service._capture_executable_binding(str(linked_script))
            self.assertIsNotNone(binding)
            assert binding is not None
            self.assertEqual(binding.path, str(script.resolve()))
            linked_script.unlink()
            self.assertTrue(git_service._validate_executable_binding(binding))
        finally:
            shutil.rmtree(link_root, ignore_errors=True)

    def test_parent_chain_change_after_verification_fails_closed(self):
        runner = git_service.GitRunner(self.cfg)
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        self.assertTrue(runner._set_executable_for_testing(str(script)))
        git_service.GATE._set_verified_for_testing(runner)
        os.chmod(bin_dir, 0o775)
        with self.assertRaises(AppError) as ctx:
            runner.run(root, [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "git_unavailable")
        self.assertTrue(git_service.GATE.is_failed())
        self.assertEqual(git_service.GATE.reason(), "git_executable_changed")

    def test_executable_change_after_verification_fails_closed(self):
        runner = git_service.GitRunner(self.cfg)
        root = self._safe_temp_dir()
        bin_dir = root / "bin"
        bin_dir.mkdir(mode=0o755)
        script = self._fake_executable(bin_dir)
        self.assertTrue(runner._set_executable_for_testing(str(script)))
        git_service.GATE._set_verified_for_testing(runner)
        script.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(AppError) as ctx:
            runner.run(root, [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertTrue(git_service.GATE.is_failed())

    def test_gate_and_runner_reject_different_paths(self):
        root = self._safe_temp_dir()
        first_dir = root / "first"
        second_dir = root / "second"
        first_dir.mkdir(mode=0o755)
        second_dir.mkdir(mode=0o755)
        first = self._fake_executable(first_dir)
        second = self._fake_executable(second_dir)
        runner = git_service.GitRunner(self.cfg)
        self.assertTrue(runner._set_executable_for_testing(str(first)))
        git_service.GATE._set_verified_for_testing(runner)
        self.assertTrue(runner._set_executable_for_testing(str(second)))
        with self.assertRaises(AppError) as ctx:
            runner.run(root, [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(git_service.GATE.reason(), "git_executable_changed")


class TestGitMarkers(BaseGitTest):
    def _install_marker_hook(self, repo: TempGitRepo, marker: Path) -> None:
        hooks = repo.project / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        pre = hooks / "pre-commit"
        pre.write_text("#!/bin/sh\ntouch " + str(marker) + "\nexit 0\n")
        os.chmod(pre, 0o755)

    def test_marker_hooks_noexec(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env() as env:
            with TempGitRepo() as repo:
                repo.init()
                marker = Path(env["HOME"]) / "hook_marker"
                self._install_marker_hook(repo, marker)

                subprocess.check_call(
                    ["git", "-C", str(repo.project), "commit", "--allow-empty", "-m", "positive"],
                    env=os.environ,
                )
                self.assertTrue(marker.exists(), "positive control should execute the hook")

                marker.unlink()
                res = runner.run(
                    repo.project,
                    ["commit", "--allow-empty", "-m", "safety-probe"],
                    timeout=10.0,
                )
                self.assertEqual(res.returncode, 0)
                self.assertFalse(marker.exists(), "safety flags should neutralize the hook")

    def test_gate_commit_hook_detects_execution(self):
        weakened = list(git_service.GIT_SAFETY_C)
        index = weakened.index("core.hooksPath=/dev/null")
        del weakened[index - 1:index + 1]
        with patch.object(git_service, "GIT_SAFETY_C", weakened):
            self.assertFalse(git_service.GATE.verify(self.cfg))
        self.assertTrue(git_service.GATE.is_failed())
        self.assertEqual(git_service.GATE.reason(), "hook_neutralization_failed")

    def test_marker_filter_noexec(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env() as env:
            with TempGitRepo() as repo:
                repo.init()
                marker = Path(env["HOME"]) / "filter_marker"
                script = Path(env["HOME"]) / "clean.sh"
                script.write_text("#!/bin/sh\ntouch " + str(marker) + "\ncat\n")
                os.chmod(script, 0o755)

                subprocess.check_call(["git", "-C", str(repo.project), "config", "filter.bad.clean", str(script)], env=os.environ)
                subprocess.check_call(["git", "-C", str(repo.project), "config", "filter.bad.smudge", str(script)], env=os.environ)
                (repo.project / ".gitattributes").write_text("*.bin filter=bad\n")
                (repo.project / "a.bin").write_bytes(b"abc")
                subprocess.check_call(["git", "-C", str(repo.project), "add", "a.bin", ".gitattributes"], env=os.environ)
                if marker.exists():
                    marker.unlink()

                res = git_service.classify_repo(runner, repo.project)
                self.assertFalse(res.get("available"))
                self.assertEqual(res.get("reason"), "unsafe_repository_configuration")
                self.assertFalse(marker.exists(), "filter should not execute during repository inspection")


class TestGitProcessManagementAndCleanup(BaseGitTest):
    def setUp(self):
        super().setUp()
        self.safe_dir = Path(tempfile.mkdtemp(prefix="git_safe_", dir=str(Path.home())))
        self.addCleanup(shutil.rmtree, self.safe_dir, ignore_errors=True)
        self.runner = git_service.GitRunner(self.cfg)
        git_service.GATE.verify(self.cfg, runner=self.runner)

    def _use_git(self, path: str) -> None:
        self.assertTrue(self.runner._set_executable_for_testing(path))
        git_service.GATE._set_verified_for_testing(self.runner)

    def _create_helper_script(self, code: str) -> Path:
        script = Path(tempfile.mktemp(suffix=".py", dir=self.safe_dir))
        script.write_text("#!/usr/bin/env python3\n" + _HOST_PID_HELPER + code)
        os.chmod(script, 0o755)
        return script

    def _child_code(self, code: str) -> str:
        return _HOST_PID_HELPER + code

    def _wait_for_file(self, path: Path, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if path.exists():
                return
            time.sleep(0.02)
        self.fail(f"Timed out waiting for {path}")

    def _wait_pidfd_exited(self, fd: int, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if git_service._pidfd_exited(fd):
                return True
            time.sleep(0.02)
        return False

    def _spawn_supervisor(
        self,
        script: Path,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> tuple[subprocess.Popen, socket.socket, int]:
        cwd = cwd or Path(self.temp_dir)
        status_r, status_w = os.pipe()
        os.set_blocking(status_r, False)
        control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        payload = json.dumps(
            {
                "cmd": [str(script)],
                "cwd": str(cwd),
                "timeout": timeout,
                "status_fd": status_w,
                "control_fd": child.fileno(),
                "app_pid": os.getpid(),
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", git_service._SUPERVISOR_BOOTSTRAP, payload],
            cwd=str(cwd),
            env=git_service._build_env(self.cfg),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(status_w, child.fileno()),
            start_new_session=True,
        )
        os.close(status_w)
        child.close()
        return proc, control, status_r

    def _receive_ready(self, control: socket.socket) -> int:
        data, fds = git_service._control_recv_with_fd(control, 5.0)
        self.assertEqual(data, b"ready")
        self.assertEqual(len(fds), 1)
        return fds[0]

    def test_direct_child_termination(self):
        pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
import os, time
with open({repr(str(pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        self._use_git(str(script))
        with self.assertRaises(AppError) as ctx:
            self.runner.run(Path(self.temp_dir), [], timeout=0.2)
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "git_timeout")

        pid = int(pid_file.read_text().strip())
        self._assert_pid_dead(pid)

    def test_grandchild_termination(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        grandchild_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        grandchild_code = self._child_code(f"""import os, time
with open({repr(str(grandchild_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
p = subprocess.Popen([sys.executable, "-c", {repr(grandchild_code)}])
time.sleep(60)
""")
        self._use_git(str(script))
        with self.assertRaises(AppError) as ctx:
            self.runner.run(Path(self.temp_dir), [], timeout=0.2)
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "git_timeout")

        leader_pid = int(leader_pid_file.read_text().strip())
        grandchild_pid = int(grandchild_pid_file.read_text().strip())
        self._assert_pid_dead(leader_pid)
        self._assert_pid_dead(grandchild_pid)

    def test_cleanup_when_direct_child_exits_before_descendant(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        grandchild_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        grandchild_code = self._child_code(f"""import os, time
with open({repr(str(grandchild_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
p = subprocess.Popen([sys.executable, "-c", {repr(grandchild_code)}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not os.path.exists({repr(str(grandchild_pid_file))}):
    time.sleep(0.01)
sys.exit(0)
""")
        self._use_git(str(script))
        res = self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        self.assertEqual(res.returncode, 0)

        leader_pid = int(leader_pid_file.read_text().strip())
        grandchild_pid = int(grandchild_pid_file.read_text().strip())
        self._assert_pid_dead(leader_pid)
        self._assert_pid_dead(grandchild_pid)

    def test_double_forked_descendant_terminated_after_leader_exit(self):
        double_fork_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
import os, sys, time
if os.fork() == 0:
    if os.fork() == 0:
        with open({repr(str(double_fork_pid_file))}, "w") as f:
            f.write(str(_host_pid()))
        time.sleep(60)
    os._exit(0)
while not os.path.exists({repr(str(double_fork_pid_file))}):
    time.sleep(0.01)
sys.exit(0)
""")
        self._use_git(str(script))
        res = self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        self.assertEqual(res.returncode, 0)
        self._assert_pid_dead(int(double_fork_pid_file.read_text().strip()))

    def test_escaped_session_descendant_terminated_on_timeout(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_code = self._child_code(f"""import os, time
with open({repr(str(escaped_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
subprocess.Popen([sys.executable, "-c", {repr(escaped_code)}], start_new_session=True)
while not os.path.exists({repr(str(escaped_pid_file))}):
    time.sleep(0.01)
time.sleep(60)
""")
        self._use_git(str(script))
        start = time.time()
        with self.assertRaises(AppError) as ctx:
            self.runner.run(Path(self.temp_dir), [], timeout=0.3)
        elapsed = time.time() - start
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "git_timeout")
        self.assertLess(elapsed, 3.0)

        self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        self._assert_pid_dead(int(escaped_pid_file.read_text().strip()))

    def test_setpgid_descendant_terminated_on_timeout(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        setpgid_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        setpgid_code = self._child_code(f"""import os, time
with open({repr(str(setpgid_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
subprocess.Popen([sys.executable, "-c", {repr(setpgid_code)}], process_group=0)
while not os.path.exists({repr(str(setpgid_pid_file))}):
    time.sleep(0.01)
time.sleep(60)
""")
        self._use_git(str(script))
        with self.assertRaises(AppError) as ctx:
            self.runner.run(Path(self.temp_dir), [], timeout=0.3)
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "git_timeout")

        self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        self._assert_pid_dead(int(setpgid_pid_file.read_text().strip()))

    def test_escaped_descendant_terminated_after_leader_exit_with_pipes(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_code = self._child_code(f"""import os, time
with open({repr(str(escaped_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
subprocess.Popen([sys.executable, "-c", {repr(escaped_code)}], start_new_session=True)
while not os.path.exists({repr(str(escaped_pid_file))}):
    time.sleep(0.01)
sys.exit(0)
""")
        self._use_git(str(script))
        start = time.time()
        res = self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        elapsed = time.time() - start
        self.assertEqual(res.returncode, 0)
        self.assertLess(elapsed, 3.0, "descendant holding stdout/stderr caused a false timeout")

        self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        self._assert_pid_dead(int(escaped_pid_file.read_text().strip()))

    def test_timeout_behavior(self):
        script = self._create_helper_script("""
import time
time.sleep(60)
""")
        self._use_git(str(script))
        start = time.time()
        with self.assertRaises(AppError) as ctx:
            self.runner.run(Path(self.temp_dir), [], timeout=0.2)
        elapsed = time.time() - start
        self.assertEqual(ctx.exception.status, 504)
        self.assertEqual(ctx.exception.code, "git_timeout")
        self.assertLess(elapsed, 1.0)

    def test_output_cap_behavior(self):
        cap_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
import os, sys, time
with open({repr(str(cap_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
while True:
    sys.stdout.write("A" * 1024)
    sys.stdout.flush()
""")
        self._use_git(str(script))
        res = self.runner.run(Path(self.temp_dir), [], max_bytes=4096, timeout=2.0)
        self.assertTrue(res.truncated)
        self.assertEqual(len(res.stdout), 4096)
        self.assertEqual(res.returncode, -1)

        cap_pid = int(cap_pid_file.read_text().strip())
        self._assert_pid_dead(cap_pid)

    def test_output_cap_terminates_escaped_descendants(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_code = self._child_code(f"""import os, time
with open({repr(str(escaped_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
subprocess.Popen([sys.executable, "-c", {repr(escaped_code)}], start_new_session=True)
while not os.path.exists({repr(str(escaped_pid_file))}):
    time.sleep(0.01)
while True:
    sys.stdout.write("D" * 1024)
    sys.stdout.flush()
""")
        self._use_git(str(script))
        res = self.runner.run(Path(self.temp_dir), [], max_bytes=4096, timeout=2.0)
        self.assertTrue(res.truncated)
        self.assertEqual(len(res.stdout), 4096)
        self.assertEqual(res.returncode, -1)

        self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        self._assert_pid_dead(int(escaped_pid_file.read_text().strip()))

    def test_unrelated_application_child_not_reaped(self):
        unrelated = subprocess.Popen(["sleep", "10"])
        try:
            self.assertIsNone(unrelated.poll())
            real_git = shutil.which("git")
            self._use_git(real_git)
            self.runner.run(Path(self.temp_dir), ["--version"])

            timeout_script = self._create_helper_script("""
import time
time.sleep(60)
""")
            self._use_git(str(timeout_script))
            with self.assertRaises(AppError):
                self.runner.run(Path(self.temp_dir), [], timeout=0.1)

            cap_script = self._create_helper_script("""
import sys
while True:
    sys.stdout.write("B" * 1024)
    sys.stdout.flush()
""")
            self._use_git(str(cap_script))
            self.runner.run(Path(self.temp_dir), [], max_bytes=2048, timeout=1.0)

            self.assertIsNone(unrelated.poll())
        finally:
            unrelated.terminate()
            unrelated.wait()

    def test_no_leaked_file_descriptors(self):
        real_git = shutil.which("git")
        self._use_git(real_git)

        def count_fds():
            return len(os.listdir("/proc/self/fd"))

        self.runner.run(Path(self.temp_dir), ["--version"])
        initial_fds = count_fds()

        for _ in range(5):
            self.runner.run(Path(self.temp_dir), ["--version"])

        timeout_script = self._create_helper_script("""
import time
time.sleep(60)
""")
        self._use_git(str(timeout_script))
        for _ in range(5):
            with self.assertRaises(AppError):
                self.runner.run(Path(self.temp_dir), [], timeout=0.05)

        cap_script = self._create_helper_script("""
import sys
while True:
    sys.stdout.write("C" * 1024)
    sys.stdout.flush()
""")
        self._use_git(str(cap_script))
        for _ in range(5):
            self.runner.run(Path(self.temp_dir), [], max_bytes=2048, timeout=1.0)

        final_fds = count_fds()
        self.assertEqual(initial_fds, final_fds, f"FD leak detected: {initial_fds} != {final_fds}")

    def test_gate_failure_when_supervisor_status_is_missing(self):
        script = self._create_helper_script("""
import time
time.sleep(60)
""")
        self._use_git(str(script))
        with patch("ai_platform.git_service._SUPERVISOR_BOOTSTRAP", "import sys; sys.exit(9)"):
            with self.assertRaises(AppError) as ctx:
                self.runner.run(Path(self.temp_dir), [], timeout=0.1)
            self.assertEqual(ctx.exception.status, 503)
            self.assertEqual(ctx.exception.code, "git_unavailable")

        self.assertTrue(git_service.GATE.is_failed())
        self.assertEqual(git_service.GATE.reason(), "process_reaping_failed")

    def test_namespace_local_pid_is_not_host_pid(self):
        script = self._create_helper_script("""
import os
print(os.getpid(), _host_pid())
""")
        self._use_git(str(script))
        res = self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        self.assertEqual(res.returncode, 0)
        inner_pid, host_pid = (int(value) for value in res.stdout.split())
        self.assertNotEqual(inner_pid, host_pid)
        self.assertGreater(host_pid, 1)
        self._assert_pid_dead(host_pid)

    def test_interrupted_handshake_does_not_start_git(self):
        pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
with open({repr(str(pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        proc, control, status_r = self._spawn_supervisor(script)
        inner_fd = None
        try:
            inner_fd = self._receive_ready(control)
            control.close()
            proc.wait(timeout=5.0)
            status = git_service._read_supervisor_status(status_r)
            self.assertIsNotNone(status)
            self.assertEqual(status.get("outcome"), "handshake_failed")
            self.assertTrue(status.get("cleanup_ok"))
            self.assertTrue(self._wait_pidfd_exited(inner_fd))
            self.assertFalse(pid_file.exists())
        finally:
            if inner_fd is not None:
                try:
                    os.close(inner_fd)
                except OSError:
                    pass
            try:
                control.close()
            except OSError:
                pass
            try:
                os.close(status_r)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_unexpected_outer_death_kills_git_and_descendants(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        escaped_code = self._child_code(f"""
import time
with open({repr(str(escaped_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        script = self._create_helper_script(f"""
import os, sys, subprocess, time
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
subprocess.Popen([sys.executable, "-c", {repr(escaped_code)}], start_new_session=True)
while not os.path.exists({repr(str(escaped_pid_file))}):
    time.sleep(0.01)
time.sleep(60)
""")
        proc, control, status_r = self._spawn_supervisor(script)
        inner_fd = None
        try:
            inner_fd = self._receive_ready(control)
            self.assertTrue(git_service._control_send(control, b"start"))
            self._wait_for_file(leader_pid_file)
            self._wait_for_file(escaped_pid_file)
            proc.kill()
            proc.wait(timeout=5.0)
            self.assertTrue(self._wait_pidfd_exited(inner_fd))
            self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
            self._assert_pid_dead(int(escaped_pid_file.read_text().strip()))
        finally:
            if inner_fd is not None:
                try:
                    os.close(inner_fd)
                except OSError:
                    pass
            try:
                control.close()
            except OSError:
                pass
            try:
                os.close(status_r)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_inner_init_termination_kills_git(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        proc, control, status_r = self._spawn_supervisor(script)
        inner_fd = None
        try:
            inner_fd = self._receive_ready(control)
            self.assertTrue(git_service._control_send(control, b"start"))
            self._wait_for_file(leader_pid_file)
            self.assertTrue(git_service._signal_pidfd_kill(inner_fd))
            proc.wait(timeout=5.0)
            status = git_service._read_supervisor_status(status_r)
            self.assertIsNotNone(status)
            self.assertTrue(status.get("cleanup_ok"))
            self.assertEqual(status.get("outcome"), "inner_killed")
            self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        finally:
            if inner_fd is not None:
                try:
                    os.close(inner_fd)
                except OSError:
                    pass
            try:
                control.close()
            except OSError:
                pass
            try:
                os.close(status_r)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_application_death_kills_git(self):
        leader_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
with open({repr(str(leader_pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        repo_root = str(Path(__file__).resolve().parent.parent)
        app_code = f"""
import sys
sys.path.insert(0, {repo_root!r})
from pathlib import Path
from ai_platform import git_service
from ai_platform.config import Config
cfg = Config(data_dir=Path({str(self.temp_dir)!r}), static_dir=Path("/tmp"))
runner = git_service.GitRunner(cfg)
runner._set_executable_for_testing({str(script)!r})
git_service.GATE._set_verified_for_testing(runner)
runner.run(Path({str(self.temp_dir)!r}), [], timeout=30.0)
"""
        app = subprocess.Popen([sys.executable, "-c", app_code])
        try:
            self._wait_for_file(leader_pid_file)
            app.kill()
            app.wait(timeout=5.0)
            self._assert_pid_dead(int(leader_pid_file.read_text().strip()))
        finally:
            if app.poll() is None:
                app.kill()
                app.wait()

    def test_namespace_unavailable_fails_gate(self):
        pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        script = self._create_helper_script(f"""
with open({repr(str(pid_file))}, "w") as f:
    f.write(str(_host_pid()))
time.sleep(60)
""")
        repo_root = str(Path(__file__).resolve().parent.parent)
        fake_bootstrap = f"""
import sys
sys.path.insert(0, {repo_root!r})
import ai_platform.git_service as g
def _deny(*args, **kwargs):
    raise PermissionError("denied")
g.os.unshare = _deny
g._git_supervisor_main()
"""
        self._use_git(str(script))
        with patch("ai_platform.git_service._SUPERVISOR_BOOTSTRAP", fake_bootstrap):
            with self.assertRaises(AppError) as ctx:
                self.runner.run(Path(self.temp_dir), [], timeout=1.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "git_unavailable")
        self.assertTrue(git_service.GATE.is_failed())
        self.assertFalse(pid_file.exists())

    def test_no_proc_descendant_scan_or_waitpid_any(self):
        source = Path(git_service.__file__).read_text()
        self.assertNotIn("waitpid(-1", source)
        self.assertNotIn("_descendant_pids", source)
        self.assertNotIn("_terminate_owned_descendants", source)
        self.assertNotIn("_reap_children_nonblocking", source)
        self.assertNotIn('os.scandir("/proc")', source)
        self.assertNotIn("killpg", source)

    def test_pidfd_permission_error_is_not_treated_as_success(self):
        with patch(
            "ai_platform.git_service.signal.pidfd_send_signal",
            side_effect=PermissionError("denied"),
        ):
            self.assertFalse(git_service._signal_pidfd_kill(123456789))

    def test_control_send_with_fd_requires_complete_message(self):
        class _ShortSendSocket:
            def sendmsg(self, buffers, ancdata):
                return max(0, len(buffers[0]) - 1)

        class _FullSendSocket:
            def __init__(self):
                self.send_count = None

            def sendmsg(self, buffers, ancdata):
                self.send_count = len(buffers[0])
                return self.send_count

        self.assertFalse(
            git_service._control_send_with_fd(_ShortSendSocket(), b"ready", 0)
        )
        full = _FullSendSocket()
        self.assertTrue(git_service._control_send_with_fd(full, b"ready", 0))
        self.assertEqual(full.send_count, len(b"ready"))

    def test_accept_supervisor_ready_accepts_exactly_one_fd(self):
        read_fd, write_fd = os.pipe()
        try:
            accepted, accepted_fd = git_service._accept_supervisor_ready(
                b"ready", [read_fd]
            )
            self.assertTrue(accepted)
            self.assertEqual(accepted_fd, read_fd)
        finally:
            for fd in (read_fd, write_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_accept_supervisor_ready_rejects_zero_fds(self):
        accepted, accepted_fd = git_service._accept_supervisor_ready(b"ready", [])
        self.assertFalse(accepted)
        self.assertIsNone(accepted_fd)

    def test_accept_supervisor_ready_rejects_multiple_fds_and_closes_them(self):
        read_fds = []
        write_fds = []
        for _ in range(2):
            read_fd, write_fd = os.pipe()
            read_fds.append(read_fd)
            write_fds.append(write_fd)
        accepted, accepted_fd = git_service._accept_supervisor_ready(
            b"ready", read_fds
        )
        self.assertFalse(accepted)
        self.assertIsNone(accepted_fd)
        for read_fd in read_fds:
            with self.assertRaises(OSError):
                os.fstat(read_fd)
        for write_fd in write_fds:
            os.close(write_fd)

    def test_cleanup_inner_rejects_unverified_pidfd_exit(self):
        with (
            patch("ai_platform.git_service._signal_pidfd_kill", return_value=True),
            patch("ai_platform.git_service._wait_pidfd", return_value=True),
            patch("ai_platform.git_service._reap_specific", return_value=0),
            patch("ai_platform.git_service._pidfd_exited", return_value=False),
        ):
            cleaned, status = git_service._cleanup_inner(123456789, 3)
        self.assertFalse(cleaned)
        self.assertEqual(status, 0)

    def test_cleanup_inner_rejects_failed_kill_and_unverified_reap(self):
        with (
            patch("ai_platform.git_service._signal_pidfd_kill", return_value=False),
            patch(
                "ai_platform.git_service.os.kill",
                side_effect=PermissionError("denied"),
            ),
            patch("ai_platform.git_service._wait_pidfd", return_value=False),
            patch("ai_platform.git_service._reap_specific", return_value=None),
        ):
            cleaned, status = git_service._cleanup_inner(123456789, 3)
        self.assertFalse(cleaned)
        self.assertIsNone(status)

    def test_cleanup_failure_keeps_pidfd_open_for_fallback(self):
        child_pid_file = Path(tempfile.mktemp(dir=self.temp_dir))
        marker = Path(tempfile.mktemp(dir=self.temp_dir))
        git_script = self._create_helper_script(f"""
with open({str(marker)!r}, "w") as f:
    f.write("started")
""")
        fake_bootstrap = f"""
import array
import json
import os
import socket
import subprocess
import sys
payload = json.loads(sys.argv[1])
control = socket.socket(fileno=int(payload["control_fd"]))
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(child_pid_file)!r}, "w") as f:
    f.write(str(child.pid))
pidfd = os.pidfd_open(child.pid)
control.sendmsg(
    [b"ready"],
    [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [pidfd]))],
)
control.recv(64)
os._exit(0)
"""
        self._use_git(str(git_script))
        initial_fds = len(os.listdir("/proc/self/fd"))
        with patch(
            "ai_platform.git_service._SUPERVISOR_BOOTSTRAP", fake_bootstrap
        ):
            with self.assertRaises(AppError) as ctx:
                self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "git_unavailable")
        self.assertFalse(marker.exists())
        self._assert_pid_dead(
            int(child_pid_file.read_text().strip()), timeout=5.0
        )
        self.assertEqual(initial_fds, len(os.listdir("/proc/self/fd")))

    def test_handshake_rejects_multiple_pidfds_and_does_not_start_git(self):
        marker = Path(tempfile.mktemp(dir=self.temp_dir))
        git_script = self._create_helper_script(f"""
with open({str(marker)!r}, "w") as f:
    f.write("started")
""")
        fake_bootstrap = """
import array
import json
import os
import socket
import sys
import time
payload = json.loads(sys.argv[1])
control = socket.socket(fileno=int(payload["control_fd"]))
first = os.open(os.devnull, os.O_RDONLY)
second = os.open(os.devnull, os.O_RDONLY)
control.sendmsg(
    [b"ready"],
    [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [first, second]))],
)
time.sleep(0.2)
os._exit(0)
"""
        self._use_git(str(git_script))
        initial_fds = len(os.listdir("/proc/self/fd"))
        with patch(
            "ai_platform.git_service._SUPERVISOR_BOOTSTRAP", fake_bootstrap
        ):
            with self.assertRaises(AppError) as ctx:
                self.runner.run(Path(self.temp_dir), [], timeout=5.0)
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, "git_unavailable")
        self.assertFalse(marker.exists())
        self.assertEqual(initial_fds, len(os.listdir("/proc/self/fd")))

    def test_cleanup_verification_failure_is_not_treated_as_success(self):
        child = subprocess.Popen(["sleep", "10"])
        fd = os.pidfd_open(child.pid)
        try:
            with (
                patch("ai_platform.git_service._signal_pidfd_kill", return_value=False),
                patch(
                    "ai_platform.git_service.os.kill",
                    side_effect=PermissionError("denied"),
                ),
                patch(
                    "ai_platform.git_service._SUPERVISOR_CLEANUP_TIMEOUT_SECONDS",
                    0.1,
                ),
            ):
                cleaned, _ = git_service._cleanup_inner(child.pid, fd)
            self.assertFalse(cleaned)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            child.kill()
            child.wait()

    def _subid_for_current_user(self, path: str) -> int | None:
        try:
            name = pwd.getpwuid(os.getuid()).pw_name
            lines = Path(path).read_text().splitlines()
        except (KeyError, OSError):
            return None
        for line in lines:
            fields = line.split(":")
            if len(fields) == 3 and fields[0] == name:
                try:
                    return int(fields[1])
                except ValueError:
                    continue
        return None

    def _make_group_fixture(self) -> tuple[Path, Path, int]:
        if os.geteuid() == 0:
            self.skipTest(
                "running as root: CAP_DAC_OVERRIDE would bypass the supplementary-group check"
            )
        supplementary = [
            gid
            for gid in os.getgroups()
            if gid not in (os.getgid(), os.getegid())
        ]
        if not supplementary:
            self.skipTest("no supplementary group is available for the test process")
        group_gid = supplementary[0]
        if not shutil.which("newuidmap") or not shutil.which("newgidmap"):
            self.skipTest("newuidmap and newgidmap are required to create the fixture")
        subuid = self._subid_for_current_user("/etc/subuid")
        subgid = self._subid_for_current_user("/etc/subgid")
        if subuid is None:
            self.skipTest("/etc/subuid has no subordinate UID range for the current user")
        if subgid is None:
            self.skipTest("/etc/subgid has no subordinate GID range for the current user")
        if subuid in (os.getuid(), os.geteuid()):
            self.skipTest(
                f"subordinate UID {subuid} collides with the current process UID"
            )

        root = Path(tempfile.mkdtemp(prefix="git_group_fixture_"))
        keep_fixture = False
        try:
            os.chmod(root, 0o755)
            group_dir = root / "groupdir"
            group_dir.mkdir()
            try:
                os.chown(group_dir, -1, group_gid)
            except OSError as exc:
                self.skipTest(
                    f"cannot assign supplementary gid {group_gid} to the fixture "
                    f"directory: {exc}"
                )
            os.chmod(group_dir, 0o2777)

            ready_r, ready_w = os.pipe()
            go_r, go_w = os.pipe()
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(ready_r)
                    os.close(go_w)
                    os.unshare(os.CLONE_NEWUSER)
                    os.write(ready_w, b"1")
                    os.close(ready_w)
                    os.read(go_r, 1)
                    os.close(go_r)
                    os.setresgid(0, 0, 0)
                    os.setresuid(0, 0, 0)
                    fixture_path = group_dir / "fixture"
                    with open(fixture_path, "wb") as fixture_file:
                        fixture_file.write(b"group-ok")
                    os.chmod(fixture_path, 0o040)
                except BaseException:
                    pass
                os._exit(0)

            os.close(ready_w)
            os.close(go_r)
            mapped = False
            mapping_error: str | None = None
            try:
                if os.read(ready_r, 1) != b"1":
                    mapping_error = (
                        "fixture child could not create its user namespace"
                    )
                else:
                    for command in (
                        ["newuidmap", str(pid), "0", str(subuid), "1"],
                        ["newgidmap", str(pid), "0", str(subgid), "1"],
                    ):
                        result = subprocess.run(
                            command,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        if result.returncode != 0:
                            mapping_error = (
                                f"{command[0]} failed with status "
                                f"{result.returncode}; subordinate mapping is unavailable"
                            )
                            break
                    if mapping_error is None:
                        mapped = True
                        os.write(go_w, b"1")
            finally:
                for fd in (ready_r, ready_w, go_r, go_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if not mapped:
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass
                try:
                    os.waitpid(pid, 0)
                except OSError:
                    pass

            if mapping_error is not None:
                self.skipTest(mapping_error)

            fixture = group_dir / "fixture"
            if not fixture.exists():
                self.skipTest("fixture child did not create the group-owned file")
            stat_result = fixture.stat()
            problems: list[str] = []
            if stat_result.st_uid != subuid:
                problems.append(
                    f"fixture owner is {stat_result.st_uid}, expected subordinate "
                    f"UID {subuid}"
                )
            if stat_result.st_uid in (os.getuid(), os.geteuid()):
                problems.append(
                    f"fixture owner {stat_result.st_uid} matches the test process UID"
                )
            if stat_result.st_gid != group_gid:
                problems.append(
                    f"fixture group is {stat_result.st_gid}, expected "
                    f"supplementary gid {group_gid}"
                )
            if group_gid not in os.getgroups():
                problems.append(
                    f"gid {group_gid} is not a supplementary group of the test process"
                )
            if stat_result.st_mode & 0o777 != 0o040:
                problems.append(
                    f"fixture mode is {stat_result.st_mode & 0o777:o}, expected 040"
                )
            if not os.access(fixture, os.R_OK):
                problems.append(
                    "test process cannot read the fixture through its supplementary group"
                )
            if not os.access(root, os.X_OK) or not os.access(group_dir, os.X_OK):
                problems.append("fixture directories are not traversable")
            if problems:
                self.skipTest("; ".join(problems))

            keep_fixture = True
            return root, fixture, group_gid
        finally:
            if not keep_fixture:
                shutil.rmtree(root, ignore_errors=True)

    def test_supplementary_group_access_preserved(self):
        root, fixture, group_gid = self._make_group_fixture()
        try:
            stat_result = fixture.stat()
            self.assertNotEqual(stat_result.st_uid, os.getuid())
            self.assertNotEqual(stat_result.st_uid, os.geteuid())
            self.assertEqual(stat_result.st_gid, group_gid)
            self.assertIn(group_gid, os.getgroups())
            self.assertNotIn(group_gid, (os.getgid(), os.getegid()))
            self.assertEqual(stat_result.st_mode & 0o777, 0o040)
            self.assertTrue(os.access(fixture, os.R_OK))

            script = self._create_helper_script(f"""
import sys
with open({str(fixture)!r}, "rb") as f:
    sys.stdout.buffer.write(f.read())
""")
            self._use_git(str(script))
            res = self.runner.run(root, [], timeout=5.0)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout, b"group-ok")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestGitParsers(BaseGitTest):
    def test_rename_unmerged_binary(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                repo.commit_file("old.txt", "hi\n")
                subprocess.check_call(["git", "-C", str(repo.project), "mv", "old.txt", "new.txt"], env=os.environ)
                subprocess.check_call(["git", "-C", str(repo.project), "-c", "commit.gpgsign=false", "commit", "-m", "mv"], env=os.environ)
                res = git_service.get_status(runner, repo.project, self.cfg)
                self.assertTrue(res.get("available"))

    def test_binary_diff_invalid_utf8(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                (repo.project / "b.bin").write_bytes(b"\xff\xfe\x00\x01")
                subprocess.check_call(["git", "-C", str(repo.project), "add", "b.bin"], env=os.environ)
                subprocess.check_call(["git", "-C", str(repo.project), "-c", "commit.gpgsign=false", "commit", "-m", "b"], env=os.environ)
                res = git_service.get_diff(runner, repo.project, self.cfg, mode="worktree")
                self.assertTrue(res.get("available"))

    def test_truncation_status_log(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                for i in range(5):
                    repo.commit_file(f"f{i}.txt", str(i))
                res = git_service.get_log(runner, repo.project, self.cfg, limit=50)
                self.assertTrue(res.get("available"))

    def test_unborn_staged_diff(self):
        runner = git_service.GitRunner(self.cfg)
        with isolated_env():
            with TempGitRepo() as repo:
                repo.init()
                res = git_service.get_diff(runner, repo.project, self.cfg, mode="staged")
                self.assertTrue(res.get("available"))
                self.assertEqual(res.get("unborn"), True)
