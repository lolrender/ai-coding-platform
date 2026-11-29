from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ai_platform.security import (
    AppError,
    SessionStore,
    canonical_project_path,
    relative_parts,
    validate_host,
    validate_origin,
)

from tests import ServerHarness


class ValidationTests(unittest.TestCase):
    def test_host_validation(self) -> None:
        validate_host("127.0.0.1:8765", 8765)
        validate_host("localhost:8765", 8765)
        with self.assertRaises(AppError):
            validate_host(None, 8765)
        with self.assertRaises(AppError):
            validate_host("127.0.0.1", 8765)
        with self.assertRaises(AppError):
            validate_host("evil.example:8765", 8765)
        with self.assertRaises(AppError):
            validate_host("127.0.0.1:9999", 8765)
        with self.assertRaises(AppError):
            validate_host("127.0.0.1:8765,evil.example:8765", 8765)

    def test_origin_validation(self) -> None:
        validate_origin("http://127.0.0.1:8765", 8765)
        validate_origin("http://localhost:8765", 8765)
        for origin in (
            None,
            "null",
            "https://127.0.0.1:8765",
            "http://127.0.0.1:9999",
            "http://127.0.0.1:8765/path",
            "http://evil.example:8765",
            "http://127.0.0.1",
        ):
            with self.assertRaises(AppError):
                validate_origin(origin, 8765)

    def test_relative_parts(self) -> None:
        self.assertEqual(relative_parts("", 100), ())
        self.assertEqual(relative_parts("src/app.py", 100), ("src", "app.py"))
        for value in ("../secret", "/etc/passwd", "src//app.py", "./app.py", "a/./b", "a/../b"):
            with self.assertRaises(AppError):
                relative_parts(value, 100)
        with self.assertRaises(AppError):
            relative_parts(".git/config", 100)
        with self.assertRaises(AppError):
            relative_parts("a" * 101, 100)
        with self.assertRaises(AppError):
            relative_parts("bad\x00path", 100)

    def test_canonical_project_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            root.mkdir()
            canonical = canonical_project_path(str(root))
            self.assertEqual(canonical, root.resolve())
            link = Path(temp) / "link"
            os.symlink(root, link)
            with self.assertRaises(AppError):
                canonical_project_path(str(link))
            with self.assertRaises(AppError):
                canonical_project_path("relative/path")
            with self.assertRaises(AppError):
                canonical_project_path("/")
            with self.assertRaises(AppError):
                canonical_project_path("/proc")
            with self.assertRaises(AppError):
                canonical_project_path(str(Path(temp) / "missing"))
            file_path = Path(temp) / "file.txt"
            file_path.write_text("x", encoding="utf-8")
            with self.assertRaises(AppError):
                canonical_project_path(str(file_path))


class SessionStoreTests(unittest.TestCase):
    def test_startup_token_is_single_use(self) -> None:
        store = SessionStore("startup-token", 600, 3600, 1800)
        session = store.exchange_startup_token("startup-token")
        self.assertTrue(session.session_id)
        with self.assertRaises(AppError) as caught:
            store.exchange_startup_token("startup-token")
        self.assertEqual(caught.exception.status, 401)

    def test_wrong_token_does_not_consume_valid_token(self) -> None:
        store = SessionStore("startup-token", 600, 3600, 1800)
        with self.assertRaises(AppError):
            store.exchange_startup_token("wrong")
        session = store.exchange_startup_token("startup-token")
        self.assertIsNotNone(store.get(session.session_id))

    def test_expired_startup_token(self) -> None:
        store = SessionStore("startup-token", -1, 3600, 1800)
        with self.assertRaises(AppError):
            store.exchange_startup_token("startup-token")

    def test_session_expiry_and_csrf(self) -> None:
        store = SessionStore("startup-token", 600, 3600, -1)
        session = store.exchange_startup_token("startup-token")
        self.assertIsNone(store.get(session.session_id))
        self.assertFalse(store.valid(session.session_id))
        store = SessionStore("startup-token", 600, 3600, 1800)
        session = store.exchange_startup_token("startup-token")
        self.assertTrue(store.valid(session.session_id))
        self.assertTrue(store.csrf_matches(session, session.csrf_token))
        self.assertFalse(store.csrf_matches(session, "wrong"))

    def test_cookie_flags(self) -> None:
        store = SessionStore("startup-token", 600, 3600, 1800)
        session = store.exchange_startup_token("startup-token")
        cookie = store.cookie_header(session)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        self.assertIn("Max-Age=3600", cookie)


class HttpSecurityTests(unittest.TestCase):
    def test_loopback_binding_and_security_headers(self) -> None:
        with ServerHarness() as harness:
            self.assertEqual(harness.server.server_address[0], "127.0.0.1")
            response = harness.request("GET", "/")
            self.assertEqual(response.status, 200)
            self.assertIn("content-security-policy", response.headers)
            self.assertIn("default-src 'none'", response.headers["content-security-policy"])
            self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(response.headers.get("x-frame-options"), "DENY")
            self.assertEqual(response.headers.get("cache-control"), "no-store")
            self.assertNotIn("Python", response.headers.get("server", ""))

    def test_unauthenticated_api_and_sse_are_rejected(self) -> None:
        with ServerHarness() as harness:
            self.assertEqual(harness.request("GET", "/api/bootstrap").status, 401)
            self.assertEqual(harness.request("GET", "/api/projects").status, 401)
            connection, response = harness.open_sse()
            try:
                self.assertEqual(response.status, 401)
                response.read()
            finally:
                connection.close()

    def test_login_cookie_and_single_use_token(self) -> None:
        with ServerHarness() as harness:
            response = harness.request(
                "POST",
                "/api/auth/check",
                body={"token": harness.token},
                csrf=False,
            )
            self.assertEqual(response.status, 200)
            cookie = response.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=Strict", cookie)
            self.assertNotIn("Secure", cookie)
            second = harness.request(
                "POST",
                "/api/auth/check",
                body={"token": harness.token},
                csrf=False,
            )
            self.assertEqual(second.status, 401)
            self.assertEqual(second.json()["error"]["code"], "startup_token_unavailable")

    def test_wrong_token_rejected(self) -> None:
        with ServerHarness() as harness:
            for token in ("wrong", "é", "\ud800"):
                response = harness.request(
                    "POST",
                    "/api/auth/check",
                    body={"token": token},
                    csrf=False,
                )
                self.assertEqual(response.status, 401)
                self.assertEqual(response.json()["error"]["code"], "invalid_startup_token")
            harness.login()

    def test_csrf_is_required(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            missing = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                csrf=False,
            )
            self.assertEqual(missing.status, 403)
            self.assertEqual(missing.json()["error"]["code"], "csrf_rejected")
            wrong = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                headers={"X-CSRF-Token": "wrong"},
            )
            self.assertEqual(wrong.status, 403)

    def test_origin_is_required_and_restricted(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            missing = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                origin=None,
            )
            self.assertEqual(missing.status, 403)
            bad = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                origin="http://evil.example",
            )
            self.assertEqual(bad.status, 403)
            localhost = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                origin=f"http://localhost:{harness.port}",
            )
            self.assertEqual(localhost.status, 200)

    def test_host_header_is_required_and_restricted(self) -> None:
        with ServerHarness() as harness:
            response = harness.request("GET", "/", host="evil.example:8765")
            self.assertEqual(response.status, 403)
            payload = (
                b"GET / HTTP/1.1\r\n"
                b"User-Agent: test\r\n"
                b"\r\n"
            )
            raw = harness.raw(payload)
            self.assertIn(b" 400 ", raw.split(b"\r\n", 1)[0])

    def test_request_limits_and_parsing(self) -> None:
        with ServerHarness() as harness:
            harness.login()
            oversized = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "a" * 70000},
            )
            self.assertEqual(oversized.status, 413)
            long_url = harness.request("GET", "/" + "a" * 9000)
            self.assertEqual(long_url.status, 414)
            bad_target = harness.raw(
                (
                    f"GET http://[ HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{harness.port}\r\n"
                    "\r\n"
                ).encode()
            )
            self.assertIn(b" 400 ", bad_target.split(b"\r\n", 1)[0])
            self.assertIn(b"invalid_request_target", bad_target)
            wrong_type = harness.request(
                "POST",
                "/api/projects/preview",
                body={"path": "/tmp"},
                content_type="text/plain",
            )
            self.assertEqual(wrong_type.status, 415)
            malformed = harness.request(
                "POST",
                "/api/projects/preview",
                raw_body=b"{",
            )
            self.assertEqual(malformed.status, 400)
            no_length = harness.raw(
                (
                    f"POST /api/auth/check HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{harness.port}\r\n"
                    f"Origin: http://127.0.0.1:{harness.port}\r\n"
                    "Content-Type: application/json\r\n"
                    "\r\n"
                    "{}"
                ).encode()
            )
            self.assertIn(b" 411 ", no_length.split(b"\r\n", 1)[0])
            chunked = harness.raw(
                (
                    f"POST /api/auth/check HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{harness.port}\r\n"
                    f"Origin: http://127.0.0.1:{harness.port}\r\n"
                    "Content-Type: application/json\r\n"
                    "Transfer-Encoding: chunked\r\n"
                    "\r\n"
                    "0\r\n\r\n"
                ).encode()
            )
            self.assertIn(b" 400 ", chunked.split(b"\r\n", 1)[0])


if __name__ == "__main__":
    unittest.main()
