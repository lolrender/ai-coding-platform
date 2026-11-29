from __future__ import annotations

import sys

from .config import Config
from .http_server import create_server


def main(argv: list[str] | None = None) -> int:
    config = Config.from_cli(argv)
    try:
        server = create_server(config)
    except (OSError, RuntimeError) as exc:
        print(f"Could not start: {exc}", file=sys.stderr)
        return 1
    port = server.server_address[1]
    minutes = max(1, config.startup_token_seconds // 60)
    print("AI Coding Platform (M1 read-only foundation)", flush=True)
    print(f"Open http://127.0.0.1:{port}", flush=True)
    print(f"Startup token (single use, expires in {minutes} minutes):", flush=True)
    print(server.auth.startup_token, flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
