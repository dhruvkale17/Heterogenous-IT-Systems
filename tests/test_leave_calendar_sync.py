"""Approved leave lands on the calendar as an all-day event.

The feature is one act with two writes: the LMS gets a leave request, the
calendar gets an all-day "Leave: <reason>" event covering the same days, and
the human approves both with a single yes. These tests pin the parts of that
which are easy to get subtly wrong:

- the calendar write happens only after the leave really succeeded,
- it never asks a second confirmation for something already approved,
- and when it fails it says so *beside* the leave, never instead of it. The
  request is filed and irreversible by then; reporting it as a failure would
  be the worst outcome this feature can produce.

Deliberately free of live systems, like `test_mcp_architecture.py`: both
servers are built over fakes, so the assertions are about what the loop
decides rather than what a browser managed. The browser half - Nextcloud's
"All day" switch, and that a spanning event really appears on its middle day -
was verified against a real Calendar 6.5.3 instance.
"""

import json
from pathlib import Path

import pytest

from agent.events import EventEmitter
from agent.loop import AgentLoop, _event_when, _leave_event_title
from agent.mcp_client import McpToolClient
from mcp.server.mcpserver import MCPServer
from ncal.browser_mcp_server import build_server as build_calendar_server

from tests.test_mcp_architecture import FakePage, ScriptedLLM, tool_call

SCRATCH = Path(__file__).parent / "_scratch"


class FakeNcal:
    """A calendar adapter that records rather than clicks.

    Separate from test_mcp_architecture's FakeNcal because this suite needs
    the two things that one hard-codes: a session that can be absent, and a
    create_event that can fail.
    """

    base_url = "http://calendar.invalid"

    def __init__(self, signed_in: bool = True, outcomes=None, events=None):
        self.signed_in = signed_in
        self.outcomes = list(outcomes or [])
        self.created = []
        self.deleted = []
        self.probes = 0
        self.events = list(events or [])

    async def is_signed_in_probe(self, timeout_ms: int = 250):
        self.probes += 1
        return self.signed_in

    async def is_signed_in(self):
        return self.signed_in

    async def list_events(self, **kwargs):
        date = kwargs.get("date")
        return [e for e in self.events if not date or e.get("date") == date]

    async def delete_event(self, **kwargs):
        self.deleted.append(kwargs)
        self.events = [
            e for e in self.events
            if not (e["title"] == kwargs["title"] and e["date"] == kwargs["date"])
        ]
        return {"ok": True, "message": f"Deleted '{kwargs['title']}' from {kwargs['date']}"}

    async def create_event(self, **kwargs):
        self.created.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        return outcome or {
            "ok": True,
            "message": f"Created '{kwargs['title']}' on {kwargs['date']} all day",
        }


class FakeLms:
    """The two LMS tools this flow touches, with the rules stubbed out."""

    def __init__(self, days=1.0, valid=True, apply_ok=True, requests=None):
        self.days = days
        self.valid = valid
        self.apply_ok = apply_ok
        self.applied = []
        self.cancelled = []
        self.requests = requests if requests is not None else []

    def server(self) -> MCPServer:
        server = MCPServer(name="leave-management")
        outer = self

        @server.tool()
        async def validate_leave(
            leave_type: str, start: str, end: str,
            half_day: bool = False, reason: str = None,
        ) -> dict:
            """Dry-run a leave request."""
            if outer.valid:
                return {"ok": True, "working_days": outer.days, "days": outer.days}
            return {
                "ok": False,
                "errors": [{"code": "OVERLAP", "message": "That overlaps request #4."}],
            }

        @server.tool()
        async def read_leave_requests(status: str = None) -> dict:
            """Read the user's leave requests."""
            return {"ok": True, "requests": list(outer.requests)}

        @server.tool()
        async def cancel_leave(request_id: int) -> dict:
            """Cancel a leave request."""
            outer.cancelled.append(request_id)
            for r in outer.requests:
                if r["id"] == request_id:
                    r["status"] = "cancelled"
            return {"ok": True, "status": "cancelled",
                    "message": f"Request #{request_id} cancelled."}

        @server.tool()
        async def apply_leave(
            leave_type: str, start: str, end: str,
            half_day: bool = False, reason: str = None,
        ) -> dict:
            """Submit a leave request."""
            outer.applied.append(
                {"leave_type": leave_type, "start": start, "end": end,
                 "half_day": half_day, "reason": reason}
            )
            if not outer.apply_ok:
                return {"ok": False, "errors": ["The balance moved under you."]}
            return {
                "ok": True,
                "request_id": 77,
                "message": "Leave request #77 submitted.",
            }

        return server


async def connected(lms: FakeLms, calendar: FakeNcal) -> McpToolClient:
    client = McpToolClient()
    await client.connect_in_process("leave-management", lms.server())
    await client.connect_in_process("nextcloud-calendar", build_calendar_server(calendar))
    return client


def make_loop(client, calendar, script, ask):
    loop = AgentLoop(
        page=FakePage(),
        emitter=EventEmitter("leave-calendar-test", SCRATCH / "traces"),
        ask_user=ask,
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url=calendar.base_url,
        llm=ScriptedLLM(script),
        mcp_client=client,
    )
    loop.ncal = calendar
    return loop


def stub_signin(loop, calendar, *, outcome):
    """Stand in for the Nextcloud sign-in handshake.

    Explicit on purpose. Without it these tests reach the right end state by
    accident - the real handshake calls page.goto(), FakePage has no such
    method, and _ensure_calendar_for_leave's except-clause swallows the
    AttributeError. That passes for the wrong reason and would keep passing if
    the handshake were removed entirely.

    outcome "signs_in"  - the human signs in while being asked
    outcome "times_out" - they never do
    outcome "already"   - there was a session all along, so no prompt is shown
    """
    calls = []

    async def handshake(timeout_seconds=None):
        calls.append(timeout_seconds)
        if outcome == "signs_in":
            calendar.signed_in = True
            return
        if outcome == "times_out":
            raise TimeoutError("No successful Nextcloud sign-in detected within 180s.")

    async def already(timeout_seconds=None):
        calls.append(timeout_seconds)

    loop._ensure_ncal_authenticated = already if outcome == "already" else handshake
    return calls


def _yes_recorder(questions):
    async def ask(question: str) -> str:
        questions.append(question)
        return "yes"

    return ask


def _payloads(loop):
    return [json.loads(m["content"]) for m in loop.last_messages if m.get("role") == "tool"]


# The reason has to appear in the user's own words or the grounding gate
# (BUG-015) rejects it before anything is submitted - which is the point of
# that gate, and means every task string below carries its own reason.
APPLY = {
    "leave_type": "ANNUAL", "start": "2027-04-05", "end": "2027-04-05",
    "reason": "dentist appointment",
}
TASK = "apply for annual leave on 5 April 2027, dentist appointment"


def _script(apply_args=None, summary="Applied."):
    return [
        tool_call("c1", "apply_leave", apply_args or APPLY),
        tool_call("c2", "finish", {"summary": summary}),
    ]


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_successful_leave_puts_an_all_day_event_on_the_calendar():
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        assert lms.applied, "the leave itself must still be submitted"
        assert len(calendar.created) == 1, calendar.created
        event = calendar.created[0]
        assert event["title"] == "Leave: dentist appointment"
        assert event["all_day"] is True
        assert event["date"] == "2027-04-05"
        assert event["end_date"] == "2027-04-05"
        # An all-day event carries no times, and ncal.browser rejects the two
        # together - so the loop must not be sending any.
        assert event["start_time"] is None and event["end_time"] is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_event_spans_every_day_of_a_multi_day_leave():
    """One event covering the range, not one per day: an end_date is what the
    editor's second date field is for."""
    lms, calendar = FakeLms(days=3.0), FakeNcal()
    client = await connected(lms, calendar)
    try:
        args = {**APPLY, "start": "2027-04-05", "end": "2027-04-07"}
        loop = make_loop(client, calendar, _script(args), _yes_recorder([]))
        await loop.run("apply for annual leave 5 to 7 April 2027, dentist appointment")

        assert len(calendar.created) == 1
        assert calendar.created[0]["date"] == "2027-04-05"
        assert calendar.created[0]["end_date"] == "2027-04-07"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_half_day_leave_says_so_on_the_calendar():
    """Nextcloud has no half-day, so the event occupies the whole day either
    way. Without the marker the calendar would assert something the leave
    record does not - that the person is away all day."""
    lms, calendar = FakeLms(days=0.5), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script({**APPLY, "half_day": True}), _yes_recorder([]))
        await loop.run(TASK)

        assert calendar.created[0]["title"] == "Leave: dentist appointment (half day)"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_leave_type_and_request_id_travel_in_the_description():
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        assert calendar.created[0]["description"] == "ANNUAL leave, request #77"
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Two decisions, asked in order
# ---------------------------------------------------------------------------


def _answers(*replies):
    """Answer each question in turn, recording what was asked."""
    asked, seq = [], list(replies)

    async def ask(question: str) -> str:
        asked.append(question)
        return seq.pop(0) if seq else "yes"

    return ask, asked


@pytest.mark.asyncio
async def test_the_leave_is_confirmed_on_its_own_terms():
    """The leave's confirmation is about the leave. It used to also promise a
    calendar entry, which coupled two writes to two systems to one answer and
    let the question promise something that could then fail (BUG-037)."""
    ask, asked = _answers("yes", "yes")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        assert "calendar" not in asked[0].lower(), asked[0]
        assert "ANNUAL leave" in asked[0]
        assert "Confirm? (yes/no)" in asked[0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_calendar_is_offered_after_the_leave_is_filed():
    """The second decision, and it is only offered once the leave really
    exists - so a "no" here costs nothing and cannot strand the leave."""
    ask, asked = _answers("yes", "yes")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        assert len(asked) == 2, f"expected two questions, got: {asked}"
        assert "That leave is applied" in asked[1]
        assert 'block' in asked[1] and "Leave: dentist appointment" in asked[1]
        assert lms.applied, "the leave was filed before the calendar was offered"
        assert len(calendar.created) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_declining_the_calendar_leaves_the_leave_alone():
    """The point of asking separately: "no" must mean no calendar entry, not
    no leave."""
    ask, asked = _answers("yes", "no")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        assert calendar.created == [], "declined, so nothing should be created"
        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the leave still stands"
        assert payload["request_id"] == 77
        assert payload["calendar"]["declined"] is True
        # Nothing happened, so the ledger of verified actions says nothing.
        assert len(loop.mutation_log) == 1, loop.mutation_log
        assert "Calendar" not in loop.mutation_log[0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_qualified_yes_is_not_a_no():
    """The exact live failure, trace 223200e8de09. Asked whether to block the
    day out, the user answered "yes but from 9 am to 1 pm" - a yes with a
    correction attached. It was read as a refusal, so they got no entry at all
    AND were told they had declined one. Even "yes please" classifies as
    unclear, so this was not an exotic phrasing.

    BUG-006 in a new place: an unclear reply is usually the user supplying
    information, and this code must not decide which way they meant it."""
    ask, asked = _answers("yes", "yes but from 9 am to 1 pm")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        payload = _payloads(loop)[0]
        cal = payload["calendar"]
        assert cal.get("declined") is not True, "a qualified yes is not a refusal"
        assert cal["unclear"] is True
        # The words reach the model verbatim so it can act on them...
        assert "yes but from 9 am to 1 pm" in payload["message"]
        assert "create_event" in payload["message"]
        assert "start_time" in payload["message"]
        # ...and nothing was written on a guess.
        assert calendar.created == []
        assert payload["ok"] is True and payload["request_id"] == 77
        # Nothing happened, so nothing is claimed as a verified action.
        assert len(loop.mutation_log) == 1, loop.mutation_log
        assert "Calendar" not in loop.mutation_log[0]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_plain_no_is_still_a_no():
    ask, asked = _answers("yes", "no")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        cal = _payloads(loop)[0]["calendar"]
        assert cal["declined"] is True
        assert cal.get("unclear") is not True
        assert calendar.created == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_offer_says_times_are_an_option():
    """The question invites the answer the user actually gave, rather than
    presenting a yes/no it will then mishandle."""
    ask, asked = _answers("yes", "yes")
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        assert "times" in asked[1].lower()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_sign_in_is_only_asked_for_once_the_user_wants_the_entry():
    """Nobody is shown a Nextcloud login for a calendar entry they have not
    asked for - the offer comes first, the sign-in only after a yes."""
    lms, calendar = FakeLms(), FakeNcal(signed_in=False)
    client = await connected(lms, calendar)
    try:
        ask, asked = _answers("yes", "no")
        loop = make_loop(client, calendar, _script(), ask)
        prompted = stub_signin(loop, calendar, outcome="signs_in")
        await loop.run(TASK)

        assert prompted == [], "a declined offer must not open a login"
        assert calendar.created == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_saying_yes_without_a_session_opens_the_sign_in():
    ask, asked = _answers("yes", "yes")
    lms, calendar = FakeLms(), FakeNcal(signed_in=False)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        prompted = stub_signin(loop, calendar, outcome="signs_in")
        await loop.run(TASK)

        assert prompted, "the human was never asked to sign in to Nextcloud"
        assert len(calendar.created) == 1
        assert _payloads(loop)[0]["calendar"]["ok"] is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_never_signing_in_still_lets_the_leave_through():
    """A sign-in the human ignores must not cost them the leave, and must not
    end the run with a TimeoutError either."""
    ask, asked = _answers("yes", "yes")
    lms, calendar = FakeLms(), FakeNcal(signed_in=False)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), ask)
        prompted = stub_signin(loop, calendar, outcome="times_out")
        await loop.run(TASK)

        assert prompted, "it should still have asked"
        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the leave is not collateral damage"
        assert payload["calendar"]["auth_required"] is True
        assert calendar.created == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_leave_flow_waits_less_than_a_calendar_task_would(monkeypatch):
    """45s, not the 180s a calendar task gets. There the login IS the task and
    there is nothing to do without it; here the leave is already filed, so a
    user who does not want the entry should not be held for three minutes.

    The env var is cleared rather than set: this pins the value a real run gets
    with nothing configured, which conftest deliberately overrides for the rest
    of the suite."""
    monkeypatch.delenv("LEAVE_CALENDAR_AUTH_TIMEOUT_SECONDS", raising=False)
    lms, calendar = FakeLms(), FakeNcal(signed_in=False)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        waited = []

        async def handshake(timeout_seconds=None):
            waited.append(timeout_seconds)

        loop._ensure_ncal_authenticated = handshake
        await loop.run(TASK)

        assert waited == [45], f"leave-flow sign-in waited {waited}, expected [45]"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_an_existing_session_is_not_interrupted_by_a_prompt():
    """The handshake returns immediately when a session is already live, so a
    signed-in user never sees a login they did not need."""
    lms, calendar = FakeLms(), FakeNcal(signed_in=True)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        seen = []

        async def real_probe_only(timeout_seconds=None):
            if await loop._ncal_session_live():
                return
            seen.append("prompted")

        loop._ensure_ncal_authenticated = real_probe_only
        await loop.run(TASK)

        assert seen == [], "a signed-in user was shown a sign-in prompt"
        assert len(calendar.created) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_declining_the_leave_writes_to_neither_system():
    async def refuse(question):
        return "no"

    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(summary="Not applied."), refuse)
        await loop.run(TASK)

        assert lms.applied == []
        assert calendar.created == [], "a declined leave must not reach the calendar"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_leave_that_fails_validation_never_reaches_the_calendar():
    lms, calendar = FakeLms(valid=False), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(summary="Blocked."), _yes_recorder([]))
        await loop.run(TASK)

        assert lms.applied == []
        assert calendar.created == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_failed_submission_never_reaches_the_calendar():
    """Pre-flight passed but the real submission did not - the calendar must
    follow the write that actually landed, not the one that was attempted."""
    lms, calendar = FakeLms(apply_ok=False), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(summary="Blocked."), _yes_recorder([]))
        await loop.run(TASK)

        assert lms.applied, "the submission was attempted"
        assert calendar.created == [], "but it failed, so nothing goes on the calendar"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_the_same_leave_is_not_booked_onto_the_calendar_twice():
    """A model that calls apply_leave again after it succeeded would otherwise
    leave a permanent duplicate: each Save mints a fresh UUID, so the second
    event is invisible to everything except the user's calendar (BUG-018)."""
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, [
            tool_call("c1", "apply_leave", APPLY),
            tool_call("c2", "apply_leave", APPLY),
            tool_call("c3", "finish", {"summary": "Applied."}),
        ], _yes_recorder([]))
        await loop.run(TASK)

        assert len(calendar.created) == 1, calendar.created
        assert _payloads(loop)[1]["calendar"]["already_present"] is True
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# When the calendar half fails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_calendar_failure_does_not_make_the_leave_look_failed():
    """The request is filed and irreversible by the time this can happen.
    Reporting it as a failed application would be a lie the user cannot
    check without going and looking at the LMS themselves."""
    lms = FakeLms()
    calendar = FakeNcal(outcomes=[{"ok": False, "error": "the popover never opened"}])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the leave succeeded and must be reported that way"
        assert payload["request_id"] == 77
        assert payload["calendar"]["ok"] is False
        assert "popover never opened" in payload["message"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_calendar_failure_is_a_ledger_line_of_its_own():
    """The ledger footer is hidden for a single clean mutation (BUG-008) and
    shown when there is a discrepancy worth seeing. A filed leave whose day
    is missing from the calendar is exactly that discrepancy."""
    lms = FakeLms()
    calendar = FakeNcal(outcomes=[{"ok": False, "error": "the popover never opened"}])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        final = await loop.run(TASK)

        assert len(loop.mutation_log) == 2, loop.mutation_log
        assert "succeeded" in loop.mutation_log[0]
        assert "NOT created" in loop.mutation_log[1]
        assert "Verified outcome" in final
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_an_unverified_calendar_write_is_never_called_a_failure():
    """The editor did not close after Save, so the CalDAV PUT may already have
    landed. Reported as "not created" the model would create a duplicate that
    each Save mints a fresh UUID for - permanent, and invisible to everything
    except the user's calendar (BUG-018). It is sent to verify instead."""
    from ncal.browser import EventMayExistError

    lms = FakeLms()
    calendar = FakeNcal(outcomes=[EventMayExistError("editor did not close after Save")])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the leave still succeeded"
        assert payload["calendar"]["may_have_been_created"] is True
        assert "may or may not exist" in payload["message"]
        assert "list_events" in payload["message"]
        assert "do NOT call create_event" in payload["message"]
        assert "may or may not have been created" in loop.mutation_log[1]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_deterministic_failure_is_not_retried_forever():
    """Trace 4acd1d16c8fd: create_event could not find its button (the window
    was too narrow), failed identically every time, and the model retried four
    times at ~32s each because the result said retrying was safe. Safe and
    worth it are different claims; after the second identical failure it is
    told to stop."""
    from ncal.browser import ToolError as NcalToolError

    lms = FakeLms()
    calendar = FakeNcal(outcomes=[NcalToolError("no Create new event button")] * 6)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, [
            tool_call("c1", "apply_leave", APPLY),
            tool_call("c2", "create_event", {
                "title": "Leave: dentist appointment", "date": "2027-04-05", "all_day": True,
            }),
            tool_call("c3", "create_event", {
                "title": "Leave: dentist appointment", "date": "2027-04-05", "all_day": True,
            }),
            tool_call("c4", "create_event", {
                "title": "Leave: dentist appointment", "date": "2027-04-05", "all_day": True,
            }),
            tool_call("c5", "finish", {"summary": "Could not add it."}),
        ], _yes_recorder([]))
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        payloads = _payloads(loop)
        # The apply carries the first failure; each later create_event is its own.
        gave_up = [p for p in payloads if p.get("give_up")]
        assert gave_up, "the model was never told to stop retrying"
        assert "Do NOT call create_event again" in gave_up[0]["message"]
        assert "not a transient glitch" in gave_up[0]["message"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_success_clears_the_failure_count():
    """A later, legitimate attempt must not inherit an earlier run of bad luck."""
    from ncal.browser import ToolError as NcalToolError

    lms = FakeLms()
    calendar = FakeNcal(outcomes=[NcalToolError("transient"), None])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, [
            tool_call("c1", "apply_leave", APPLY),
            tool_call("c2", "create_event", {
                "title": "Leave: dentist appointment", "date": "2027-04-05", "all_day": True,
            }),
            tool_call("c3", "finish", {"summary": "Added."}),
        ], _yes_recorder([]))
        stub_signin(loop, calendar, outcome="already")
        await loop.run(TASK)

        assert not loop._event_failures, f"count should be cleared: {loop._event_failures}"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_clean_run_stays_a_single_ledger_line():
    """Both halves worked, so there is nothing for the footer to catch and it
    stays out of the user's way - the behaviour BUG-008 established."""
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        final = await loop.run(TASK)

        assert len(loop.mutation_log) == 1, loop.mutation_log
        assert "Calendar: Created 'Leave: dentist appointment'" in loop.mutation_log[0]
        assert "Verified outcome" not in final
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_broken_calendar_browser_is_reported_not_raised():
    """An exception escaping here would end the run with a stack trace after
    the leave had already been filed."""
    class Exploding(FakeNcal):
        async def is_signed_in_probe(self, timeout_ms: int = 250):
            raise RuntimeError("target page has been closed")

        async def is_signed_in(self):
            raise RuntimeError("target page has been closed")

    lms, calendar = FakeLms(), Exploding()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the leave is not collateral damage"
        assert payload["calendar"]["ok"] is False
        # A dead browser is NOT a declined login, and must not be reported as
        # one - that would be a guess dressed as a fact.
        assert payload["calendar"]["auth_required"] is False
        assert "could not be reached" in payload["calendar"]["error"]
        assert "target page has been closed" in payload["calendar"]["error"]
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# The strings themselves
# ---------------------------------------------------------------------------


def test_leave_event_title_uses_the_users_own_reason():
    assert _leave_event_title("dentist appointment") == "Leave: dentist appointment"
    assert _leave_event_title("  moving house  ") == "Leave: moving house"
    assert _leave_event_title("dentist", half_day=True) == "Leave: dentist (half day)"


def test_event_when_reads_the_same_in_a_confirmation_and_a_refusal():
    assert _event_when("2027-04-05") == "2027-04-05 (all day)"
    assert _event_when("2027-04-05", "2027-04-07") == "2027-04-05 to 2027-04-07 (all day)"
    assert (
        _event_when("2027-04-05", None, "09:00", "10:00")
        == "2027-04-05 from 09:00 to 10:00"
    )


# ---------------------------------------------------------------------------
# The other direction: cancelling gives the day back
# ---------------------------------------------------------------------------
#
# The half that was missing. Applying leave put a day on the calendar and
# cancelling it left the day there, so the calendar went on saying the person
# was away on a day they were working - and nothing in the chat said so, which
# is the failure mode this codebase treats as worst.

CANCEL_ROW = {
    "id": 3, "type": "Casual Leave", "start_date": "2026-09-22",
    "end_date": "2026-09-22", "dates": "22 September 2026", "days": "1",
    "reason": "family event", "status": "pending",
}
EVENT = {"title": "Leave: family event", "time": "", "date": "2026-09-22"}


def _cancel_script(request_id=3, summary="Cancelled."):
    return [
        tool_call("c1", "cancel_leave", {"request_id": request_id}),
        tool_call("c2", "finish", {"summary": summary}),
    ]


@pytest.mark.asyncio
async def test_cancelling_offers_to_take_the_day_back_off_the_calendar():
    ask, asked = _answers("yes", "yes")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[dict(EVENT)])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert lms.cancelled == [3]
        assert len(asked) == 2, asked
        # The second question names the event it found, rather than asking the
        # user to trust that the right one will be picked (BUG-023).
        assert '"Leave: family event"' in asked[1]
        assert "That leave is cancelled" in asked[1]
        assert [(d["title"], d["date"]) for d in calendar.deleted] == [
            ("Leave: family event", "2026-09-22")
        ]
        assert calendar.events == [], "the day should be free again"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_declining_leaves_the_event_in_place_and_the_cancellation_stands():
    ask, asked = _answers("yes", "no")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[dict(EVENT)])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert lms.cancelled == [3], "the cancellation is not undone by declining"
        assert calendar.deleted == []
        assert _payloads(loop)[0]["calendar"]["declined"] is True
        assert len(loop.mutation_log) == 1, loop.mutation_log
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_qualified_answer_on_the_cancel_side_also_reaches_the_model():
    ask, asked = _answers("yes", "yes but keep it as a reminder")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[dict(EVENT)])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        payload = _payloads(loop)[0]
        assert payload["calendar"]["unclear"] is True
        assert "yes but keep it as a reminder" in payload["message"]
        assert "delete_event" in payload["message"]
        assert calendar.deleted == [], "nothing removed on a guess"
        assert lms.cancelled == [3], "the cancellation still stands"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_leave_with_no_calendar_entry_asks_nothing():
    """The question is only worth asking about something that is really there.
    Request #1 in the user's own data had no event, and being asked whether to
    delete a thing that does not exist is noise."""
    ask, asked = _answers("yes")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[])  # nothing on that day
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert lms.cancelled == [3]
        assert len(asked) == 1, f"only the cancellation should be asked about: {asked}"
        assert _payloads(loop)[0]["calendar"]["nothing_to_remove"] is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_an_unrelated_event_on_the_same_day_is_never_offered():
    """Deleting the wrong event cannot be undone, so the match is on the exact
    title this feature would have written - not on "something that day"."""
    ask, asked = _answers("yes")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[
        {"title": "Dentist", "time": "09:00", "date": "2026-09-22"},
        {"title": "Leave: someone else's reason", "time": "", "date": "2026-09-22"},
    ])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert len(asked) == 1, f"nothing matched, so nothing should be offered: {asked}"
        assert calendar.deleted == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_half_day_leaves_event_is_still_found():
    """Whether a leave was a half day is not reliably recoverable from a
    rendered row, so both spellings of the title are candidates."""
    ask, asked = _answers("yes", "yes")
    lms = FakeLms(requests=[dict(CANCEL_ROW, days="0.5")])
    calendar = FakeNcal(events=[
        {"title": "Leave: family event (half day)", "time": "", "date": "2026-09-22"}
    ])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert [(d["title"], d["date"]) for d in calendar.deleted] == [
            ("Leave: family event (half day)", "2026-09-22")
        ]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_failed_cancellation_never_reaches_the_calendar():
    ask, asked = _answers("no")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(events=[dict(EVENT)])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(summary="Stopped."), ask)
        stub_signin(loop, calendar, outcome="already")
        await loop.run("cancel my leave on 22 september")

        assert lms.cancelled == []
        assert calendar.deleted == []
        assert len(asked) == 1, "a refused cancellation asks nothing about the calendar"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_calendar_failure_does_not_make_the_cancellation_look_failed():
    """Same rule as the apply side: the LMS write already happened and is not
    undone by the calendar half going wrong."""
    ask, asked = _answers("yes", "yes")
    lms = FakeLms(requests=[dict(CANCEL_ROW)])
    calendar = FakeNcal(signed_in=False, events=[dict(EVENT)])
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _cancel_script(), ask)
        stub_signin(loop, calendar, outcome="times_out")
        await loop.run("cancel my leave on 22 september")

        payload = _payloads(loop)[0]
        assert payload["ok"] is True, "the cancellation succeeded and must say so"
        assert payload["calendar"]["ok"] is False
        assert len(loop.mutation_log) == 2, loop.mutation_log
        assert "Cancelled request #3 - succeeded." in loop.mutation_log[0]
        assert "NOT removed" in loop.mutation_log[1]
    finally:
        await client.aclose()
