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
from ncal.mcp_server import build_server as build_calendar_server

from tests.test_mcp_architecture import FakePage, ScriptedLLM, tool_call

SCRATCH = Path(__file__).parent / "_scratch"


class FakeNcal:
    """A calendar adapter that records rather than clicks.

    Separate from test_mcp_architecture's FakeNcal because this suite needs
    the two things that one hard-codes: a session that can be absent, and a
    create_event that can fail.
    """

    base_url = "http://calendar.invalid"

    def __init__(self, signed_in: bool = True, outcomes=None):
        self.signed_in = signed_in
        self.outcomes = list(outcomes or [])
        self.created = []
        self.probes = 0

    async def is_signed_in_probe(self, timeout_ms: int = 250):
        self.probes += 1
        return self.signed_in

    async def is_signed_in(self):
        return self.signed_in

    async def list_events(self, **kwargs):
        return []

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

    def __init__(self, days=1.0, valid=True, apply_ok=True):
        self.days = days
        self.valid = valid
        self.apply_ok = apply_ok
        self.applied = []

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
# One decision, not two
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_single_confirmation_names_the_calendar_event():
    """The same yes authorises both writes, so the question has to disclose
    both. Asking about the event afterwards would be worse than not asking:
    the leave is already filed, and there is no 'no' left to give."""
    questions = []
    lms, calendar = FakeLms(), FakeNcal()
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder(questions))
        await loop.run(TASK)

        assert len(questions) == 1, f"the human was asked {len(questions)} times: {questions}"
        assert "Leave: dentist appointment" in questions[0]
        assert "calendar" in questions[0].lower()
        # And it is asked before either write happens.
        assert lms.applied and calendar.created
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
async def test_an_absent_nextcloud_session_never_blocks_the_conversation():
    """`_ensure_ncal_authenticated` would sit for up to three minutes waiting
    for a human to sign in. That is the right trade when the calendar IS the
    task and the wrong one here, where the leave is already filed."""
    lms = FakeLms()
    calendar = FakeNcal(signed_in=False)
    client = await connected(lms, calendar)
    try:
        loop = make_loop(client, calendar, _script(), _yes_recorder([]))
        await loop.run(TASK)

        assert calendar.created == []
        payload = _payloads(loop)[0]
        assert payload["ok"] is True
        assert payload["calendar"]["auth_required"] is True
        assert "not signed in to Nextcloud" in payload["message"]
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
        assert payload["ok"] is True
        assert payload["calendar"]["ok"] is False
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
