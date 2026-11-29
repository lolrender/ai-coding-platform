from __future__ import annotations

import json
import queue
from collections.abc import Iterator

from .events import Event, EventHub, Subscriber


def format_event(event: Event) -> bytes:
    data = json.dumps(
        {"type": event.type, "payload": event.payload, "created_at": event.created_at},
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return f"id: {event.id}\nevent: {event.type}\ndata: {data}\n\n".encode("utf-8")


def event_stream(hub: EventHub, subscriber: Subscriber) -> Iterator[bytes]:
    heartbeat = max(0.1, hub.heartbeat_seconds)
    try:
        while True:
            try:
                item = subscriber.queue.get(timeout=heartbeat)
            except queue.Empty:
                yield b": heartbeat\n\n"
                continue
            if item is None:
                break
            yield format_event(item)
    finally:
        hub.unsubscribe(subscriber)
