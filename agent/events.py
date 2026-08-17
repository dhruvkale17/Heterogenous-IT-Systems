"""Trace event schema and emitter.

Every step of the agent's work - the plan, each tool call, its result,
retries, auth handshake progress - is emitted as one of these events. The
console renders them as a live timeline; `server.py` also appends each one
to `traces/{run_id}.jsonl` for later inspection.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

EventType = str  # one of the constants below

# The task the human asked for, recorded as the run's first event. Without
# it a trace could show every action taken and not what was requested, so a
# stored run had no title and could not be replayed in context.
USER_MESSAGE = "user_message"
THOUGHT = "thought"
TOOL_CALL = "tool_call"
TOOL_RESULT = "tool_result"
RETRY = "retry"
AWAITING_AUTH = "awaiting_auth"
AUTH_OK = "auth_ok"
SCREENSHOT = "screenshot"
ASK_USER = "ask_user"
ERROR = "error"
FINAL = "final"
# What the model's turn cost. Emitted per turn so the trace shows where a
# run's tokens actually went, and totalled onto FINAL. ARCHITECTURE.md §9
# already treats these traces as a measurement of model quality; this lets
# them measure price on the same footing, which is what makes two models
# comparable rather than merely swappable.
USAGE = "usage"


@dataclass
class TraceEvent:
    seq: int
    ts: float
    type: EventType
    payload: dict = field(default_factory=dict)
    duration_ms: Optional[float] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), default=str)


EventSink = Callable[[TraceEvent], Awaitable[None]]


class EventEmitter:
    """Assigns sequence numbers, fans events out to a sink, and persists them."""

    def __init__(self, run_id: str, traces_dir: Path, sink: Optional[EventSink] = None):
        self.run_id = run_id
        self._seq = 0
        self._sink = sink
        self._path = traces_dir / f"{run_id}.jsonl"
        traces_dir.mkdir(parents=True, exist_ok=True)

    async def emit(
        self, type_: EventType, payload: Optional[dict] = None, duration_ms: Optional[float] = None
    ) -> TraceEvent:
        self._seq += 1
        event = TraceEvent(
            seq=self._seq,
            ts=time.time(),
            type=type_,
            payload=payload or {},
            duration_ms=duration_ms,
        )
        with open(self._path, "a") as f:
            f.write(event.to_json() + "\n")
        if self._sink:
            await self._sink(event)
        return event
