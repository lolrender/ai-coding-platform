from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def gate_state_context():
    from ai_platform import git_service

    with git_service.GATE._lock:
        v = git_service.GATE._verified
        f = git_service.GATE._failed
        r = git_service.GATE._reason
        b = git_service.GATE._executable_binding
    try:
        yield git_service.GATE
    finally:
        git_service.GATE._reset_for_testing(verified=v, failed=f, reason=r, executable_binding=b)


@contextmanager
def temp_env():
    old = os.environ.copy()
    d = tempfile.mkdtemp(prefix="gitenv_")
    os.environ["HOME"] = d
    os.environ["XDG_CONFIG_HOME"] = os.path.join(d, "xdg")
    os.environ["TMPDIR"] = os.path.join(d, "tmp")
    os.makedirs(os.environ["XDG_CONFIG_HOME"], exist_ok=True)
    os.makedirs(os.environ["TMPDIR"], exist_ok=True)
    try:
        yield {"HOME": d, "XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"], "TMPDIR": os.environ["TMPDIR"]}
    finally:
        os.environ.clear()
        os.environ.update(old)
        shutil.rmtree(d, ignore_errors=True)


class TempGitRepo:
    def __init__(self, base: Path | None = None):
        self._created_temp = base is None
        self.base = base or Path(tempfile.mkdtemp(prefix="gitrepo_"))
        self.project = self.base / "proj"
        self.project.mkdir(parents=True, exist_ok=True)

    def init(self):
        subprocess.check_call(["git", "-C", str(self.project), "init"], env=os.environ)
        subprocess.check_call(["git", "-C", str(self.project), "config", "user.email", "t@t.com"], env=os.environ)
        subprocess.check_call(["git", "-C", str(self.project), "config", "user.name", "t"], env=os.environ)
        return self

    def commit_file(self, name: str, content: str, msg: str = "c"):
        p = self.project / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        subprocess.check_call(["git", "-C", str(self.project), "add", name], env=os.environ)
        subprocess.check_call(["git", "-C", str(self.project), "-c", "commit.gpgsign=false", "commit", "-m", msg], env=os.environ)
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._created_temp and self.base.exists():
            shutil.rmtree(self.base, ignore_errors=True)


@contextmanager
def isolated_env():
    old = os.environ.copy()
    d = tempfile.mkdtemp(prefix="gitenv_")
    try:
        os.environ["HOME"] = d
        os.environ["XDG_CONFIG_HOME"] = os.path.join(d, "xdg")
        os.environ["TMPDIR"] = os.path.join(d, "tmp")
        os.makedirs(os.environ["XDG_CONFIG_HOME"], exist_ok=True)
        os.makedirs(os.environ["TMPDIR"], exist_ok=True)
        # clear git-related vars
        for k in list(os.environ):
            if k.startswith("GIT_") or k in ("SSH_AUTH_SOCK", "SSH_AGENT_PID"):
                os.environ.pop(k, None)
        yield {"HOME": d}
    finally:
        os.environ.clear()
        os.environ.update(old)
        shutil.rmtree(d, ignore_errors=True)
