from __future__ import annotations

import json
from dataclasses import dataclass

from .agents import AgentEvent, AgentEventKind
from .opencode import OpenCodeEvent, OpenCodeProtocolError


MAX_ENVELOPE_BYTES = 1024 * 1024
MAX_TEXT_DELTA_CHARS = 16 * 1024
MAX_SUMMARY_CHARS = 256
MAX_PERMISSION_PATTERNS = 32
MAX_PERMISSION_PATTERN_CHARS = 256


@dataclass(frozen=True, slots=True)
class OpenCodeEventEnvelope:
    event_id: str
    event_type: str
    properties: dict[str, object]


def parse_opencode_event(event: OpenCodeEvent) -> OpenCodeEventEnvelope:
    if not isinstance(event, OpenCodeEvent):
        raise ValueError("OpenCode event input is invalid.")
    if event.event not in {"", "message"}:
        raise OpenCodeProtocolError("OpenCode returned an unexpected SSE event name.")
    if not isinstance(event.data, str) or not event.data:
        raise OpenCodeProtocolError("OpenCode returned an empty event payload.")
    if len(event.data.encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise OpenCodeProtocolError("OpenCode event payload exceeds the size limit.")
    try:
        payload = json.loads(event.data)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise OpenCodeProtocolError("OpenCode returned malformed event JSON.") from exc
    if not isinstance(payload, dict):
        raise OpenCodeProtocolError("OpenCode event envelope must be an object.")

    raw_id = payload.get("id")
    if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool):
        event_id = str(raw_id)
    else:
        raise OpenCodeProtocolError("OpenCode event envelope has an invalid ID.")
    if not event_id or len(event_id) > 128:
        raise OpenCodeProtocolError("OpenCode event envelope has an invalid ID.")

    event_type = payload.get("type")
    properties = payload.get("properties")
    if not isinstance(event_type, str) or not event_type or len(event_type) > 128:
        raise OpenCodeProtocolError("OpenCode event envelope has an invalid type.")
    if not isinstance(properties, dict):
        raise OpenCodeProtocolError("OpenCode event properties must be an object.")
    return OpenCodeEventEnvelope(event_id, event_type, properties)


def _session_matches(properties: dict[str, object], session_id: str) -> bool:
    candidate = properties.get("sessionID")
    if not isinstance(candidate, str) or not candidate:
        raise OpenCodeProtocolError("OpenCode session event is missing its session ID.")
    return candidate == session_id


def _clean_summary(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = " ".join("".join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
    if not cleaned:
        return fallback
    return cleaned[:MAX_SUMMARY_CHARS]


def _permission_patterns(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_PERMISSION_PATTERNS:
        raise OpenCodeProtocolError("OpenCode permission request patterns are malformed.")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > MAX_PERMISSION_PATTERN_CHARS:
            raise OpenCodeProtocolError("OpenCode permission request pattern is malformed.")
        result.append(item)
    return result


def decode_opencode_event(
    event: OpenCodeEvent,
    session_id: str,
    *,
    allow_unscoped_session_error: bool = False,
) -> AgentEvent | None:
    if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
        raise ValueError("OpenCode session ID is invalid.")
    envelope = parse_opencode_event(event)
    event_type = envelope.event_type
    properties = envelope.properties
    event_id = envelope.event_id

    if event_type in {"server.connected", "server.heartbeat"}:
        return None
    if event_type == "global.disposed":
        return AgentEvent(
            AgentEventKind.SESSION_LOST,
            {"reason": "OpenCode server is shutting down.", "provider_event_id": event_id},
        )
    if event_type == "mcp.tools.changed":
        return AgentEvent(
            AgentEventKind.ERROR,
            {
                "code": "mcp_tools_changed",
                "message": "The OpenCode MCP tool catalog changed during the session.",
                "provider_event_id": event_id,
            },
        )

    session_event_types = {
        "session.status",
        "session.idle",
        "session.deleted",
        "session.error",
        "message.part.delta",
        "message.part.updated",
        "permission.asked",
    }
    if event_type not in session_event_types:
        return None
    # v1.19.4 permits an unscoped session.error. Only attribute it to
    # this run when the caller has proved the server is single-session.
    if event_type == "session.error":
        candidate = properties.get("sessionID")
        if candidate is None:
            if not allow_unscoped_session_error:
                return None
        else:
            if not isinstance(candidate, str) or not candidate:
                raise OpenCodeProtocolError("OpenCode session error ID is malformed.")
            if candidate != session_id:
                return None
    elif not _session_matches(properties, session_id):
        return None

    if event_type == "session.status":
        status = properties.get("status")
        if isinstance(status, dict):
            status_type = status.get("type")
        else:
            status_type = status
        if not isinstance(status_type, str) or not status_type or len(status_type) > 64:
            raise OpenCodeProtocolError("OpenCode session status is malformed.")
        return AgentEvent(
            AgentEventKind.STATUS,
            {"status": status_type, "provider_event_id": event_id},
        )

    if event_type == "session.idle":
        return AgentEvent(
            AgentEventKind.COMPLETED,
            {"summary": "OpenCode finished the session turn.", "provider_event_id": event_id},
        )

    if event_type == "session.deleted":
        return AgentEvent(
            AgentEventKind.SESSION_LOST,
            {"reason": "OpenCode session was deleted.", "provider_event_id": event_id},
        )

    if event_type == "session.error":
        error = properties.get("error")
        error_type = "session_error"
        if isinstance(error, dict):
            candidate = error.get("name") or error.get("type")
            if isinstance(candidate, str) and candidate and len(candidate) <= 128:
                error_type = candidate
        return AgentEvent(
            AgentEventKind.ERROR,
            {
                "code": error_type,
                "message": "OpenCode reported a session error.",
                "provider_event_id": event_id,
            },
        )

    if event_type == "message.part.delta":
        field = properties.get("field")
        delta = properties.get("delta")
        if field != "text":
            return None
        if not isinstance(delta, str):
            raise OpenCodeProtocolError("OpenCode text delta is malformed.")
        if len(delta) > MAX_TEXT_DELTA_CHARS:
            raise OpenCodeProtocolError("OpenCode text delta exceeds the size limit.")
        if not delta:
            return None
        message_id = properties.get("messageID")
        part_id = properties.get("partID")
        payload: dict[str, object] = {
            "text": delta,
            "provider_event_id": event_id,
        }
        if isinstance(message_id, str) and message_id:
            payload["message_id"] = message_id[:128]
        if isinstance(part_id, str) and part_id:
            payload["part_id"] = part_id[:128]
        return AgentEvent(AgentEventKind.TEXT, payload)

    if event_type == "message.part.updated":
        part = properties.get("part")
        if not isinstance(part, dict) or part.get("type") != "tool":
            return None
        tool_name = part.get("tool")
        if not isinstance(tool_name, str) or not tool_name:
            tool_name = "unknown_tool"
        state = part.get("state")
        if not isinstance(state, dict):
            raise OpenCodeProtocolError("OpenCode tool state is malformed.")
        status = state.get("status")
        if not isinstance(status, str) or not status:
            raise OpenCodeProtocolError("OpenCode tool status is malformed.")
        phase = {
            "pending": "queued",
            "running": "started",
            "completed": "finished",
            "error": "failed",
        }.get(status, "updated")
        call_id = part.get("callID")
        payload = {
            "tool": tool_name[:128],
            "phase": phase,
            "summary": _clean_summary(state.get("title"), tool_name),
            "provider_event_id": event_id,
        }
        if isinstance(call_id, str) and call_id:
            payload["call_id"] = call_id[:128]
        return AgentEvent(AgentEventKind.TOOL_ACTIVITY, payload)

    if event_type == "permission.asked":
        request_id = properties.get("id")
        permission = properties.get("permission")
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise OpenCodeProtocolError("OpenCode permission request ID is malformed.")
        if not isinstance(permission, str) or not permission or len(permission) > 128:
            raise OpenCodeProtocolError("OpenCode permission name is malformed.")
        tool = properties.get("tool")
        tool_name = tool.get("name") if isinstance(tool, dict) else None
        call_id = tool.get("callID") if isinstance(tool, dict) else None
        action: dict[str, object] = {
            "permission": permission,
            "patterns": _permission_patterns(properties.get("patterns")),
        }
        if isinstance(tool_name, str) and tool_name:
            action["tool_name"] = tool_name[:128]
        if isinstance(call_id, str) and call_id:
            action["tool_call_id"] = call_id[:128]
        return AgentEvent(
            AgentEventKind.PERMISSION_REQUEST,
            {
                "action_id": request_id,
                "action_kind": permission,
                "action": action,
                "provider_event_id": event_id,
            },
        )

    return None
