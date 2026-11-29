Inspected: `HEAD` is commit `5b1af1d` with an empty tree; `PLAN.md` is the only untracked artifact. Python 3.14.8, SQLite 3.54.0, Git 2.56.0 confirmed.

## M1 file-by-file plan

- `ai_platform/__init__.py`, `ai_platform/__main__.py` — package entrypoint, `127.0.0.1` binding, port/data-directory options, single-instance lock, startup token display, graceful shutdown.
- `ai_platform/config.py` — data/static paths, request limits, default port, directory permissions.
- `ai_platform/security.py` — startup/session/CSRF token handling, constant-time checks, Host/Origin allowlists, security headers, canonical path containment.
- `ai_platform/db.py` — SQLite WAL, schema migration, `projects` and `events` tables, transaction helpers.
- `ai_platform/projects.py` — register/list/open/remove project registrations only; canonical path and duplicate detection; no file deletion or writes.
- `ai_platform/files.py` — lazy directory listing, bounded file reads, binary detection, `.git` exclusion, symlink rejection.
- `ai_platform/events.py`, `ai_platform/sse.py` — persisted events, replay by `Last-Event-ID`, bounded subscribers, SSE heartbeats.
- `ai_platform/http_server.py` — threaded loopback server, routing, JSON error envelope, safe static serving, auth/CSRF/Origin/Host checks, body/URL limits.
- `web/index.html`, `web/app.js`, `web/api.js`, `web/styles/{base,layout,theme-dark}.css` — login gate, project sidebar, read-only file tree and file pane, status/error states, responsive dark UI.
- `tests/{__init__,test_security,test_paths,test_db,test_events,test_http}.py` — auth/headers/limits/malformed requests, traversal and symlink escapes, persistence, SSE replay, project browsing.
- `.gitignore` — ignore Python bytecode and test artifacts.

M1 will not include CodeMirror, xterm, adapters, PTYs, file writes, search, Git execution, or shell/subprocess calls.

## Unresolved security decisions — proposed defaults

1. **Initial auth:** startup token printed to console; user pastes it into a login screen. Single-use, 10-minute expiry, never placed in a URL.
2. **Session:** in-memory session, `HttpOnly; SameSite=Strict` cookie, 12-hour absolute/30-minute idle expiry, re-login after server restart. No `Secure` flag because transport is plain HTTP loopback; adding it would require HTTPS.
3. **Symlinks:** reject every symlink encountered under a project root, rather than allowing internal symlinks.
4. **Project roots:** allow any existing absolute directory except `/`, `/proc`, `/sys`, and `/dev`; canonicalize before storing.
5. **Host/Origin:** permit `127.0.0.1` and `localhost` on the exact configured port; reject missing/invalid Origin on mutations.
6. **Limits:** 64 KiB JSON body, 8 KiB URL, 1 MiB file read, 2,000 directory entries, 4 concurrent SSE clients.
7. **Search conflict:** PLAN lists Git-aware search, but invoking `git grep` conflicts with your no-shell-command limit. Recommended: defer search to M2. Alternative: Python-only bounded filename search with no subprocess.

Confirm this plan and the defaults above, or specify changes. I will not write files until you confirm.
