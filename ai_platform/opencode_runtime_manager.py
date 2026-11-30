from __future__ import annotations

import re
import threading
from collections.abc import Callable
from pathlib import Path

from .files import ProjectFiles
from .opencode_runtime import OpenCodeRuntime, RuntimeSnapshot


_RUN_ID = re.compile(r"^[0-9a-f]{32}$")


class OpenCodeRuntimeManager:
    """Own isolated OpenCode processes for the lifetime of the application.

    This registry deliberately manages process lifecycle only. It does not
    create provider sessions, submit prompts, or grant provider network access.
    """

    def __init__(
        self,
        runtime_factory: Callable[[], OpenCodeRuntime] = OpenCodeRuntime,
    ) -> None:
        if not callable(runtime_factory):
            raise ValueError("An OpenCode runtime factory is required.")
        self._runtime_factory = runtime_factory
        self._runtimes: dict[str, OpenCodeRuntime] = {}
        self._lock = threading.RLock()

    def start(
        self,
        run_id: str,
        executable: str | Path,
        workspace: str | Path,
        *,
        mcp_files: ProjectFiles | None = None,
    ) -> RuntimeSnapshot:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValueError("The run identifier is invalid.")
        with self._lock:
            if run_id in self._runtimes:
                raise RuntimeError("An OpenCode runtime is already registered for this run.")
            runtime = self._runtime_factory()
            try:
                snapshot = runtime.start(executable, workspace, mcp_files=mcp_files)
                if not snapshot.running:
                    raise RuntimeError("The OpenCode runtime exited during startup.")
                self._runtimes[run_id] = runtime
                return snapshot
            except BaseException:
                try:
                    runtime.close()
                except Exception:
                    pass
                raise

    def get(self, run_id: str) -> OpenCodeRuntime | None:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return None
        with self._lock:
            return self._runtimes.get(run_id)

    def close_run(self, run_id: str) -> bool:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return False
        with self._lock:
            runtime = self._runtimes.get(run_id)
            if runtime is None:
                return False
            runtime.close()
            del self._runtimes[run_id]
            return True

    def close_all(self) -> tuple[str, ...]:
        """Close every owned runtime; return IDs whose cleanup needs attention."""
        failed: list[str] = []
        with self._lock:
            for run_id, runtime in tuple(self._runtimes.items()):
                try:
                    runtime.close()
                except Exception:
                    failed.append(run_id)
                else:
                    del self._runtimes[run_id]
        return tuple(failed)

    def __len__(self) -> int:
        with self._lock:
            return len(self._runtimes)
