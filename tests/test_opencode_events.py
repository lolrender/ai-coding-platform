from __future__ import annotations

import json
import unittest

from ai_platform.agents import AgentEventKind
from ai_platform.opencode import OpenCodeEvent, OpenCodeProtocolError
from ai_platform.opencode_events import (
    MAX_ENVELOPE_BYTES,
    MAX_TEXT_DELTA_CHARS,
    decode_opencode_event,
)


class OpenCodeEventDecoderTests(unittest.TestCase):
    def event(
        self,
        event_type: str,
        properties: dict[str, object] | None = None,
        *,
        event_id: str = "evt_1",
        sse_event: str = "message",
    ) -> OpenCodeEvent:
        data = json.dumps({
            "id": event_id,
            "type": event_type,
            "properties": properties or {},
        })
        return OpenCodeEvent(event=sse_event, data=data, event_id=None)

    def test_server_connection_and_heartbeat_events_are_ignored(self) -> None:
        self.assertIsNone(decode_opencode_event(self.event("server.connected"), "ses_1"))
        self.assertIsNone(decode_opencode_event(self.event("server.heartbeat"), "ses_1"))

    def test_unknown_global_event_is_ignored_without_session_id(self) -> None:
        self.assertIsNone(decode_opencode_event(self.event("future.event"), "ses_1"))

    def test_session_status_is_normalized_and_other_sessions_are_ignored(self) -> None:
        event = self.event("session.status", {
            "sessionID": "ses_1",
            "status": {"type": "busy"},
        })
        result = decode_opencode_event(event, "ses_1")
        self.assertIsNotNone(result)
        self.assertEqual(result.kind, AgentEventKind.STATUS)
        self.assertEqual(result.payload["status"], "busy")

        other = self.event("session.status", {
            "sessionID": "ses_other",
            "status": {"type": "busy"},
        })
        self.assertIsNone(decode_opencode_event(other, "ses_1"))

    def test_session_idle_and_deleted_events_are_normalized(self) -> None:
        idle = decode_opencode_event(
            self.event("session.idle", {"sessionID": "ses_1"}), "ses_1"
        )
        self.assertEqual(idle.kind, AgentEventKind.COMPLETED)

        deleted = decode_opencode_event(
            self.event("session.deleted", {"sessionID": "ses_1"}), "ses_1"
        )
        self.assertEqual(deleted.kind, AgentEventKind.SESSION_LOST)

    def test_session_error_does_not_persist_raw_error_message(self) -> None:
        result = decode_opencode_event(
            self.event("session.error", {
                "sessionID": "ses_1",
                "error": {"name": "ProviderError", "message": "token=private-value"},
            }),
            "ses_1",
        )
        self.assertEqual(result.kind, AgentEventKind.ERROR)
        self.assertEqual(result.payload["code"], "ProviderError")
        self.assertNotIn("private-value", str(result.payload))

    def test_unscoped_session_error_is_ignored_by_default(self) -> None:
        result = decode_opencode_event(
            self.event("session.error", {
                "error": {"name": "ProviderError", "message": "private detail"},
            }),
            "ses_1",
        )
        self.assertIsNone(result)

    def test_unscoped_session_error_requires_single_session_confirmation(self) -> None:
        result = decode_opencode_event(
            self.event("session.error", {
                "error": {"name": "ProviderError", "message": "private detail"},
            }),
            "ses_1",
            allow_unscoped_session_error=True,
        )
        self.assertEqual(result.kind, AgentEventKind.ERROR)
        self.assertEqual(result.payload["code"], "ProviderError")
        self.assertNotIn("private detail", str(result.payload))

    def test_session_error_for_another_session_is_ignored(self) -> None:
        result = decode_opencode_event(
            self.event("session.error", {
                "sessionID": "ses_other",
                "error": {"name": "ProviderError"},
            }),
            "ses_1",
        )
        self.assertIsNone(result)

    def test_only_user_facing_text_deltas_are_emitted(self) -> None:
        text = decode_opencode_event(
            self.event("message.part.delta", {
                "sessionID": "ses_1",
                "messageID": "msg_1",
                "partID": "part_1",
                "field": "text",
                "delta": "hello",
            }),
            "ses_1",
        )
        self.assertEqual(text.kind, AgentEventKind.TEXT)
        self.assertEqual(text.payload["text"], "hello")

        reasoning = decode_opencode_event(
            self.event("message.part.delta", {
                "sessionID": "ses_1",
                "field": "reasoning",
                "delta": "private reasoning",
            }),
            "ses_1",
        )
        self.assertIsNone(reasoning)

    def test_tool_activity_omits_raw_input_and_output(self) -> None:
        result = decode_opencode_event(
            self.event("message.part.updated", {
                "sessionID": "ses_1",
                "part": {
                    "type": "tool",
                    "tool": "platform_write",
                    "callID": "call_1",
                    "state": {
                        "status": "running",
                        "title": "Writing a project file",
                        "input": {"content": "sensitive source"},
                        "output": {"result": "private"},
                    },
                },
            }),
            "ses_1",
        )
        self.assertEqual(result.kind, AgentEventKind.TOOL_ACTIVITY)
        self.assertEqual(result.payload["tool"], "platform_write")
        self.assertEqual(result.payload["phase"], "started")
        self.assertNotIn("input", result.payload)
        self.assertNotIn("output", result.payload)

    def test_permission_request_is_normalized_without_arbitrary_metadata(self) -> None:
        result = decode_opencode_event(
            self.event("permission.asked", {
                "sessionID": "ses_1",
                "id": "perm_1",
                "permission": "platform_write",
                "patterns": ["src/app.py"],
                "metadata": {"secret": "must-not-be-persisted"},
                "tool": {"name": "platform_write", "callID": "call_1"},
            }),
            "ses_1",
        )
        self.assertEqual(result.kind, AgentEventKind.PERMISSION_REQUEST)
        self.assertEqual(result.payload["action_id"], "perm_1")
        action = result.payload["action"]
        self.assertEqual(action["permission"], "platform_write")
        self.assertEqual(action["patterns"], ["src/app.py"])
        self.assertNotIn("metadata", action)
        self.assertNotIn("must-not-be-persisted", str(action))

    def test_global_safety_events_stop_the_session(self) -> None:
        changed = decode_opencode_event(self.event("mcp.tools.changed"), "ses_1")
        self.assertEqual(changed.kind, AgentEventKind.ERROR)
        self.assertEqual(changed.payload["code"], "mcp_tools_changed")

        disposed = decode_opencode_event(self.event("global.disposed"), "ses_1")
        self.assertEqual(disposed.kind, AgentEventKind.SESSION_LOST)

    def test_malformed_json_envelope_and_sse_name_fail_closed(self) -> None:
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(OpenCodeEvent("message", "{", None), "ses_1")
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(
                OpenCodeEvent("message", json.dumps({"id": "evt_1", "type": "x"}), None),
                "ses_1",
            )
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(
                OpenCodeEvent("unexpected", json.dumps({"id": "evt_1", "type": "x", "properties": {}}), None),
                "ses_1",
            )

    def test_oversized_event_and_text_delta_fail_closed(self) -> None:
        oversized = " " * (MAX_ENVELOPE_BYTES + 1)
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(OpenCodeEvent("message", oversized, None), "ses_1")

        result = self.event("message.part.delta", {
            "sessionID": "ses_1",
            "field": "text",
            "delta": "x" * (MAX_TEXT_DELTA_CHARS + 1),
        })
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(result, "ses_1")

    def test_session_scoped_event_without_session_id_is_rejected(self) -> None:
        with self.assertRaises(OpenCodeProtocolError):
            decode_opencode_event(
                self.event("session.idle"),
                "ses_1",
            )

    def test_invalid_session_id_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            decode_opencode_event(self.event("server.connected"), "")


if __name__ == "__main__":
    unittest.main()
