from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_platform.agents import (
    AgentCapabilities,
    AgentEvent,
    AgentEventKind,
    AgentEventRecorder,
    ContextEntry,
    FakeAgentAdapter,
    ProviderInfo,
    ProviderSessionLost,
    TaskSubmission,
    UnsupportedCapability,
)
from ai_platform.db import Database
from ai_platform.events import EventHub, EventStore
from ai_platform.projects import ProjectStore
from ai_platform.tasks import TaskStore


class FakeAgentAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project_root = self.root / "project"
        self.project_root.mkdir()
        self.original = self.project_root / "sentinel.txt"
        self.original.write_text("leave this file unchanged", encoding="utf-8")
        self.database = Database(self.root / "data" / "platform.sqlite3")
        self.database.initialize()
        self.projects = ProjectStore(self.database)
        preview = self.projects.preview(str(self.project_root))
        self.project = self.projects.add(
            str(self.project_root), str(preview["canonical_path"]), True
        )
        self.events = EventStore(self.database)
        self.hub = EventHub(self.events, max_clients=4, heartbeat_seconds=0.05)
        self.tasks = TaskStore(self.database, self.events, self.hub)

    def tearDown(self) -> None:
        self.hub.close()
        self.temp.cleanup()

    def create_run(self) -> tuple[dict[str, object], dict[str, object]]:
        task, _ = self.tasks.create_task(
            self.project.id, "agent-test", "Test agent contract", "Make a harmless change."
        )
        run = self.tasks.create_run(str(task["id"]))
        return task, run

    def test_fake_provider_reports_capabilities_and_manages_session(self) -> None:
        provider = FakeAgentAdapter()
        self.assertEqual(provider.info, ProviderInfo("fake", "1"))
        self.assertTrue(provider.capabilities.session_resume)
        self.assertTrue(provider.capabilities.tool_activity)
        session = provider.create_session()
        self.assertTrue(session.provider_session_id.startswith("fake-session-"))
        self.assertEqual(provider.resume_session(session.provider_session_id), session)
        provider.close_session(session)
        with self.assertRaises(ProviderSessionLost):
            tuple(provider.submit(session, TaskSubmission("request", ())))

    def test_fake_provider_streams_normalized_events_deterministically(self) -> None:
        expected = (
            AgentEvent(AgentEventKind.STATUS, {"status": "planning"}),
            AgentEvent(AgentEventKind.TEXT, {"text": "Reviewing the request."}),
            AgentEvent(AgentEventKind.TOOL_ACTIVITY, {
                "tool": "inspect_project", "phase": "started", "summary": "Simulated inspection"
            }),
            AgentEvent(AgentEventKind.TOOL_ACTIVITY, {
                "tool": "inspect_project", "phase": "finished", "summary": "Simulated result"
            }),
            AgentEvent(AgentEventKind.COMPLETED, {"summary": "Simulation complete"}),
        )
        provider = FakeAgentAdapter(events=expected)
        session = provider.create_session()
        submission = TaskSubmission(
            "Original user request",
            (ContextEntry(1, "decision", {"text": "Keep changes small"}),),
        )
        self.assertEqual(tuple(provider.submit(session, submission)), expected)
        self.assertEqual(tuple(provider.submit(session, submission)), expected)
        self.assertEqual(provider.submissions[-1], submission)

    def test_capability_gaps_are_explicit_and_unsupported_events_are_rejected(self) -> None:
        provider = FakeAgentAdapter(capabilities=AgentCapabilities())
        self.assertFalse(provider.capabilities.session_resume)
        self.assertFalse(provider.capabilities.structured_plans)
        self.assertFalse(provider.capabilities.tool_activity)
        session = provider.create_session()
        with self.assertRaises(UnsupportedCapability):
            provider.resume_session(session.provider_session_id)
        tool_provider = FakeAgentAdapter(
            capabilities=AgentCapabilities(),
            events=(AgentEvent(AgentEventKind.TOOL_ACTIVITY, {"tool": "test"}),),
        )
        with self.assertRaises(UnsupportedCapability):
            tuple(tool_provider.submit(tool_provider.create_session(), TaskSubmission("request", ())))

    def test_non_incremental_provider_coalesces_text_without_claiming_streaming(self) -> None:
        provider = FakeAgentAdapter(
            capabilities=AgentCapabilities(incremental_output=False),
            events=(
                AgentEvent(AgentEventKind.TEXT, {"text": "one"}),
                AgentEvent(AgentEventKind.TEXT, {"text": " two"}),
                AgentEvent(AgentEventKind.COMPLETED, {}),
            ),
        )
        events = tuple(provider.submit(provider.create_session(), TaskSubmission("request", ())))
        self.assertEqual(events[0], AgentEvent(AgentEventKind.TEXT, {"text": "one two"}))
        self.assertEqual(events[1].kind, AgentEventKind.COMPLETED)

    def test_permission_requests_and_errors_are_normalized(self) -> None:
        permission = AgentEvent(AgentEventKind.PERMISSION_REQUEST, {
            "action_id": "write-1", "action_kind": "file.write", "action": {"path": "note.txt"}
        })
        failure = AgentEvent(AgentEventKind.ERROR, {"code": "fake_failure", "message": "Simulated failure"})
        provider = FakeAgentAdapter(events=(permission, failure))
        events = tuple(provider.submit(provider.create_session(), TaskSubmission("request", ())))
        self.assertEqual(events, (permission, failure))

    def test_cancellation_request_does_not_claim_process_termination(self) -> None:
        provider = FakeAgentAdapter()
        session = provider.create_session()
        result = provider.request_cancel(session)
        self.assertTrue(result.request_accepted)
        self.assertFalse(result.process_termination_confirmed)
        self.assertEqual(provider.cancel_requests, [session.provider_session_id])
        unsupported = FakeAgentAdapter(capabilities=AgentCapabilities())
        with self.assertRaises(UnsupportedCapability):
            unsupported.request_cancel(unsupported.create_session())

    def test_session_loss_is_reported_without_inventing_resume_support(self) -> None:
        provider = FakeAgentAdapter(events=(AgentEvent(AgentEventKind.SESSION_LOST, {"reason": "simulated"}),))
        session = provider.create_session()
        events = tuple(provider.submit(session, TaskSubmission("request", ())))
        self.assertEqual(events[0].kind, AgentEventKind.SESSION_LOST)
        with self.assertRaises(ProviderSessionLost):
            tuple(provider.submit(session, TaskSubmission("request", ())))

    def test_platform_recorder_persists_session_and_events_without_changing_run_state(self) -> None:
        task, run = self.create_run()
        self.tasks.transition_run(str(run["id"]), "starting", expected_status="created")
        provider = FakeAgentAdapter()
        session = provider.create_session()
        recorder = AgentEventRecorder(self.tasks)
        attached = recorder.attach_session(str(run["id"]), provider.info, session)
        self.assertEqual(attached["status"], "planning")
        before_status = self.tasks.get_run(str(run["id"]))["status"]
        for event in provider.submit(session, TaskSubmission("request", ())):
            recorder.persist(str(run["id"]), event)

        stored_run = self.tasks.get_run(str(run["id"]))
        self.assertEqual(stored_run["status"], before_status)
        self.assertEqual(stored_run["provider_key"], "fake")
        self.assertEqual(stored_run["provider_session_id"], session.provider_session_id)
        self.assertEqual(stored_run["metadata"]["provider_version"], "1")
        recorded = self.tasks.list_task_events(str(task["id"]))["events"]
        agent_types = [event["type"] for event in recorded if str(event["type"]).startswith("agent.")]
        self.assertIn("agent.text", agent_types)
        self.assertIn("agent.tool_activity", agent_types)
        self.assertIn("agent.completed", agent_types)

    def test_session_attachment_and_starting_transition_are_atomic(self) -> None:
        _task, run = self.create_run()
        self.tasks.transition_run(str(run["id"]), "starting", expected_status="created")
        provider = FakeAgentAdapter()
        session = provider.create_session()
        recorder = AgentEventRecorder(self.tasks)
        before = self.events.max_id()
        with patch.object(self.events, "append_in_transaction", side_effect=RuntimeError("forced")):
            with self.assertRaises(RuntimeError):
                recorder.attach_session(str(run["id"]), provider.info, session)
        stored = self.tasks.get_run(str(run["id"]))
        self.assertEqual(stored["status"], "starting")
        self.assertIsNone(stored["provider_session_id"])
        self.assertEqual(self.events.max_id(), before)
        attached = recorder.attach_session(str(run["id"]), provider.info, session)
        self.assertEqual(attached["status"], "planning")
        self.assertEqual(attached["provider_session_id"], session.provider_session_id)

    def test_permission_event_uses_existing_approval_record_path(self) -> None:
        _task, run = self.create_run()
        self.tasks.transition_run(str(run["id"]), "planning", expected_status="created")
        self.tasks.transition_run(str(run["id"]), "awaiting_approval", expected_status="planning")
        provider = FakeAgentAdapter(events=(AgentEvent(AgentEventKind.PERMISSION_REQUEST, {
            "action_id": "write-1", "action_kind": "file.write", "action": {"path": "note.txt"}
        }),))
        session = provider.create_session()
        recorder = AgentEventRecorder(self.tasks)
        approval = recorder.persist(str(run["id"]), next(iter(provider.submit(session, TaskSubmission("request", ())))))
        self.assertEqual(approval["run_id"], run["id"])
        self.assertIsNone(approval["decision"])
        self.assertEqual(self.tasks.get_run(str(run["id"]))["status"], "awaiting_approval")

    def test_fake_adapter_never_launches_processes_or_edits_registered_project(self) -> None:
        provider = FakeAgentAdapter()
        session = provider.create_session()
        with patch.object(subprocess, "Popen", side_effect=AssertionError("process launch forbidden")):
            tuple(provider.submit(session, TaskSubmission("do not really edit", ())))
            provider.request_cancel(session)
            provider.close_session(session)
        self.assertEqual(self.original.read_text(encoding="utf-8"), "leave this file unchanged")


if __name__ == "__main__":
    unittest.main()
