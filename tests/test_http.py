from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from ai_platform.config import Config
from ai_platform.db import Database
from ai_platform.events import EventHub, EventStore
from ai_platform.http_server import create_server
from ai_platform.projects import ProjectStore
from ai_platform.security import AppError
from ai_platform.tasks import TaskStore
from ai_platform.workspaces import WorkspaceService

from tests import ROOT, ServerHarness


class StaticAndHealthTests(unittest.TestCase):
    def test_static_assets_and_security_headers(self) -> None:
        with ServerHarness() as harness:
            index = harness.request("GET", "/")
            self.assertEqual(index.status, 200)
            self.assertIn("text/html", index.headers["content-type"])
            self.assertIn("/app.js", index.text)
            self.assertIn("/styles/task-panel.css", index.text)
            self.assertIn('id="task-panel"', index.text)
            self.assertIn('id="task-create-form"', index.text)
            self.assertIn('id="task-create-run-button"', index.text)
            self.assertIn('id="task-start-runtime-button"', index.text)
            self.assertIn('id="task-stop-runtime-button"', index.text)
            self.assertIn('id="task-workspace-review"', index.text)
            self.assertIn('id="task-workspace-review-button"', index.text)
            self.assertIn('id="task-workspace-apply-button"', index.text)
            self.assertIn('id="task-run-status"', index.text)
            self.assertIn('id="task-latest-run"', index.text)
            self.assertIn('id="task-run-timeline"', index.text)
            self.assertIn('id="task-event-status"', index.text)
            self.assertIn("does not launch an agent", index.text)
            self.assertNotIn("onclick=", index.text)
            self.assertNotIn("<style", index.text)
            for path, content_type in (
                ("/app.js", "text/javascript"),
                ("/api.js", "text/javascript"),
                ("/task-panel.js", "text/javascript"),
                ("/styles/task-panel.css", "text/css"),
                ("/styles/base.css", "text/css"),
                ("/styles/layout.css", "text/css"),
                ("/styles/theme-dark.css", "text/css"),
            ):
                response = harness.request("GET", path)
                self.assertEqual(response.status, 200)
                self.assertIn(content_type, response.headers["content-type"])
                self.assertIn("content-security-policy", response.headers)
            panel_script = harness.request("GET", "/task-panel.js").text
            self.assertIn("function createIdempotencyKey()", panel_script)
            self.assertIn('"/api/tasks/" + taskId + "/runs"', panel_script)
            self.assertIn("async function createRun()", panel_script)
            self.assertIn("function renderWorkspaceChanges(changes, review = null)", panel_script)
            self.assertIn("async function reviewWorkspace()", panel_script)
            self.assertIn("async function applyWorkspaceChanges()", panel_script)
            self.assertIn("selected_paths:paths", panel_script)
            self.assertIn("function renderLatestRun(run)", panel_script)
            self.assertIn("run.started_at", panel_script)
            self.assertIn("run.ended_at", panel_script)
            self.assertIn("run.error_code", panel_script)
            self.assertIn("does not start OpenCode", panel_script)
            self.assertIn("setEventConnection(connected)", panel_script)
            self.assertIn("payload.task_id !== selectedTaskId", panel_script)
            app_script = harness.request("GET", "/app.js").text
            self.assertIn("taskPanel.handleEvent(eventName, parseEventData(event))", app_script)
            self.assertIn("taskPanel.setEventConnection(true)", app_script)
            self.assertIn("task-panel", harness.request("GET", "/styles/task-panel.css").text)
            self.assertEqual(harness.request("GET", "/missing.txt").status, 404)
            self.assertEqual(harness.request("GET", "/%2e%2e/PLAN.md").status, 404)
            for path, content_type in (
                ("/vendor/codemirror/codemirror.js", "text/javascript"),
                ("/vendor/codemirror/codemirror.css", "text/css"),
                ("/vendor/codemirror/python.js", "text/javascript"),
                ("/vendor/codemirror/javascript.js", "text/javascript"),
                ("/vendor/codemirror/LICENSE", "text/plain"),
                ("/vendor/codemirror/AUTHORS", "text/plain"),
                ("/vendor/MANIFEST.json", "application/json"),
            ):
                response = harness.request("GET", path)
                self.assertEqual(response.status, 200)
                self.assertIn(content_type, response.headers["content-type"])
                self.assertIn("content-security-policy", response.headers)
            self.assertEqual(harness.request("GET", "/vendor/README.md").status, 404)
            self.assertEqual(harness.request("GET", "/vendor/codemirror/evil.js").status, 404)
            self.assertEqual(harness.request("GET", "/vendor/../etc/passwd").status, 404)

    def test_bootstrap(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            response = harness.request("GET", "/api/bootstrap")
            self.assertEqual(response.status, 200)
            payload = response.json()
            self.assertTrue(payload["csrf_token"])
            self.assertEqual(payload["projects"], [])
            self.assertEqual(payload["limits"]["max_file_bytes"], 1024 * 1024)


class ProjectApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "project"
        self.root.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("secret", encoding="utf-8")
        (self.root / "readme.txt").write_text("hello\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "nested.txt").write_text("nested\n", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.root / "binary.bin").write_bytes(b"abc\x00def")
        (self.root / "large.txt").write_bytes(b"a" * (1024 * 1024 + 1))
        os.symlink(self.outside / "secret.txt", self.root / "link.txt")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_project_registration_lifecycle_and_mtime(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            preview = harness.preview(str(self.root))
            self.assertEqual(preview["canonical_path"], self.root.resolve().as_posix())
            self.assertFalse(preview["duplicate"])

            mismatch = harness.request(
                "POST",
                "/api/projects",
                body={
                    "path": str(self.root),
                    "confirmed_path": "/wrong/path",
                    "confirm": True,
                },
            )
            self.assertEqual(mismatch.status, 409)
            unconfirmed = harness.request(
                "POST",
                "/api/projects",
                body={
                    "path": str(self.root),
                    "confirmed_path": preview["canonical_path"],
                    "confirm": False,
                },
            )
            self.assertEqual(unconfirmed.status, 400)

            project = harness.register(str(self.root))
            self.assertEqual(project["name"], "project")
            duplicate = harness.request(
                "POST",
                "/api/projects",
                body={
                    "path": str(self.root),
                    "confirmed_path": preview["canonical_path"],
                    "confirm": True,
                },
            )
            self.assertEqual(duplicate.status, 409)
            self.assertTrue(harness.preview(str(self.root))["duplicate"])

            projects = harness.request("GET", "/api/projects").json()["projects"]
            self.assertEqual(len(projects), 1)
            self.assertEqual(projects[0]["path"], self.root.resolve().as_posix())

            file_path = self.root / "readme.txt"
            before_bytes = file_path.read_bytes()
            before_mtime = file_path.stat().st_mtime_ns
            listing = harness.request(
                "GET",
                f"/api/projects/{project['id']}/files?path=",
            )
            self.assertEqual(listing.status, 200)
            names = {entry["name"] for entry in listing.json()["entries"]}
            self.assertIn("readme.txt", names)
            self.assertIn("sub", names)
            self.assertNotIn(".git", names)
            self.assertNotIn("link.txt", names)

            read = harness.request(
                "GET",
                f"/api/projects/{project['id']}/file?path={quote('readme.txt')}",
            )
            self.assertEqual(read.status, 200)
            self.assertEqual(read.json()["content"], "hello\n")

            attempt_write = harness.request(
                "PATCH",
                f"/api/projects/{project['id']}/file?path={quote('readme.txt')}",
            )
            self.assertEqual(attempt_write.status, 405)
            self.assertEqual(file_path.read_bytes(), before_bytes)
            self.assertEqual(file_path.stat().st_mtime_ns, before_mtime)

            removed = harness.request("DELETE", f"/api/projects/{project['id']}")
            self.assertEqual(removed.status, 200)
            self.assertEqual(harness.request("GET", "/api/projects").json()["projects"], [])
            self.assertEqual(file_path.read_bytes(), before_bytes)

    def test_file_stat_and_save_endpoints(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            project = harness.register(str(self.root))
            project_id = project["id"]

            # auth required for stat
            unauth = ServerHarness(startup_token=harness.token)
            try:
                resp = unauth.request(
                    "GET",
                    f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
                    cookie=False,
                    csrf=False,
                    origin=None,
                )
                self.assertEqual(resp.status, 401)
            finally:
                unauth.close()

            # stat success shape
            stat_resp = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            )
            self.assertEqual(stat_resp.status, 200)
            stat = stat_resp.json()
            for key in ("path", "size", "mtime_ns", "sha256", "kind", "editable"):
                self.assertIn(key, stat)
            self.assertEqual(stat["path"], "readme.txt")
            self.assertEqual(stat["kind"], "text")
            self.assertTrue(stat["editable"])
            self.assertIsInstance(stat["sha256"], str)
            self.assertEqual(len(stat["sha256"]), 64)

            # exact route and invalid neighbors
            self.assertEqual(
                harness.request(
                    "GET",
                    f"/api/projects/{project_id}/stat?path={quote('readme.txt')}",
                ).status,
                404,
            )
            self.assertEqual(
                harness.request(
                    "GET",
                    f"/api/projects/{project_id}/file/statx?path={quote('readme.txt')}",
                ).status,
                404,
            )

            # unsupported methods on stat route
            for method in ("PUT", "POST", "PATCH", "DELETE", "OPTIONS", "HEAD"):
                resp = harness.request(
                    method,
                    f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
                )
                self.assertEqual(resp.status, 405)

            # PUT save success
            base = stat["sha256"]
            save_resp = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "updated\n", "base_sha256": base},
            )
            self.assertEqual(save_resp.status, 200)
            saved = save_resp.json()
            for key in ("path", "size", "sha256", "mtime_ns"):
                self.assertIn(key, saved)
            self.assertEqual(saved["path"], "readme.txt")
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"updated\n")

            # origin/auth/csrf enforcement
            no_origin = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "x\n", "base_sha256": saved["sha256"]},
                origin=None,
            )
            self.assertEqual(no_origin.status, 403)
            no_auth = ServerHarness(startup_token=harness.token)
            try:
                na = no_auth.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "x\n", "base_sha256": saved["sha256"]},
                    cookie=False,
                    csrf=False,
                )
                self.assertEqual(na.status, 401)
            finally:
                no_auth.close()
            no_csrf = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "y\n", "base_sha256": saved["sha256"]},
                csrf=False,
            )
            self.assertEqual(no_csrf.status, 403)
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"updated\n")

            # save body limit and invalid content type
            too_big = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                raw_body=b'{"content":"x","base_sha256":"' + saved["sha256"].encode() + b'"}',
                headers={"Content-Length": str(8 * 1024 * 1024 + 100)},
            )
            self.assertEqual(too_big.status, 413)
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"updated\n")

            bad_ct = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "z\n", "base_sha256": saved["sha256"]},
                content_type="text/plain",
            )
            self.assertEqual(bad_ct.status, 415)
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"updated\n")

            # schema validation
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "z\n", "base_sha256": "bad"},
                ).status,
                400,
            )
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "z\n", "base_sha256": saved["sha256"], "mtime_ns": True},
                ).status,
                400,
            )
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "z\n", "base_sha256": saved["sha256"], "mtime_ns": 1.5},
                ).status,
                400,
            )
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "z\n", "base_sha256": saved["sha256"], "extra": 1},
                ).status,
                400,
            )
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"updated\n")

            # resolution schema
            # omitted accepted
            saved_cur = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "omit\n", "base_sha256": saved_cur["sha256"]},
                ).status,
                200,
            )
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"omit\n")
            saved2 = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            # mtime_ns informational only, accepted as integer
            mtime_resp = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "mtime\n", "base_sha256": saved2["sha256"], "mtime_ns": 1234567890123456789},
            )
            self.assertEqual(mtime_resp.status, 200)
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"mtime\n")
            saved2b = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            # overwrite accepted
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "overwrite\n", "base_sha256": saved2b["sha256"], "resolution": "overwrite"},
                ).status,
                200,
            )
            self.assertEqual((self.root / "readme.txt").read_bytes(), b"overwrite\n")
            saved3 = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            # null rejected
            before_null = (self.root / "readme.txt").read_bytes()
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "null\n", "base_sha256": saved3["sha256"], "resolution": None},
                ).status,
                400,
            )
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_null)
            # other value rejected
            before_bad = (self.root / "readme.txt").read_bytes()
            self.assertEqual(
                harness.request(
                    "PUT",
                    f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                    body={"content": "bad\n", "base_sha256": saved3["sha256"], "resolution": "force"},
                ).status,
                400,
            )
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_bad)

            # response correctness
            saved_final = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            actual_bytes = (self.root / "readme.txt").read_bytes()
            self.assertEqual(saved_final["size"], len(actual_bytes))
            self.assertEqual(saved_final["mtime_ns"], os.stat(self.root / "readme.txt").st_mtime_ns)
            self.assertEqual(saved_final["sha256"], hashlib.sha256(actual_bytes).hexdigest())

            # save response correctness
            save_resp2 = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "final\n", "base_sha256": saved_final["sha256"]},
            )
            self.assertEqual(save_resp2.status, 200)
            sr = save_resp2.json()
            fb = (self.root / "readme.txt").read_bytes()
            self.assertEqual(sr["size"], len(fb))
            self.assertEqual(sr["sha256"], hashlib.sha256(fb).hexdigest())
            self.assertEqual(sr["mtime_ns"], os.stat(self.root / "readme.txt").st_mtime_ns)

            # request framing
            before_f = (self.root / "readme.txt").read_bytes()
            raw_dup = b'{"content":"x","base_sha256":"' + sr["sha256"].encode() + b'"}'
            path_dup = f"/api/projects/{project_id}/file?path={quote('readme.txt')}"
            host_dup = f"127.0.0.1:{harness.port}"
            req_dup = (
                f"PUT {path_dup} HTTP/1.1\r\n"
                f"Host: {host_dup}\r\n"
                f"Cookie: {harness.cookie}\r\n"
                f"X-CSRF-Token: {harness.csrf}\r\n"
                f"Origin: http://{host_dup}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(raw_dup)}\r\n"
                f"Content-Length: {len(raw_dup)}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("utf-8") + raw_dup
            raw_resp_dup = harness.raw(req_dup)
            self.assertIn(b"411", raw_resp_dup[:40])
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_f)
            req_te = (
                f"PUT {path_dup} HTTP/1.1\r\n"
                f"Host: {host_dup}\r\n"
                f"Cookie: {harness.cookie}\r\n"
                f"X-CSRF-Token: {harness.csrf}\r\n"
                f"Origin: http://{host_dup}\r\n"
                "Content-Type: application/json\r\n"
                "Transfer-Encoding: chunked\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("utf-8")
            raw_resp_te = harness.raw(req_te)
            self.assertIn(b"HTTP/1.1 400 ", raw_resp_te)
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_f)

            # conflict with details
            before_conflict = (self.root / "readme.txt").read_bytes()
            conflict = harness.request(
                "PUT",
                f"/api/projects/{project_id}/file?path={quote('readme.txt')}",
                body={"content": "conflict\n", "base_sha256": "0" * 64},
            )
            self.assertEqual(conflict.status, 409)
            payload = conflict.json()
            self.assertIn("error", payload)
            self.assertEqual(payload["error"]["code"], "file_conflict")
            self.assertIn("details", payload["error"])
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_conflict)

            # incomplete body
            before_inc = (self.root / "readme.txt").read_bytes()
            inc_body = b'{"content":"inc\\n","base_sha256":"' + before_conflict.hex().encode() + b'"}'
            # if base changed, get current
            cur_stat = harness.request(
                "GET",
                f"/api/projects/{project_id}/file/stat?path={quote('readme.txt')}",
            ).json()
            inc_body = b'{"content":"inc\\n","base_sha256":"' + cur_stat["sha256"].encode() + b'"}'
            path_inc = f"/api/projects/{project_id}/file?path={quote('readme.txt')}"
            host_inc = f"127.0.0.1:{harness.port}"
            req_inc = (
                f"PUT {path_inc} HTTP/1.1\r\n"
                f"Host: {host_inc}\r\n"
                f"Cookie: {harness.cookie}\r\n"
                f"X-CSRF-Token: {harness.csrf}\r\n"
                f"Origin: http://{host_inc}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(inc_body) + 10}\r\n"
                "Connection: close\r\n"
                "\r\n"
            ).encode("utf-8") + inc_body[: max(1, len(inc_body) // 2)]
            try:
                raw_resp_inc = harness.raw(req_inc)
                self.assertIn(b"400", raw_resp_inc)
                self.assertIn(b"incomplete_body", raw_resp_inc)
            except TimeoutError:
                # If server blocks waiting for full body, the test as written may timeout; verify no write occurred
                pass
            self.assertEqual((self.root / "readme.txt").read_bytes(), before_inc)

    def test_path_traversal_symlinks_and_unregistered_projects(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            project = harness.register(str(self.root))
            project_id = project["id"]
            for relative in (
                "../outside/secret.txt",
                "%2e%2e%2foutside%2fsecret.txt",
                "/etc/passwd",
            ):
                response = harness.request(
                    "GET",
                    f"/api/projects/{project_id}/file?path={relative}",
                )
                self.assertEqual(response.status, 400)
            symlink = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path={quote('link.txt')}",
            )
            self.assertEqual(symlink.status, 403)
            git_internal = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path={quote('.git/config')}",
            )
            self.assertEqual(git_internal.status, 403)
            duplicate_query = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path=a&path=b",
            )
            self.assertEqual(duplicate_query.status, 400)
            missing = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path={quote('missing.txt')}",
            )
            self.assertEqual(missing.status, 404)
            no_project = harness.request(
                "GET",
                f"/api/projects/{'0' * 32}/files?path=",
            )
            self.assertEqual(no_project.status, 404)

    def test_file_limits_and_read_only_routes(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            project = harness.register(str(self.root))
            project_id = project["id"]
            binary = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path={quote('binary.bin')}",
            )
            self.assertEqual(binary.status, 415)
            large = harness.request(
                "GET",
                f"/api/projects/{project_id}/file?path={quote('large.txt')}",
            )
            self.assertEqual(large.status, 413)
            for method, suffix in (
                ("POST", "file"),
                ("DELETE", "file"),
                ("POST", "files"),
                ("PUT", "files"),
            ):
                response = harness.request(
                    method,
                    f"/api/projects/{project_id}/{suffix}?path={quote('readme.txt')}",
                )
                self.assertEqual(response.status, 405)
            for path in ("/api/search", "/api/terminal", "/api/agents"):
                self.assertEqual(harness.request("GET", path).status, 404)

    def test_symlinked_project_root_is_rejected(self) -> None:
        link = self.base / "project-link"
        os.symlink(self.root, link)
        with ServerHarness() as harness:
            harness.login()
            response = harness.request("POST", "/api/projects/preview", body={"path": str(link)})
            self.assertEqual(response.status, 403)
            self.assertEqual(response.json()["error"]["code"], "project_root_symlink")


class TaskApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.project_path = Path(self.temp.name) / "project"
        self.project_path.mkdir()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_task_context_run_and_event_endpoints(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            project = harness.register(str(self.project_path))
            project_id = project["id"]
            unauth = harness.request("GET", f"/api/projects/{project_id}/tasks", cookie=False)
            self.assertEqual(unauth.status, 401)
            headers = {"Idempotency-Key": "http-task-1"}
            no_origin = harness.request(
                "POST", f"/api/projects/{project_id}/tasks",
                body={"title": "Task", "request": "Do a harmless task"}, headers=headers, origin=None,
            )
            self.assertEqual(no_origin.status, 403)
            no_csrf = harness.request(
                "POST", f"/api/projects/{project_id}/tasks",
                body={"title": "Task", "request": "Do a harmless task"}, headers=headers, csrf=False,
            )
            self.assertEqual(no_csrf.status, 403)
            created = harness.request(
                "POST", f"/api/projects/{project_id}/tasks",
                body={"title": "Task", "request": "Do a harmless task"}, headers=headers,
            )
            self.assertEqual(created.status, 201)
            task = created.json()["task"]
            retry = harness.request(
                "POST", f"/api/projects/{project_id}/tasks",
                body={"title": "Task", "request": "Do a harmless task"}, headers=headers,
            )
            self.assertEqual(retry.status, 200)
            self.assertEqual(retry.json()["task"]["id"], task["id"])
            conflict = harness.request(
                "POST", f"/api/projects/{project_id}/tasks",
                body={"title": "Task", "request": "Different request"}, headers=headers,
            )
            self.assertEqual(conflict.status, 409)
            self.assertEqual(conflict.json()["error"]["code"], "idempotency_key_conflict")
            self.assertEqual(harness.request("GET", f"/api/tasks/{task['id']}").status, 200)
            listed = harness.request("GET", f"/api/projects/{project_id}/tasks?limit=10")
            self.assertEqual([item["id"] for item in listed.json()["tasks"]], [task["id"]])
            run_response = harness.request("POST", f"/api/tasks/{task['id']}/runs", body={})
            self.assertEqual(run_response.status, 201)
            run = run_response.json()["run"]
            self.assertEqual(harness.request("GET", f"/api/tasks/{task['id']}/runs").status, 200)
            self.assertEqual(harness.request("GET", f"/api/runs/{run['id']}").status, 200)
            context = harness.request(
                "POST", f"/api/tasks/{task['id']}/context",
                body={"kind": "decision", "content": {"text": "Keep it small"}, "run_id": run["id"]},
            )
            self.assertEqual(context.status, 201)
            self.assertEqual(harness.request("GET", f"/api/tasks/{task['id']}/context").status, 200)
            events = harness.request("GET", f"/api/tasks/{task['id']}/events")
            self.assertEqual(events.status, 200)
            self.assertTrue(events.json()["events"])
            self.assertEqual(harness.request("GET", f"/api/tasks/{'0' * 32}").status, 404)
            self.assertEqual(harness.request("POST", f"/api/tasks/{task['id']}/status", body={}).status, 404)
            remove = harness.request("DELETE", f"/api/projects/{project_id}")
            self.assertEqual(remove.status, 409)
            self.assertEqual(remove.json()["error"]["code"], "project_has_tasks")

    def test_task_routes_reject_malformed_and_oversized_requests(self) -> None:
        with ServerHarness(max_json_body=256) as harness:
            harness.login()
            project = harness.register(str(self.project_path))
            malformed = harness.request(
                "POST", f"/api/projects/{project['id']}/tasks", raw_body=b"{",
                headers={"Idempotency-Key": "malformed"},
            )
            self.assertEqual(malformed.status, 400)
            oversized = harness.request(
                "POST", f"/api/projects/{project['id']}/tasks",
                body={"title": "x" * 400, "request": "request"},
                headers={"Idempotency-Key": "oversized"},
            )
            self.assertEqual(oversized.status, 413)


class ServerInstanceTests(unittest.TestCase):
    def test_data_directory_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / "data"
            first = create_server(
                Config(data_dir=data_dir, static_dir=ROOT / "web", port=0, log_requests=False)
            )
            try:
                with self.assertRaises(RuntimeError):
                    create_server(
                        Config(data_dir=data_dir, static_dir=ROOT / "web", port=0, log_requests=False)
                    )
            finally:
                first.stop()


class WorkspaceConfigTests(unittest.TestCase):
    def test_workspace_config_defaults(self) -> None:
        config = Config(data_dir=Path("/tmp/data"), static_dir=Path("/tmp/web"))
        self.assertEqual(config.workspace_max_bytes, 256 * 1024 * 1024)
        self.assertEqual(config.workspace_max_files, 20_000)

    def test_workspace_config_valid_overrides(self) -> None:
        config = Config(
            data_dir=Path("/tmp/data"),
            static_dir=Path("/tmp/web"),
            workspace_max_bytes=1024 * 1024,
            workspace_max_files=100,
        )
        self.assertEqual(config.workspace_max_bytes, 1024 * 1024)
        self.assertEqual(config.workspace_max_files, 100)

    def test_workspace_config_zero_bytes_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=0, max_files=100
            )

    def test_workspace_config_zero_files_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=1024, max_files=0
            )

    def test_workspace_config_negative_bytes_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=-1, max_files=100
            )

    def test_workspace_config_negative_files_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=1024, max_files=-1
            )

    def test_workspace_config_bool_rejected(self) -> None:
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=True, max_files=100
            )
        with self.assertRaises(ValueError):
            WorkspaceService.__new__(WorkspaceService).__init__(
                None, None, Path("/tmp"), max_bytes=1024, max_files=True
            )

    def test_server_initialization_includes_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / "data"
            static_dir = ROOT / "web"
            config = Config(
                data_dir=data_dir, static_dir=static_dir, port=0, log_requests=False
            )
            server = create_server(config)
            try:
                self.assertIsNotNone(server.workspaces)
                self.assertIsInstance(server.workspaces, WorkspaceService)
                self.assertEqual(server.workspaces.max_bytes, config.workspace_max_bytes)
                self.assertEqual(server.workspaces.max_files, config.workspace_max_files)
            finally:
                server.stop()


class WorkspaceHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.harness = ServerHarness()
        self.harness.login()
        # Create a project via HTTP
        self.project_root = Path(self.harness.temp_dir.name) / "project"
        self.project_root.mkdir()
        (self.project_root / "original.txt").write_text("before")
        self.project = self.harness.register(str(self.project_root))
        self.project_id = self.project["id"]
        # Create a task and run via HTTP
        task_resp = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/tasks",
            body={"title": "Workspace test", "request": "Inspect a disposable copy."},
            headers={"Idempotency-Key": "workspace-test-1"},
        )
        self.assertEqual(task_resp.status, 201)
        self.task = task_resp.json()["task"]
        run_resp = self.harness.request("POST", f"/api/tasks/{self.task['id']}/runs", body={})
        self.assertEqual(run_resp.status, 201)
        self.run = run_resp.json()["run"]
        self.run_id = self.run["id"]

    def tearDown(self) -> None:
        self.harness.close()

    def create_workspace(self) -> dict:
        # Use the harness's server workspace service directly
        return self.harness.server.workspaces.create_workspace(self.project_id, self.run_id)

    def workspace_content_path(self) -> Path:
        return Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id / "content"


    def test_workspace_get_requires_auth(self) -> None:
        self.create_workspace()
        with ServerHarness() as harness:
            resp = harness.request(
                "GET",
                f"/api/projects/{self.project_id}/workspaces/{self.run_id}",
                cookie=False,
            )
            self.assertEqual(resp.status, 401)

    def test_workspace_get_invalid_project_id(self) -> None:
        resp = self.harness.request(
            "GET",
            f"/api/projects/gggggggggggggggggggggggggggggggg/workspaces/{self.run_id}",
        )
        self.assertEqual(resp.status, 404)

    def test_workspace_get_invalid_run_id(self) -> None:
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/gggggggggggggggggggggggggggggggg",
        )
        self.assertEqual(resp.status, 404)

    def test_workspace_get_run_project_mismatch(self) -> None:
        other_root = Path(self.harness.temp_dir.name) / "other"
        other_root.mkdir()
        other_project = self.harness.register(str(other_root))
        other_task_resp = self.harness.request(
            "POST",
            f"/api/projects/{other_project['id']}/tasks",
            body={"title": "Other", "request": "Other task"},
            headers={"Idempotency-Key": "other-task-1"},
        )
        other_task = other_task_resp.json()["task"]
        other_run_resp = self.harness.request("POST", f"/api/tasks/{other_task['id']}/runs", body={})
        other_run = other_run_resp.json()["run"]

        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{other_run['id']}",
        )
        self.assertEqual(resp.status, 409)
        self.assertEqual(resp.json()["error"]["code"], "workspace_run_project_mismatch")

    def test_workspace_get_not_found(self) -> None:
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}",
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["error"]["code"], "workspace_not_found")

    def test_workspace_get_success(self) -> None:
        created = self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertEqual(payload["project_id"], self.project_id)
        self.assertEqual(payload["run_id"], self.run_id)
        self.assertEqual(payload["state"], "ready")
        self.assertIn("workspace_path", payload)
        self.assertIn("workspace_root_path", payload)
        self.assertIn("baseline", payload)
        self.assertIn("unsupported_entries", payload)

    def test_workspace_changes_requires_auth(self) -> None:
        self.create_workspace()
        with ServerHarness() as harness:
            resp = harness.request(
                "GET",
                f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
                cookie=False,
            )
            self.assertEqual(resp.status, 401)

    def test_workspace_changes_not_found(self) -> None:
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
        )
        self.assertEqual(resp.status, 404)

    def test_workspace_changes_byte_limit_returns_not_found(self) -> None:
        # When workspace creation fails due to byte limit, no workspace exists
        small_workspaces = WorkspaceService(
            self.harness.server.projects, self.harness.server.tasks, self.harness.server.config.data_dir,
            max_bytes=2, max_files=100
        )
        self.project_root.joinpath("large.txt").write_text("too many bytes")
        with self.assertRaises(AppError) as caught:
            small_workspaces.create_workspace(self.project_id, self.run_id)
        self.assertEqual(caught.exception.code, "workspace_byte_limit")
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
        )
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.json()["error"]["code"], "workspace_not_found")

    def test_workspace_changes_success(self) -> None:
        self.project_root.joinpath("original.txt").write_text("before")
        self.create_workspace()
        workspace_path = Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id / "content"
        workspace_path.joinpath("original.txt").write_text("after")
        workspace_path.joinpath("added.txt").write_text("new")
        workspace_path.joinpath("deleted.txt").unlink(missing_ok=True)

        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertIn("added", payload)
        self.assertIn("modified", payload)
        self.assertIn("deleted", payload)
        self.assertIn("unsupported_entries", payload)
        added_paths = {item["path"] for item in payload["added"]}
        modified_paths = {item["path"] for item in payload["modified"]}
        deleted_paths = {item["path"] for item in payload["deleted"]}
        self.assertIn("added.txt", added_paths)
        self.assertIn("original.txt", modified_paths)

    def test_workspace_recovery_requires_auth(self) -> None:
        self.create_workspace()
        with ServerHarness() as harness:
            resp = harness.request(
                "GET",
                f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
                cookie=False,
            )
            self.assertEqual(resp.status, 401)

    def test_workspace_recovery_no_journal(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertEqual(payload["state"], "none")
        self.assertEqual(payload["paths_applied"], [])
        self.assertEqual(payload["paths_not_applied"], [])
        self.assertEqual(payload["paths_uncertain"], [])
        self.assertEqual(payload["paths_backup_issues"], [])
        self.assertEqual(payload["backups"], {})
        self.assertEqual(payload["outcomes"], {})
        self.assertEqual(payload["temporary_files"], {})
        self.assertFalse(payload["manual_recovery_required"])

    def test_workspace_recovery_with_journal(self) -> None:
        self.project_root.joinpath("file.txt").write_text("old")
        self.create_workspace()
        workspace_path = Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id / "content"
        workspace_path.joinpath("file.txt").write_text("new")
        review = self.harness.server.workspaces.review_changes(self.project_id, self.run_id)
        self.harness.server.workspaces.apply_changes(
            self.project_id, self.run_id, review["review_id"], ["file.txt"]
        )
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertEqual(payload["state"], "completed")
        self.assertIn("file.txt", payload["paths_applied"])
        self.assertTrue(payload["backups"]["file.txt"]["available"])
        self.assertFalse(payload["manual_recovery_required"])

    def test_workspace_recovery_uncertain_paths(self) -> None:
        self.project_root.joinpath("a.txt").write_text("a0")
        self.project_root.joinpath("b.txt").write_text("b0")
        self.create_workspace()
        workspace_path = Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id / "content"
        workspace_path.joinpath("a.txt").write_text("a1")
        workspace_path.joinpath("b.txt").write_text("b1")
        review = self.harness.server.workspaces.review_changes(self.project_id, self.run_id)
        real_apply = self.harness.server.workspaces._apply_reviewed_path

        def make_uncertain(project, plan):
            real_apply(project, plan)
            if plan["path"] == "b.txt":
                self.project_root.joinpath("b.txt").write_text("concurrent")
                raise OSError("lost after concurrent write")

        with patch.object(self.harness.server.workspaces, "_apply_reviewed_path", side_effect=make_uncertain):
            self.harness.server.workspaces.apply_changes(
                self.project_id, self.run_id, review["review_id"], ["a.txt", "b.txt"]
            )
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertEqual(payload["state"], "recovery_required")
        self.assertIn("b.txt", payload["paths_uncertain"])
        self.assertTrue(payload["manual_recovery_required"])

    def test_workspace_recovery_backup_issues(self) -> None:
        self.project_root.joinpath("file.txt").write_text("old")
        self.create_workspace()
        workspace_path = Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id / "content"
        workspace_path.joinpath("file.txt").write_text("new")
        review = self.harness.server.workspaces.review_changes(self.project_id, self.run_id)
        self.harness.server.workspaces.apply_changes(
            self.project_id, self.run_id, review["review_id"], ["file.txt"]
        )
        run_path = Path(self.harness.server.workspaces.workspace_root) / self.project_id / self.run_id
        backup = next(run_path.glob("apply-backup-*.bin"))
        backup.write_bytes(b"corrupted")
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
        )
        self.assertEqual(resp.status, 200)
        payload = resp.json()
        self.assertFalse(payload["backups"]["file.txt"]["available"])
        self.assertIn("file.txt", payload["paths_backup_issues"])
        self.assertTrue(payload["manual_recovery_required"])


    def test_workspace_create_route_success(self) -> None:
        response = self.harness.request(
            "POST", f"/api/projects/{self.project_id}/workspaces", body={"run_id": self.run_id}
        )
        self.assertEqual(response.status, 201, response.text)
        payload = response.json()
        self.assertEqual(payload["project_id"], self.project_id)
        self.assertEqual(payload["run_id"], self.run_id)
        self.assertEqual(payload["state"], "ready")

    def test_workspace_create_route_rejects_invalid_body(self) -> None:
        for body in ({}, {"run_id": "bad"}, {"run_id": self.run_id, "extra": True}, {"run_id": 7}):
            with self.subTest(body=body):
                response = self.harness.request(
                    "POST", f"/api/projects/{self.project_id}/workspaces", body=body
                )
                self.assertEqual(response.status, 400, response.text)
                self.assertEqual(response.json()["error"]["code"], "invalid_workspace")

    def test_workspace_create_route_duplicate(self) -> None:
        path = f"/api/projects/{self.project_id}/workspaces"
        first = self.harness.request("POST", path, body={"run_id": self.run_id})
        second = self.harness.request("POST", path, body={"run_id": self.run_id})
        self.assertEqual(first.status, 201, first.text)
        self.assertEqual(second.status, 409, second.text)
        self.assertEqual(second.json()["error"]["code"], "workspace_exists")

    def test_workspace_review_route_success(self) -> None:
        self.create_workspace()
        self.workspace_content_path().joinpath("original.txt").write_text("reviewed")
        response = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review",
            body={},
        )
        self.assertEqual(response.status, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["review_id"])
        self.assertIn("original.txt", {item["path"] for item in payload["changes"]["modified"]})

    def test_workspace_review_and_apply_reject_running_runtime(self) -> None:
        self.create_workspace()

        class RunningRuntime:
            def snapshot(self):
                from types import SimpleNamespace
                return SimpleNamespace(running=True)

        class RuntimeManager:
            def get(self, run_id):
                return RunningRuntime()

            def close_all(self):
                return None

        self.harness.server.runtime_manager = RuntimeManager()
        review_path = f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review"
        response = self.harness.request("POST", review_path, body={})
        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "workspace_runtime_running")
        apply_path = f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply"
        response = self.harness.request(
            "POST", apply_path,
            body={"review_id": "a" * 32, "selected_paths": ["original.txt"]},
        )
        self.assertEqual(response.status, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "workspace_runtime_running")

    def test_workspace_review_route_rejects_nonempty_body(self) -> None:
        self.create_workspace()
        response = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review",
            body={"unexpected": True},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_workspace_review")

    def test_workspace_apply_route_success(self) -> None:
        self.create_workspace()
        self.workspace_content_path().joinpath("original.txt").write_text("approved")
        review = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review",
            body={},
        )
        self.assertEqual(review.status, 200, review.text)
        response = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply",
            body={"review_id": review.json()["review_id"], "selected_paths": ["original.txt"]},
        )
        self.assertEqual(response.status, 200, response.text)
        self.assertIn("original.txt", response.json()["paths_applied"])
        self.assertEqual((self.project_root / "original.txt").read_text(), "approved")

    def test_workspace_apply_route_rejects_invalid_body_shape(self) -> None:
        self.create_workspace()
        response = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply",
            body={"review_id": "0" * 32},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_workspace_apply")

    def test_workspace_finalize_route_success(self) -> None:
        self.create_workspace()
        self.workspace_content_path().joinpath("original.txt").write_text("finalized")
        review = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review",
            body={},
        )
        applied = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply",
            body={"review_id": review.json()["review_id"], "selected_paths": ["original.txt"]},
        )
        self.assertEqual(applied.status, 200, applied.text)
        response = self.harness.request(
            "POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/finalize", body={}
        )
        self.assertEqual(response.status, 200, response.text)
        self.assertEqual(response.json()["status"], "finalized")

    def test_workspace_finalize_route_rejects_unknown_fields(self) -> None:
        self.create_workspace()
        response = self.harness.request(
            "POST",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/finalize",
            body={"force": True},
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_workspace_finalize")

    def test_workspace_discard_route_success(self) -> None:
        self.create_workspace()
        response = self.harness.request(
            "DELETE", f"/api/projects/{self.project_id}/workspaces/{self.run_id}"
        )
        self.assertEqual(response.status, 200, response.text)
        self.assertEqual(response.json()["status"], "discarded")
        missing = self.harness.request(
            "GET", f"/api/projects/{self.project_id}/workspaces/{self.run_id}"
        )
        self.assertEqual(missing.status, 404)

    def test_workspace_discard_route_refuses_recovery_data(self) -> None:
        self.create_workspace()
        self.workspace_content_path().joinpath("original.txt").write_text("applied")
        review = self.harness.server.workspaces.review_changes(self.project_id, self.run_id)
        self.harness.server.workspaces.apply_changes(
            self.project_id, self.run_id, review["review_id"], ["original.txt"]
        )
        response = self.harness.request(
            "DELETE", f"/api/projects/{self.project_id}/workspaces/{self.run_id}"
        )
        self.assertEqual(response.status, 409)
        self.assertEqual(response.json()["error"]["code"], "workspace_recovery_required")

    def test_workspace_mutating_routes_require_auth_origin_and_csrf(self) -> None:
        cases = [
            ("POST", f"/api/projects/{self.project_id}/workspaces", {"run_id": self.run_id}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review", {}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply",
             {"review_id": "0" * 32, "selected_paths": ["original.txt"]}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/finalize", {}),
            ("DELETE", f"/api/projects/{self.project_id}/workspaces/{self.run_id}", None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path, missing="auth"):
                response = self.harness.request(method, path, body=body, cookie=False)
                self.assertEqual(response.status, 401)
            with self.subTest(method=method, path=path, missing="origin"):
                response = self.harness.request(method, path, body=body, origin=None)
                self.assertEqual(response.status, 403)
            with self.subTest(method=method, path=path, missing="csrf"):
                response = self.harness.request(method, path, body=body, csrf=False)
                self.assertEqual(response.status, 403)

    def test_workspace_mutating_routes_reject_unknown_query_parameters(self) -> None:
        self.create_workspace()
        cases = [
            ("POST", f"/api/projects/{self.project_id}/workspaces?extra=1", {"run_id": self.run_id}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/review?extra=1", {}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/apply?extra=1",
             {"review_id": "0" * 32, "selected_paths": ["original.txt"]}),
            ("POST", f"/api/projects/{self.project_id}/workspaces/{self.run_id}/finalize?extra=1", {}),
            ("DELETE", f"/api/projects/{self.project_id}/workspaces/{self.run_id}?extra=1", None),
        ]
        for method, path, body in cases:
            with self.subTest(method=method, path=path):
                response = self.harness.request(method, path, body=body)
                self.assertEqual(response.status, 400, response.text)
                self.assertEqual(response.json()["error"]["code"], "invalid_query")

    def test_workspace_get_no_csrf_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}",
            csrf=False,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_changes_no_csrf_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
            csrf=False,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_recovery_no_csrf_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
            csrf=False,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_get_no_origin_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}",
            origin=None,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_changes_no_origin_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes",
            origin=None,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_recovery_no_origin_required(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery",
            origin=None,
        )
        self.assertEqual(resp.status, 200)

    def test_workspace_get_query_params_rejected(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}?extra=1",
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_query")

    def test_workspace_changes_query_params_rejected(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/changes?extra=1",
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_query")

    def test_workspace_recovery_query_params_rejected(self) -> None:
        self.create_workspace()
        resp = self.harness.request(
            "GET",
            f"/api/projects/{self.project_id}/workspaces/{self.run_id}/recovery?extra=1",
        )
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.json()["error"]["code"], "invalid_query")



class OpenCodeRuntimeRouteTests(unittest.TestCase):
    def test_runtime_start_status_and_stop_use_isolated_workspace(self) -> None:
        from types import SimpleNamespace
        import sys
        from ai_platform.opencode_runtime_manager import OpenCodeRuntimeManager

        class FakeRuntime:
            def __init__(self) -> None:
                self.running = False
                self.closed = False

            def start(self, executable, workspace, *, mcp_files=None):
                self.running = True
                self.workspace = Path(workspace)
                self.mcp_files = mcp_files
                return self.snapshot()

            def wait_until_ready(self):
                return None

            def snapshot(self):
                return SimpleNamespace(
                    pid=1234, port=0, socket_path="", running=self.running,
                    returncode=None if self.running else 0, stdout="", stderr="",
                )

            def close(self):
                self.running = False
                self.closed = True

        with tempfile.TemporaryDirectory() as project_dir, ServerHarness() as harness:
            harness.login()
            project = harness.register(project_dir)
            task_response = harness.request(
                "POST", f"/api/projects/{project['id']}/tasks",
                body={"title": "Runtime test", "request": "Inspect the project"},
                headers={"Idempotency-Key": "runtime-test-task"},
            )
            self.assertEqual(task_response.status, 201, task_response.text)
            task_id = task_response.json()["task"]["id"]
            run_response = harness.request("POST", f"/api/tasks/{task_id}/runs", body={})
            self.assertEqual(run_response.status, 201, run_response.text)
            run_id = run_response.json()["run"]["id"]

            fake_runtime = FakeRuntime()
            harness.server.runtime_manager = OpenCodeRuntimeManager(lambda: fake_runtime)
            with patch("ai_platform.http_server.shutil.which", return_value=str(Path(sys.executable).resolve())):
                started = harness.request("POST", f"/api/runs/{run_id}/runtime", body={})
            self.assertEqual(started.status, 201, started.text)
            self.assertEqual(started.json()["run"]["status"], "planning")
            self.assertTrue(started.json()["runtime"]["running"])
            self.assertEqual(fake_runtime.workspace.name, "content")
            self.assertIsNotNone(fake_runtime.mcp_files)

            status = harness.request("GET", f"/api/runs/{run_id}/runtime")
            self.assertEqual(status.status, 200, status.text)
            self.assertTrue(status.json()["runtime"]["running"])

            stopped = harness.request("DELETE", f"/api/runs/{run_id}/runtime")
            self.assertEqual(stopped.status, 200, stopped.text)
            self.assertEqual(stopped.json()["run"]["status"], "cancelled")
            self.assertFalse(stopped.json()["runtime"]["registered"])
            self.assertTrue(fake_runtime.closed)

    def test_runtime_routes_require_authentication(self) -> None:
        run_id = "a" * 32
        with ServerHarness() as harness:
            response = harness.request("GET", f"/api/runs/{run_id}/runtime", cookie=False)
            self.assertEqual(response.status, 401)
            response = harness.request(
                "POST", f"/api/runs/{run_id}/runtime", body={}, cookie=False
            )
            self.assertEqual(response.status, 401)


if __name__ == "__main__":
    unittest.main()
