from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterator, Mapping, Protocol, runtime_checkable

from .events import Event
from .security import AppError
from .tasks import TaskStore


@dataclass(frozen=True, slots=True)
class ProviderInfo:
    provider_id: str
    version: str


@dataclass(frozen=True, slots=True)
class AgentCapabilities:
    session_resume: bool = False
    structured_plans: bool = False
    incremental_output: bool = False
    tool_activity: bool = False
    interactive_approvals: bool = False
    cancellation_requests: bool = False


@dataclass(frozen=True, slots=True)
class ContextEntry:
    version: int
    kind: str
    content: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class TaskSubmission:
    original_request: str
    context: tuple[ContextEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderSession:
    provider_session_id: str
    metadata: Mapping[str, object] = field(default_factory=dict)


class AgentEventKind(str, Enum):
    PLAN = "plan"
    TEXT = "text"
    STATUS = "status"
    TOOL_ACTIVITY = "tool_activity"
    PERMISSION_REQUEST = "permission_request"
    COMPLETED = "completed"
    ERROR = "error"
    SESSION_LOST = "session_lost"


@dataclass(frozen=True, slots=True)
class AgentEvent:
    kind: AgentEventKind
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.kind, AgentEventKind) or not isinstance(self.payload, Mapping):
            raise ValueError("Agent events require a normalized kind and object payload.")


@dataclass(frozen=True, slots=True)
class CancellationResult:
    request_accepted: bool
    process_termination_confirmed: bool = False


class UnsupportedCapability(Exception):
    pass


class ProviderSessionLost(Exception):
    pass


@runtime_checkable
class AgentAdapter(Protocol):
    info: ProviderInfo
    capabilities: AgentCapabilities

    def create_session(self) -> ProviderSession: ...

    def resume_session(self, provider_session_id: str) -> ProviderSession: ...

    def submit(self, session: ProviderSession, task: TaskSubmission) -> Iterator[AgentEvent]: ...

    def request_cancel(self, session: ProviderSession) -> CancellationResult: ...

    def close_session(self, session: ProviderSession) -> None: ...


_DEFAULT_FAKE_EVENTS = (
    AgentEvent(AgentEventKind.STATUS, {"status": "planning"}),
    AgentEvent(AgentEventKind.TEXT, {"text": "I will inspect the request."}),
    AgentEvent(AgentEventKind.TOOL_ACTIVITY, {
        "tool": "inspect_project", "phase": "started", "summary": "Simulated inspection"
    }),
    AgentEvent(AgentEventKind.TOOL_ACTIVITY, {
        "tool": "inspect_project", "phase": "finished", "summary": "Simulated result"
    }),
    AgentEvent(AgentEventKind.COMPLETED, {"summary": "Simulation complete"}),
)


class FakeAgentAdapter:
    """Deterministic in-process adapter. It has no filesystem or process access."""

    info = ProviderInfo("fake", "1")
    _default_capabilities = AgentCapabilities(
        session_resume=True,
        structured_plans=True,
        incremental_output=True,
        tool_activity=True,
        interactive_approvals=True,
        cancellation_requests=True,
    )

    def __init__(
        self,
        *,
        capabilities: AgentCapabilities | None = None,
        events: tuple[AgentEvent, ...] | None = None,
    ) -> None:
        self.capabilities = capabilities or self._default_capabilities
        self.events = _DEFAULT_FAKE_EVENTS if events is None else tuple(events)
        self.cancel_requests: list[str] = []
        self.submissions: list[TaskSubmission] = []
        self._sessions: dict[str, ProviderSession] = {}
        self._session_sequence = 0

    def create_session(self) -> ProviderSession:
        self._session_sequence += 1
        session = ProviderSession(
            f"fake-session-{self._session_sequence}", {"scenario": "deterministic"}
        )
        self._sessions[session.provider_session_id] = session
        return session

    def resume_session(self, provider_session_id: str) -> ProviderSession:
        if not self.capabilities.session_resume:
            raise UnsupportedCapability("This provider does not support session resume.")
        session = self._sessions.get(provider_session_id)
        if session is None:
            raise ProviderSessionLost("The provider session is no longer available.")
        return session

    def submit(self, session: ProviderSession, task: TaskSubmission) -> Iterator[AgentEvent]:
        def generate() -> Iterator[AgentEvent]:
            self._require_session(session)
            if not isinstance(task.original_request, str) or not task.original_request.strip():
                raise AppError(400, "invalid_task_request", "The task request is required.")
            self.submissions.append(task)
            pending_text: list[str] = []
            for event in self.events:
                if event.kind == AgentEventKind.PLAN and not self.capabilities.structured_plans:
                    raise UnsupportedCapability("This provider does not support structured plans.")
                if event.kind == AgentEventKind.TOOL_ACTIVITY and not self.capabilities.tool_activity:
                    raise UnsupportedCapability("This provider does not report tool activity.")
                if event.kind == AgentEventKind.PERMISSION_REQUEST and not self.capabilities.interactive_approvals:
                    raise UnsupportedCapability("This provider does not support interactive approvals.")
                if event.kind == AgentEventKind.TEXT and not self.capabilities.incremental_output:
                    text = event.payload.get("text")
                    if not isinstance(text, str):
                        raise ValueError("Normalized text events require a text value.")
                    pending_text.append(text)
                    continue
                if pending_text:
                    yield AgentEvent(AgentEventKind.TEXT, {"text": "".join(pending_text)})
                    pending_text.clear()
                yield event
                if event.kind == AgentEventKind.SESSION_LOST:
                    self._sessions.pop(session.provider_session_id, None)
                    return
            if pending_text:
                yield AgentEvent(AgentEventKind.TEXT, {"text": "".join(pending_text)})

        return generate()

    def request_cancel(self, session: ProviderSession) -> CancellationResult:
        if not self.capabilities.cancellation_requests:
            raise UnsupportedCapability("This provider does not support cancellation requests.")
        self._require_session(session)
        self.cancel_requests.append(session.provider_session_id)
        return CancellationResult(request_accepted=True, process_termination_confirmed=False)

    def close_session(self, session: ProviderSession) -> None:
        self._sessions.pop(session.provider_session_id, None)

    def _require_session(self, session: ProviderSession) -> None:
        if self._sessions.get(session.provider_session_id) != session:
            raise ProviderSessionLost("The provider session is no longer available.")


class AgentEventRecorder:
    """Persists normalized provider events through the existing task/event stores."""

    _event_types = {
        AgentEventKind.PLAN: "agent.plan",
        AgentEventKind.TEXT: "agent.text",
        AgentEventKind.STATUS: "agent.status",
        AgentEventKind.TOOL_ACTIVITY: "agent.tool_activity",
        AgentEventKind.COMPLETED: "agent.completed",
        AgentEventKind.ERROR: "agent.error",
        AgentEventKind.SESSION_LOST: "agent.session_lost",
    }

    def __init__(self, tasks: TaskStore) -> None:
        self.tasks = tasks

    def attach_session(self, run_id: str, info: ProviderInfo, session: ProviderSession) -> dict[str, object]:
        metadata = dict(session.metadata)
        metadata["provider_version"] = info.version
        return self.tasks.attach_provider_session(
            run_id, info.provider_id, session.provider_session_id, metadata,
            transition_from="starting",
        )

    def persist(self, run_id: str, event: AgentEvent) -> Event | dict[str, object]:
        if event.kind == AgentEventKind.PERMISSION_REQUEST:
            payload = event.payload
            action = payload.get("action")
            if not isinstance(action, Mapping):
                raise AppError(400, "invalid_agent_event", "Permission events require an action object.")
            return self.tasks.create_approval_request(
                run_id,
                payload.get("action_id"),
                payload.get("action_kind"),
                dict(action),
            )
        return self.tasks.record_agent_event(
            run_id, self._event_types[event.kind], dict(event.payload)
        )
