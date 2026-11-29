from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar


def default_data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base).expanduser() / "ai-coding-platform"
    return Path.home() / ".local" / "share" / "ai-coding-platform"


@dataclass(frozen=True, slots=True)
class Config:
    HOST: ClassVar[str] = "127.0.0.1"

    data_dir: Path
    static_dir: Path
    port: int = 8765
    startup_token: str | None = None
    max_json_body: int = 64 * 1024
    max_save_body: int = 8 * 1024 * 1024
    max_url_length: int = 8 * 1024
    max_path_length: int = 4 * 1024
    max_file_bytes: int = 1024 * 1024
    max_dir_entries: int = 2000
    max_git_status_entries: int = 2000
    max_git_log_entries: int = 50
    max_diff_files: int = 500
    max_diff_bytes: int = 512 * 1024
    max_git_output_bytes: int = 4 * 1024 * 1024
    max_git_input_bytes: int = 256 * 1024 * 1024
    checkpoint_manifest_max_bytes: int = 32 * 1024 * 1024
    checkpoint_max_per_project: int = 20
    checkpoint_max_total: int = 100
    checkpoint_max_project_bytes: int = 1024 * 1024 * 1024
    checkpoint_max_total_bytes: int = 4 * 1024 * 1024 * 1024
    restore_preview_ttl_seconds: int = 300
    restore_max_pending_previews_per_project: int = 20
    restore_max_paths: int = 500
    restore_max_file_bytes: int = 8 * 1024 * 1024
    restore_max_total_bytes: int = 32 * 1024 * 1024
    restore_max_pending_previews_per_project: int = 16
    restore_max_pending_previews_total: int = 64
    max_git_config_bytes: int = 256 * 1024
    max_git_config_entries: int = 2000
    git_timeout_seconds: float = 15.0
    max_sse_clients: int = 4
    startup_token_seconds: int = 10 * 60
    session_absolute_seconds: int = 12 * 60 * 60
    session_idle_seconds: int = 30 * 60
    sse_heartbeat_seconds: float = 15.0
    request_timeout_seconds: float = 30.0
    log_requests: bool = True
    workspace_max_bytes: int = 256 * 1024 * 1024
    workspace_max_files: int = 20_000

    @property
    def db_path(self) -> Path:
        return self.data_dir / "platform.sqlite3"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / "server.lock"

    @classmethod
    def from_cli(cls, argv: list[str] | None = None) -> "Config":
        parser = argparse.ArgumentParser(prog="python3 -m ai_platform")
        parser.add_argument("--port", type=int, default=8765)
        parser.add_argument("--data-dir", type=Path, default=None)
        args = parser.parse_args(argv)
        if not 0 <= args.port <= 65535:
            parser.error("--port must be between 0 and 65535")
        data_dir = (args.data_dir or default_data_dir()).expanduser()
        static_dir = Path(__file__).resolve().parent.parent / "web"
        return cls(data_dir=data_dir, static_dir=static_dir, port=args.port)
