from __future__ import annotations

import unittest
from pathlib import Path

from ai_platform.config import Config
from ai_platform.http_server import PlatformRequestHandler
from ai_platform.security import AppError

from tests import ServerHarness


class _ErrorSink:
    def __init__(self) -> None:
        self._response_started = False
        self.sent: tuple[int, dict[str, object]] | None = None

    def _send_json(self, status: int, payload: dict[str, object]) -> None:
        self.sent = (status, payload)


class ConfigurationDefaultTests(unittest.TestCase):
    def test_existing_limits_remain_and_new_defaults_are_present(self) -> None:
        config = Config(data_dir=Path("/tmp/ai-platform-data"), static_dir=Path("/tmp/ai-platform-web"))

        self.assertEqual(config.max_json_body, 64 * 1024)
        self.assertEqual(config.max_url_length, 8 * 1024)
        self.assertEqual(config.max_path_length, 4 * 1024)
        self.assertEqual(config.max_file_bytes, 1024 * 1024)
        self.assertEqual(config.max_dir_entries, 2000)
        self.assertEqual(config.max_sse_clients, 4)

        self.assertEqual(config.max_save_body, 8 * 1024 * 1024)
        self.assertEqual(config.max_git_status_entries, 2000)
        self.assertEqual(config.max_git_log_entries, 50)
        self.assertEqual(config.max_diff_files, 500)
        self.assertEqual(config.max_diff_bytes, 512 * 1024)
        self.assertEqual(config.max_git_output_bytes, 4 * 1024 * 1024)
        self.assertEqual(config.max_git_config_bytes, 256 * 1024)
        self.assertEqual(config.max_git_config_entries, 2000)
        self.assertEqual(config.git_timeout_seconds, 15.0)


class AppErrorCompatibilityTests(unittest.TestCase):
    def test_existing_constructor_omits_details(self) -> None:
        error = AppError(400, "invalid_request", "Invalid request.")

        self.assertEqual(error.status, 400)
        self.assertEqual(error.code, "invalid_request")
        self.assertEqual(error.message, "Invalid request.")
        self.assertIsNone(error.details)

    def test_explicit_details_are_preserved(self) -> None:
        details = {"current_sha256": "abc123"}
        error = AppError(409, "file_conflict", "File changed.", details)

        self.assertIs(error.details, details)


class ErrorSerializationTests(unittest.TestCase):
    def test_http_error_without_details_keeps_m1_shape(self) -> None:
        with ServerHarness() as harness:
            response = harness.request("GET", "/api/bootstrap", cookie=False)

        self.assertEqual(response.status, 401)
        self.assertEqual(
            response.json(),
            {"error": {"code": "authentication_required", "message": "Log in with the startup token."}},
        )

    def test_send_error_includes_only_present_details(self) -> None:
        without_details = _ErrorSink()
        PlatformRequestHandler._send_error(
            without_details,
            AppError(400, "invalid_request", "Invalid request."),
        )
        self.assertEqual(
            without_details.sent,
            (400, {"error": {"code": "invalid_request", "message": "Invalid request."}}),
        )

        with_details = _ErrorSink()
        PlatformRequestHandler._send_error(
            with_details,
            AppError(409, "file_conflict", "File changed.", {"current_sha256": "abc123"}),
        )
        self.assertEqual(
            with_details.sent,
            (
                409,
                {
                    "error": {
                        "code": "file_conflict",
                        "message": "File changed.",
                        "details": {"current_sha256": "abc123"},
                    }
                },
            ),
        )

        with_empty_details = _ErrorSink()
        PlatformRequestHandler._send_error(
            with_empty_details,
            AppError(409, "file_conflict", "File changed.", {}),
        )
        self.assertEqual(
            with_empty_details.sent,
            (409, {"error": {"code": "file_conflict", "message": "File changed.", "details": {}}}),
        )


if __name__ == "__main__":
    unittest.main()
