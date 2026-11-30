from __future__ import annotations

import unittest
from pathlib import Path

from ai_platform.opencode_runtime_manager import OpenCodeRuntimeManager


RUN_ID = "a" * 32


class FakeSnapshot:
    def __init__(self, running: bool = True) -> None:
        self.running = running


class FakeRuntime:
    def __init__(self, *, start_error: Exception | None = None, close_error: Exception | None = None) -> None:
        self.start_error = start_error
        self.close_error = close_error
        self.started = False
        self.closed = False

    def start(self, executable, workspace, *, mcp_files=None):
        if self.start_error:
            raise self.start_error
        self.started = True
        return FakeSnapshot()

    def close(self):
        self.closed = True
        if self.close_error:
            raise self.close_error


class OpenCodeRuntimeManagerTests(unittest.TestCase):
    def test_start_registers_one_runtime_for_run(self) -> None:
        runtime = FakeRuntime()
        manager = OpenCodeRuntimeManager(lambda: runtime)
        snapshot = manager.start(RUN_ID, Path("/unused/opencode"), Path("/unused/workspace"))
        self.assertTrue(snapshot.running)
        self.assertIs(manager.get(RUN_ID), runtime)
        self.assertEqual(len(manager), 1)

    def test_duplicate_start_is_rejected_without_creating_another_runtime(self) -> None:
        runtimes = []
        def factory():
            runtime = FakeRuntime()
            runtimes.append(runtime)
            return runtime
        manager = OpenCodeRuntimeManager(factory)
        manager.start(RUN_ID, "/unused/opencode", "/unused/workspace")
        with self.assertRaisesRegex(RuntimeError, "already registered"):
            manager.start(RUN_ID, "/unused/opencode", "/unused/workspace")
        self.assertEqual(len(runtimes), 1)

    def test_failed_start_closes_unregistered_runtime(self) -> None:
        runtime = FakeRuntime(start_error=RuntimeError("startup failed"))
        manager = OpenCodeRuntimeManager(lambda: runtime)
        with self.assertRaisesRegex(RuntimeError, "startup failed"):
            manager.start(RUN_ID, "/unused/opencode", "/unused/workspace")
        self.assertTrue(runtime.closed)
        self.assertEqual(len(manager), 0)

    def test_close_run_removes_runtime_after_successful_cleanup(self) -> None:
        runtime = FakeRuntime()
        manager = OpenCodeRuntimeManager(lambda: runtime)
        manager.start(RUN_ID, "/unused/opencode", "/unused/workspace")
        self.assertTrue(manager.close_run(RUN_ID))
        self.assertTrue(runtime.closed)
        self.assertIsNone(manager.get(RUN_ID))
        self.assertFalse(manager.close_run(RUN_ID))

    def test_close_all_continues_after_one_cleanup_failure(self) -> None:
        first_id = "a" * 32
        second_id = "b" * 32
        runtimes = iter((FakeRuntime(close_error=RuntimeError("cleanup failed")), FakeRuntime()))
        manager = OpenCodeRuntimeManager(lambda: next(runtimes))
        manager.start(first_id, "/unused/opencode", "/unused/workspace")
        manager.start(second_id, "/unused/opencode", "/unused/workspace")
        self.assertEqual(manager.close_all(), (first_id,))
        self.assertIsNotNone(manager.get(first_id))
        self.assertIsNone(manager.get(second_id))
        self.assertEqual(len(manager), 1)

    def test_invalid_run_id_is_rejected(self) -> None:
        manager = OpenCodeRuntimeManager(lambda: FakeRuntime())
        with self.assertRaises(ValueError):
            manager.start("../bad", "/unused/opencode", "/unused/workspace")
        self.assertIsNone(manager.get("../bad"))
        self.assertFalse(manager.close_run("../bad"))


if __name__ == "__main__":
    unittest.main()
