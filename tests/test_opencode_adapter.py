from __future__ import annotations

import json
import unittest

from ai_platform.agents import (
    AgentEventKind,
    ContextEntry,
    ProviderSessionLost,
    TaskSubmission,
    UnsupportedCapability,
)
from ai_platform.opencode import OpenCodeEvent
from ai_platform.opencode_adapter import OpenCodeAgentAdapter


class FakeOpenCodeClient:
    def __init__(
        self,
        *,
        version: tuple[int, int, int] = (1, 19, 4),
        version_label: str | None = None,
    ) -> None:
        self.version = version
        self.version_label = version_label
        self.calls: list[tuple[object, ...]] = []
        self.available_sessions = {"ses_existing": {"type": "idle"}}
        self.stream: list[OpenCodeEvent] = [
            self.event("message.part.delta", {
                "sessionID": "ses_created",
                "field": "text",
                "delta": "hello",
            }),
            self.event("session.idle", {"sessionID": "ses_created"}),
        ]

    @staticmethod
    def event(event_type: str, properties: dict[str, object]) -> OpenCodeEvent:
        return OpenCodeEvent(
            "message",
            json.dumps({"id": "evt_1", "type": event_type, "properties": properties}),
        )

    def health(self):
        self.calls.append(("health",))
        version = self.version_label or ".".join(str(value) for value in self.version)
        return type("Health", (), {"healthy": True, "version": version, "version_tuple": self.version})()

    def verify_agent_default_deny(self, name: str) -> None:
        self.calls.append(("verify_agent", name))

    def verify_mcp_connected(self, name: str) -> None:
        self.calls.append(("verify_mcp", name))

    def tool_filter(self, allowed: set[str]) -> dict[str, bool]:
        self.calls.append(("tool_filter", frozenset(allowed)))
        return {"platform_read": "platform_read" in allowed, "platform_write": "platform_write" in allowed}

    def create_session(self) -> dict[str, object]:
        self.calls.append(("create_session",))
        return {"id": "ses_created"}

    def session_status(self) -> dict[str, object]:
        self.calls.append(("session_status",))
        return self.available_sessions

    def submit_prompt(self, session_id: str, prompt: str, *, agent: str, tools: dict[str, bool]) -> None:
        self.calls.append(("submit_prompt", session_id, prompt, agent, tools))

    def events(self):
        self.calls.append(("events",))
        return iter(self.stream)

    def abort(self, session_id: str) -> bool:
        self.calls.append(("abort", session_id))
        return True

    def reply_permission(self, session_id: str, permission_id: str, response: str) -> bool:
        self.calls.append(("reply_permission", session_id, permission_id, response))
        return True


class OpenCodeAgentAdapterTests(unittest.TestCase):
    def make_adapter(self, *, gate=None, version=(1, 19, 4), version_label=None):
        client = FakeOpenCodeClient(version=version, version_label=version_label)
        adapter = OpenCodeAgentAdapter(
            client, allowed_tools=frozenset({"platform_read"}), prompt_gate=gate
        )
        return adapter, client

    def test_status_reports_pinned_version_and_auth_unavailable(self) -> None:
        adapter, _ = self.make_adapter()
        status = adapter.status()
        self.assertTrue(status.available)
        self.assertEqual(status.version, "1.19.4")
        self.assertEqual(status.auth_state, "not_configured")

    def test_version_mismatch_permanently_disables_adapter(self) -> None:
        adapter, client = self.make_adapter(version=(1, 20, 0))
        status = adapter.status()
        self.assertFalse(status.available)
        self.assertEqual(status.auth_state, "blocked")
        with self.assertRaises(UnsupportedCapability):
            adapter.create_session()
        self.assertEqual([call[0] for call in client.calls].count("health"), 1)

    def test_prerelease_with_matching_numeric_version_is_rejected(self) -> None:
        adapter, _ = self.make_adapter(version_label="1.19.4-beta.1")
        status = adapter.status()
        self.assertFalse(status.available)
        self.assertIn("requires v1.19.4", status.reason)

    def test_create_session_verifies_permissions_mcp_and_tool_map(self) -> None:
        adapter, client = self.make_adapter()
        session = adapter.create_session()
        self.assertEqual(session.provider_session_id, "ses_created")
        self.assertEqual(session.metadata["provider_version"], "1.19.4")
        self.assertEqual(
            [call[0] for call in client.calls],
            ["health", "verify_agent", "verify_mcp", "tool_filter", "create_session"],
        )

    def test_resume_requires_session_to_exist(self) -> None:
        adapter, _ = self.make_adapter()
        resumed = adapter.resume_session("ses_existing")
        self.assertEqual(resumed.provider_session_id, "ses_existing")
        with self.assertRaises(ProviderSessionLost):
            adapter.resume_session("ses_missing")

    def test_prompt_submission_is_disabled_by_default(self) -> None:
        adapter, client = self.make_adapter()
        session = adapter.create_session()
        with self.assertRaises(UnsupportedCapability):
            list(adapter.submit(session, TaskSubmission("Do the work")))
        self.assertFalse(any(call[0] == "submit_prompt" for call in client.calls))

    def test_prompt_stream_is_normalized_when_external_gate_allows_it(self) -> None:
        adapter, client = self.make_adapter(gate=lambda: True)
        session = adapter.create_session()
        context = (ContextEntry(1, "decision", {"text": "Keep API stable"}),)
        events = list(adapter.submit(session, TaskSubmission("Fix the parser", context)))
        self.assertEqual([event.kind for event in events], [AgentEventKind.TEXT, AgentEventKind.COMPLETED])
        submitted = next(call for call in client.calls if call[0] == "submit_prompt")
        self.assertEqual(submitted[1], "ses_created")
        self.assertIn("Fix the parser", submitted[2])
        self.assertIn("Keep API stable", submitted[2])
        self.assertEqual(submitted[3], "platform")
        self.assertEqual(submitted[4], {"platform_read": True, "platform_write": False})

    def test_prompt_limit_is_checked_before_provider_call(self) -> None:
        adapter, client = self.make_adapter(gate=lambda: True)
        session = adapter.create_session()
        with self.assertRaises(ValueError):
            list(adapter.submit(session, TaskSubmission("x" * (32 * 1024 + 1))))
        self.assertFalse(any(call[0] == "submit_prompt" for call in client.calls))

    def test_cancel_reports_request_without_claiming_process_exit(self) -> None:
        adapter, client = self.make_adapter()
        session = adapter.create_session()
        result = adapter.request_cancel(session)
        self.assertTrue(result.request_accepted)
        self.assertFalse(result.process_termination_confirmed)
        self.assertIn(("abort", "ses_created"), client.calls)

    def test_permission_resolution_is_one_time_and_session_bound(self) -> None:
        adapter, client = self.make_adapter()
        session = adapter.create_session()
        self.assertTrue(adapter.reply_permission(session, "perm_once", True))
        self.assertTrue(adapter.reply_permission(session, "perm_reject", False))
        self.assertIn(
            ("reply_permission", "ses_created", "perm_once", "once"), client.calls
        )
        self.assertIn(
            ("reply_permission", "ses_created", "perm_reject", "reject"), client.calls
        )
        with self.assertRaises(ValueError):
            adapter.reply_permission(session, "perm_bad", "always")
        with self.assertRaises(ValueError):
            adapter.reply_permission(session, "", True)
        with self.assertRaises(ProviderSessionLost):
            adapter.reply_permission(
                type(session)(session.provider_session_id, {"agent_name": "other"}),
                "perm_foreign",
                True,
            )

    def test_close_does_not_delete_or_abort_provider_session(self) -> None:
        adapter, client = self.make_adapter()
        session = adapter.create_session()
        adapter.close_session(session)
        self.assertFalse(any(call[0] in {"abort", "delete_session"} for call in client.calls))


if __name__ == "__main__":
    unittest.main()
