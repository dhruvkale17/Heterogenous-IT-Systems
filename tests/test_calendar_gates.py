"""Calendar gates: the confirmation ledger (BUG-018), block_calendar's leave
precondition (BUG-019), the auth probe (BUG-021), pre-save field verification
(BUG-022) and delete_event (BUG-023).

Two levels, same split as `test_approvals.py`. The ledger tests replace
`loop.ncal.create_event` with a recorder so each failure mode - failed before
the write, failed after the write, succeeded - can be produced on demand;
they are about what the *loop* does with each outcome, and driving a real
Nextcloud could not produce a post-Save failure reliably anyway.
`block_calendar`'s precondition tests do hit the live LMS, because the whole
point of that gate is what the real leave record says.

Dates come from `_free_window`, which reads the live list and picks a
range nothing touches, and every request created here is cancelled in a
finally block:
these tests read the *whole* leave list to compute coverage, so anything they
leak would change what a later run of themselves sees (BUG-009's lesson).
"""

import asyncio
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent.browser import AgentBrowser
from agent.events import EventEmitter
from agent.loop import AgentLoop, BLOCK_END_TIME, BLOCK_EVENT_TITLE, BLOCK_START_TIME
from agent import browser as browser_tools
from ncal.browser import EventMayExistError, NextcloudBrowser, ToolError as NcalToolError

from tests.test_agent_loop import FakeLLM, tool_call

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"

EVENT_ARGS = {
    "title": "team meeting",
    "date": "2026-08-17",
    "start_time": "14:00",
    "end_time": "15:00",
}
# Contains "team meeting", so the grounding check on create_event's title
# passes for EVENT_ARGS without each test having to think about it.
EVENT_TASK = "book a team meeting"


async def _free_window(page, length: int) -> tuple:
    """The first Monday-anchored window of `length` days that no live leave
    request touches, returned as (start, end).

    Reads the real list rather than computing a fixed offset, which is the
    durable fix BUGS.md (BUG-017) names for exactly this class of fixture
    bug: a hardcoded date is only clear until some earlier run leaks a
    request onto it, and then the test fails in a way that reads like a
    product bug. Anything already on the calendar is simply skipped over.

    Bounded inside the current year: balances only exist for 2026, so a
    window that drifted into January would fail with "No allocation exists".
    """
    rows = await browser_tools.read_leave_requests(page, None)
    occupied: set = set()
    for row in rows:
        if (row.get("status") or "").strip().lower() not in ("pending", "approved"):
            continue
        start, end = row.get("start_date"), row.get("end_date")
        if not start or not end:
            continue
        start, end = date.fromisoformat(start), date.fromisoformat(end)
        for i in range((end - start).days + 1):
            occupied.add(start + timedelta(days=i))

    today = date.today()
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=4)
    for _ in range(40):
        window = [monday + timedelta(days=i) for i in range(length)]
        if window[-1].year != today.year:
            break
        if not any(d in occupied for d in window):
            return window[0], window[-1]
        monday += timedelta(weeks=1)
    raise AssertionError("no free leave window left this year - reset lms.db")


@pytest.fixture
async def authed_page():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "calendar_gates_storage_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    emitter = EventEmitter("calendar-gates-test", SCRATCH / "traces")

    async def simulate_human_login():
        await asyncio.sleep(1.0)
        page = browser.page
        await page.get_by_test_id("login-email").fill("alice@corp.com")
        await page.get_by_test_id("login-password").fill("demo1234")
        await page.get_by_test_id("login-submit").click()

    login_task = asyncio.create_task(simulate_human_login())
    await browser.ensure_authenticated(emitter, API_URL, force=True, timeout_seconds=20)
    await login_task

    yield browser.page
    await browser.stop()


def make_loop(page, script, ask_user_fn):
    emitter = EventEmitter("calendar-gates-test", SCRATCH / "traces")
    loop = AgentLoop(
        page=page,
        emitter=emitter,
        ask_user=ask_user_fn,
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url=os.getenv("NEXTCLOUD_URL", "http://localhost:8080"),
        llm=FakeLLM(script),
    )

    # The Nextcloud auth handshake is not what these tests are about, and it
    # would otherwise navigate to a real Nextcloud and block for a human.
    # Stubbed as a method rather than by presetting _ncal_authed, because
    # run() deliberately clears that flag at the start of every run.
    async def _already_authenticated() -> None:
        return None

    loop._ensure_ncal_authenticated = _already_authenticated
    return loop


class RecordingCalendar:
    """Stands in for ncal.create_event, replaying a scripted outcome per call."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else {"ok": True, "message": "Created"}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _yes_recorder(questions):
    async def ask(question: str) -> str:
        questions.append(question)
        return "yes"

    return ask


def _tool_payloads(loop):
    return [json.loads(m["content"]) for m in loop.last_messages if m.get("role") == "tool"]


# ---------------------------------------------------------------------------
# BUG-018 - the confirmation ledger
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_identical_event_is_not_reconfirmed_after_a_pre_write_failure(authed_page):
    """The exact failure from trace d00148d11c36: the human confirmed, the
    browser flaked before writing anything, and the retry asked them to
    approve the identical event a second time."""
    questions = []
    script = [
        tool_call("c1", "create_event", EVENT_ARGS),
        tool_call("c2", "create_event", EVENT_ARGS),
        tool_call("c3", "finish", {"summary": "Created the meeting."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    calendar = RecordingCalendar(
        [NcalToolError("Timeout 15000ms exceeded waiting for Create new event")]
    )
    loop.ncal.create_event = calendar

    await loop.run(EVENT_TASK)

    assert len(calendar.calls) == 2, "the retry should have reached the browser"
    assert len(questions) == 1, f"human was asked {len(questions)}x for one event: {questions}"
    assert _tool_payloads(loop)[1]["ok"] is True


@pytest.mark.asyncio
async def test_a_changed_event_is_always_reconfirmed(authed_page):
    """The ledger keys on every field the human was shown, so it can only
    ever suppress a question about something they already approved."""
    questions = []
    changed = {**EVENT_ARGS, "start_time": "16:00"}
    script = [
        tool_call("c1", "create_event", EVENT_ARGS),
        tool_call("c2", "create_event", changed),
        tool_call("c3", "finish", {"summary": "Created the meeting."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.create_event = RecordingCalendar([NcalToolError("cold navigation")])

    await loop.run(EVENT_TASK)

    assert len(questions) == 2, "a different time must be confirmed on its own terms"
    assert "16:00" in questions[1]


@pytest.mark.asyncio
async def test_a_post_write_failure_is_never_silently_retried(authed_page):
    """The one case where suppressing the question would be dangerous: the
    CalDAV PUT may already have landed, and each Save issues a fresh UUID, so
    a silent retry would leave a duplicate on a real calendar."""
    questions = []
    script = [
        tool_call("c1", "create_event", EVENT_ARGS),
        tool_call("c2", "create_event", EVENT_ARGS),
        tool_call("c3", "finish", {"summary": "Checked the calendar."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.create_event = RecordingCalendar(
        [EventMayExistError("Event editor did not close after Save")]
    )

    await loop.run(EVENT_TASK)

    first = _tool_payloads(loop)[0]
    assert first["ok"] is False
    assert first["may_have_been_created"] is True
    assert "list_events" in first["message"], "model must be sent to verify, not retry"
    assert len(questions) == 2, "an unverified write must not inherit the old confirmation"


@pytest.mark.asyncio
async def test_creating_the_same_event_twice_is_refused(authed_page):
    """A model that loops on create_event after a success would otherwise
    put a second identical event on the calendar, invisibly."""
    questions = []
    script = [
        tool_call("c1", "create_event", EVENT_ARGS),
        tool_call("c2", "create_event", EVENT_ARGS),
        tool_call("c3", "finish", {"summary": "Already on the calendar."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    calendar = RecordingCalendar([{"ok": True, "message": "Created"}])
    loop.ncal.create_event = calendar

    await loop.run(EVENT_TASK)

    assert len(calendar.calls) == 1, "the second call must not reach the browser"
    second = _tool_payloads(loop)[1]
    assert second["ok"] is False
    assert second["already_created"] is True


# ---------------------------------------------------------------------------
# BUG-029/030/031 - reach, a single confirmation for a move, and time sanity
# ---------------------------------------------------------------------------


class RecordingLister:
    def __init__(self, by_date=None, default=None):
        self.by_date = by_date or {}
        self.default = default if default is not None else []
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("date"):
            return list(self.by_date.get(kwargs["date"], []))
        return list(self.default)


@pytest.mark.asyncio
async def test_a_far_future_day_can_be_read_directly(authed_page):
    """BUG-029: list_events took only today/tomorrow/this_week, so anything
    past this week was unreachable. Confirmed live - the model cycled the
    presets, then told the user the tool could not see the date."""
    far = (date.today() + timedelta(days=210)).isoformat()
    lister = RecordingLister(by_date={far: [{"title": "Board review", "time": "9:00 AM - 10:00 AM"}]})
    script = [
        tool_call("c1", "list_events", {"date": far}),
        tool_call("c2", "finish", {"summary": "Read it."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.list_events = lister

    await loop.run("what is on my calendar seven months out?")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is True
    assert [e["title"] for e in payload["events"]] == ["Board review"]
    assert lister.calls[0]["date"] == far


@pytest.mark.asyncio
async def test_a_nullish_range_is_not_read_as_an_empty_calendar(authed_page):
    """`range: null` used to fall through to today, so the model read an empty
    day as an empty calendar and gave up (BUG-026's shape, here)."""
    lister = RecordingLister(default=[{"title": "Example event", "time": "12:00 PM - 1:00 PM"}])
    script = [
        tool_call("c1", "list_events", {"range": "None"}),
        tool_call("c2", "finish", {"summary": "Read it."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.list_events = lister

    await loop.run("show my calendar")

    assert lister.calls[0]["range"] is None, "the string 'None' must not reach the browser layer"
    assert _tool_payloads(loop)[0]["events"]


@pytest.mark.asyncio
async def test_moving_an_event_asks_once_and_keeps_the_time(authed_page):
    """BUG-030: rescheduling ran as delete+create, so the user approved two
    scary questions for one intention - and approving the delete but
    declining the create would have destroyed the event."""
    questions = []
    today = date.today()
    frm, to = (today + timedelta(days=90)).isoformat(), (today + timedelta(days=97)).isoformat()
    lister = RecordingLister(by_date={frm: [{"title": "Client lunch", "time": "12:00 PM - 2:00 PM"}]})
    creator = RecordingCalendar([{"ok": True, "message": "Created"}])
    deleter = RecordingDeleter([{"ok": True, "message": "Deleted"}])

    script = [
        tool_call("c1", "move_event", {"title": "Client lunch", "from_date": frm, "to_date": to}),
        tool_call("c2", "finish", {"summary": "Moved."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.list_events, loop.ncal.create_event, loop.ncal.delete_event = lister, creator, deleter

    await loop.run("move my client lunch a week later")

    assert len(questions) == 1, f"a move must cost ONE confirmation: {questions}"
    assert "Move" in questions[0] and "Client lunch" in questions[0]
    # The existing time is carried over rather than re-invented.
    assert creator.calls[0]["start_time"] == "12:00"
    assert creator.calls[0]["end_time"] == "14:00"
    assert creator.calls[0]["date"] == to
    assert deleter.calls[0]["date"] == frm
    assert _tool_payloads(loop)[0]["ok"] is True


@pytest.mark.asyncio
async def test_a_move_creates_before_it_deletes(authed_page):
    """If the copy cannot be made, the original must still be there. A
    duplicate is recoverable; a deleted event with no replacement is not."""
    today = date.today()
    frm, to = (today + timedelta(days=60)).isoformat(), (today + timedelta(days=61)).isoformat()
    lister = RecordingLister(by_date={frm: [{"title": "Standup", "time": "9:00 AM - 9:30 AM"}]})
    creator = RecordingCalendar([NcalToolError("could not open the editor")])
    deleter = RecordingDeleter([])

    script = [
        tool_call("c1", "move_event", {"title": "Standup", "from_date": frm, "to_date": to}),
        tool_call("c2", "finish", {"summary": "Could not move."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.list_events, loop.ncal.create_event, loop.ncal.delete_event = lister, creator, deleter

    await loop.run("move standup")

    assert deleter.calls == [], "nothing may be deleted when the copy failed"
    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert "left exactly where it was" in payload["message"]


@pytest.mark.asyncio
async def test_a_half_finished_move_is_reported_as_a_duplicate(authed_page):
    """Created but not removed is not a move, and must not be described as
    one - the user needs to know a duplicate exists and where."""
    today = date.today()
    frm, to = (today + timedelta(days=40)).isoformat(), (today + timedelta(days=47)).isoformat()
    lister = RecordingLister(by_date={frm: [{"title": "Review", "time": "3:00 PM - 4:00 PM"}]})
    script = [
        tool_call("c1", "move_event", {"title": "Review", "from_date": frm, "to_date": to}),
        tool_call("c2", "finish", {"summary": "Partial."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.list_events = lister
    loop.ncal.create_event = RecordingCalendar([{"ok": True, "message": "Created"}])
    loop.ncal.delete_event = RecordingDeleter([{"ok": False, "error": "still on the calendar"}])

    await loop.run("move review")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert payload["partial"] is True
    assert "both" in payload["message"] and "duplicate" in payload["message"]


@pytest.mark.asyncio
async def test_moving_an_event_that_is_not_there_says_what_is(authed_page):
    today = date.today()
    frm, to = (today + timedelta(days=30)).isoformat(), (today + timedelta(days=31)).isoformat()
    lister = RecordingLister(by_date={frm: [{"title": "Something else", "time": "1:00 PM - 2:00 PM"}]})
    script = [
        tool_call("c1", "move_event", {"title": "Client lunch", "from_date": frm, "to_date": to}),
        tool_call("c2", "finish", {"summary": "Not found."}),
    ]
    questions = []
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.list_events = lister
    loop.ncal.create_event = RecordingCalendar([])
    loop.ncal.delete_event = RecordingDeleter([])

    await loop.run("move client lunch")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert "Something else" in payload["error"]
    assert questions == [], "nothing to move must not reach a confirmation"


# ---------------------------------------------------------------------------
# BUG-032/033/035 - one decision, one answer, and a readable result
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_yes_given_to_the_model_settles_the_pending_confirmation(authed_page):
    """BUG-033, exactly as observed: the user typed "ys", the gate read it as
    unclear, the model asked again in its own words, the user said "yes" -
    and the gate asked a THIRD time because that yes went to ask_user. One
    decision must cost one answer, wherever it is given."""
    asked = []
    # A genuinely unclear first reply - "ys" is now simply accepted as a
    # typo, so it no longer reaches this path at all.
    replies = iter(["hang on, which one?", "yes"])

    async def human(question: str) -> str:
        asked.append(question)
        return next(replies, "yes")

    args = {"title": "Seminar Presentation", "date": "2026-11-24"}
    script = [
        tool_call("c1", "delete_event", args),
        tool_call("c2", "ask_user", {"question": "Delete it? Please reply yes or no."}),
        tool_call("c3", "delete_event", args),
        tool_call("c4", "finish", {"summary": "Deleted."}),
    ]
    loop = make_loop(authed_page, script, human)
    deleter = RecordingDeleter([{"ok": True, "message": "Deleted 'Seminar Presentation' from 2026-11-24"}])
    loop.ncal.delete_event = deleter

    await loop.run("delete the seminar presentation")

    # The gate must NOT ask again after the model's ask_user got a yes.
    gate_questions = [q for q in asked if "Delete the calendar event" in q]
    assert len(gate_questions) == 1, f"gate asked {len(gate_questions)}x: {asked}"
    assert len(deleter.calls) == 1, "the delete should run once, after the yes"


@pytest.mark.asyncio
async def test_a_typo_for_yes_is_accepted_at_the_gate(authed_page):
    """BUG-032: "ys" cost a full clarification round trip. It is a typo, not
    an ambiguity - unlike "it's a doctor appointment", which must still be
    treated as unclear (BUG-006)."""
    asked = []

    async def human(question: str) -> str:
        asked.append(question)
        return "ys"

    script = [
        tool_call("c1", "delete_event", {"title": "team meeting", "date": "2026-08-17"}),
        tool_call("c2", "finish", {"summary": "Deleted."}),
    ]
    loop = make_loop(authed_page, script, human)
    deleter = RecordingDeleter([{"ok": True, "message": "Deleted"}])
    loop.ncal.delete_event = deleter

    await loop.run("delete team meeting")

    assert len(asked) == 1, "a typo must not trigger a clarification round trip"
    assert len(deleter.calls) == 1


@pytest.mark.asyncio
async def test_the_delete_confirmation_does_not_overstate_the_stakes(authed_page):
    """Nextcloud moves deleted events to a trash bin, so "permanently ...
    cannot be undone" was simply untrue - and it made every delete prompt
    heavier than it needed to be."""
    questions = []
    script = [
        tool_call("c1", "delete_event", {"title": "team meeting", "date": "2026-08-17"}),
        tool_call("c2", "finish", {"summary": "Deleted."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.delete_event = RecordingDeleter([{"ok": True, "message": "Deleted"}])

    await loop.run("delete team meeting")

    assert "trash" in questions[0].lower()
    assert "cannot be undone" not in questions[0].lower()


@pytest.mark.asyncio
async def test_the_final_message_states_the_outcome_not_the_process(authed_page):
    """BUG-035: the user was told "The user confirmed with yes after a
    clarification step, and the deletion was completed successfully." They
    only wanted to know the event was gone."""
    script = [
        tool_call("c1", "delete_event", {"title": "team meeting", "date": "2026-08-17"}),
        tool_call(
            "c2", "finish",
            {"summary": "The user confirmed with yes after a clarification step, and the "
                        "deletion was completed successfully."},
        ),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.delete_event = RecordingDeleter(
        [{"ok": True, "message": "Deleted 'team meeting' from 2026-08-17"}]
    )

    result = await loop.run("delete team meeting")

    assert result == "Deleted 'team meeting' from 2026-08-17"
    assert "confirmed with yes" not in result
    assert "clarification step" not in result


@pytest.mark.asyncio
async def test_retiming_an_event_on_the_same_day_costs_one_confirmation(authed_page):
    """BUG-030's remaining half: move_event refused a same-day change, so
    the model fell back to delete + create and the user approved twice."""
    questions = []
    day = (date.today() + timedelta(days=45)).isoformat()
    lister = RecordingLister(by_date={day: [{"title": "Client lunch", "time": "10:00 AM - 11:00 AM"}]})
    creator = RecordingCalendar([{"ok": True, "message": "Created"}])
    deleter = RecordingDeleter([{"ok": True, "message": "Deleted"}])

    script = [
        tool_call("c1", "move_event", {
            "title": "Client lunch", "from_date": day, "to_date": day,
            "start_time": "12:00", "end_time": "14:00",
        }),
        tool_call("c2", "finish", {"summary": "Changed."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.list_events, loop.ncal.create_event, loop.ncal.delete_event = lister, creator, deleter

    await loop.run("move my client lunch to 12 to 2")

    assert len(questions) == 1, f"a retime must cost ONE confirmation: {questions}"
    assert "Change" in questions[0] and "12:00-14:00" in questions[0]
    # Old copy removed BEFORE the new one is written: same title and date
    # means delete_event could not otherwise tell them apart.
    assert deleter.calls and creator.calls
    assert _tool_payloads(loop)[0]["ok"] is True


# ---------------------------------------------------------------------------
# BUG-023 - delete_event, and the gate around it
# ---------------------------------------------------------------------------


class RecordingDeleter:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else {"ok": True, "message": "Deleted"}
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.asyncio
async def test_deleting_an_event_requires_confirmation(authed_page):
    questions = []
    args = {"title": "team lunch", "date": "2026-08-20"}
    script = [
        tool_call("c1", "delete_event", args),
        tool_call("c2", "finish", {"summary": "Deleted."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    deleter = RecordingDeleter([{"ok": True, "message": "Deleted 'team lunch' from 2026-08-20"}])
    loop.ncal.delete_event = deleter

    await loop.run("delete the team lunch event")

    assert len(questions) == 1
    assert "Delete the calendar event" in questions[0]
    assert "team lunch" in questions[0]
    # Wording deliberately no longer says "permanently ... cannot be undone":
    # Nextcloud trashes the event rather than destroying it.
    assert "trash" in questions[0].lower()
    assert len(deleter.calls) == 1
    call = deleter.calls[0]
    assert (call["title"], call["date"]) == ("team lunch", "2026-08-20")
    # Diagnostics land somewhere per-run so a selector failure leaves the DOM
    # and a screenshot behind instead of only a message.
    assert call["artifact_dir"] is not None


@pytest.mark.asyncio
async def test_a_retried_delete_is_not_reconfirmed(authed_page):
    """BUG-028: the browser failed to reach the Delete control repeatedly and
    every attempt re-asked - the same deletion was put to the user five times
    in one live run. A delete is never ambiguous (the day is read back), so
    replaying a confirmed one is safe."""
    questions = []
    args = {"title": "team meeting", "date": "2026-08-17"}
    script = [
        tool_call("c1", "delete_event", args),
        tool_call("c2", "delete_event", args),
        tool_call("c3", "delete_event", args),
        tool_call("c4", "finish", {"summary": "Deleted."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    deleter = RecordingDeleter(
        [
            NcalToolError("Timeout waiting for the actions menu"),
            NcalToolError("Timeout waiting for the actions menu"),
            {"ok": True, "message": "Deleted 'team meeting' from 2026-08-17"},
        ]
    )
    loop.ncal.delete_event = deleter

    await loop.run("delete the team meeting")

    assert len(deleter.calls) == 3, "each retry should still reach the browser"
    assert len(questions) == 1, f"asked {len(questions)}x for one deletion: {questions}"


@pytest.mark.asyncio
async def test_a_different_event_is_still_confirmed_on_its_own_terms(authed_page):
    questions = []
    script = [
        tool_call("c1", "delete_event", {"title": "team meeting", "date": "2026-08-17"}),
        tool_call("c2", "delete_event", {"title": "team lunch", "date": "2026-08-20"}),
        tool_call("c3", "finish", {"summary": "Done."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    loop.ncal.delete_event = RecordingDeleter(
        [{"ok": True, "message": "Deleted"}, {"ok": True, "message": "Deleted"}]
    )

    await loop.run("delete the team meeting and the team lunch")

    assert len(questions) == 2, "a second, different event must be confirmed separately"
    assert "team lunch" in questions[1]


@pytest.mark.asyncio
async def test_declining_a_delete_removes_nothing(authed_page):
    async def deny(question: str) -> str:
        return "no"

    script = [
        tool_call("c1", "delete_event", {"title": "team lunch", "date": "2026-08-20"}),
        tool_call("c2", "finish", {"summary": "Left it alone."}),
    ]
    loop = make_loop(authed_page, script, deny)
    deleter = RecordingDeleter([])
    loop.ncal.delete_event = deleter

    await loop.run("delete the team lunch event")

    assert deleter.calls == [], "a declined delete must never reach the browser"
    assert _tool_payloads(loop)[0]["ok"] is False


@pytest.mark.asyncio
async def test_a_delete_that_did_not_take_is_reported_as_failure(authed_page):
    """The browser layer re-reads the day and refuses to claim success while
    the event is still there - a silent no-op delete is worse than a loud
    failure, because the user is told their calendar is clear."""
    script = [
        tool_call("c1", "delete_event", {"title": "team lunch", "date": "2026-08-20"}),
        tool_call("c2", "finish", {"summary": "Could not delete."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.delete_event = RecordingDeleter(
        [{"ok": False, "error": "'team lunch' is still on the calendar for 2026-08-20"}]
    )

    await loop.run("delete the team lunch event")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert "still on the calendar" in payload["error"]


@pytest.mark.asyncio
async def test_delete_needs_a_title_and_a_valid_date(authed_page):
    script = [
        tool_call("c1", "delete_event", {"title": "", "date": "2026-08-20"}),
        tool_call("c2", "delete_event", {"title": "team lunch", "date": "20 August"}),
        tool_call("c3", "finish", {"summary": "Could not delete."}),
    ]
    questions = []
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    deleter = RecordingDeleter([])
    loop.ncal.delete_event = deleter

    await loop.run("delete something")

    first, second = _tool_payloads(loop)[0], _tool_payloads(loop)[1]
    # The empty title is caught by schema validation before dispatch; the
    # gate's own completeness check is the second layer behind it, the same
    # belt-and-braces shape as the manager role check.
    assert first["ok"] is False and "title" in first["error"]
    assert second["ok"] is False and "YYYY-MM-DD" in second["error"]
    assert questions == [], "an unusable request must not reach a confirmation"
    assert deleter.calls == []


@pytest.mark.asyncio
async def test_deleting_clears_the_created_ledger_so_it_can_be_remade(authed_page):
    """Create, delete, create again - the second create must not be refused
    as a duplicate of the one that no longer exists."""
    questions = []
    script = [
        tool_call("c1", "create_event", EVENT_ARGS),
        tool_call("c2", "delete_event", {"title": EVENT_ARGS["title"], "date": EVENT_ARGS["date"]}),
        tool_call("c3", "create_event", EVENT_ARGS),
        tool_call("c4", "finish", {"summary": "Recreated."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    calendar = RecordingCalendar([{"ok": True, "message": "Created"}, {"ok": True, "message": "Created"}])
    loop.ncal.create_event = calendar
    loop.ncal.delete_event = RecordingDeleter([{"ok": True, "message": "Deleted"}])

    await loop.run(EVENT_TASK)

    assert len(calendar.calls) == 2, "the re-create must reach the browser, not be refused"
    assert _tool_payloads(loop)[2].get("ok") is True


# ---------------------------------------------------------------------------
# BUG-021 - the non-navigating auth probe
# BUG-022 - a field holding text meant for a different field
# ---------------------------------------------------------------------------


class _StubResponse:
    def __init__(self, status, url):
        self.status = status
        self.url = url
        self.ok = 200 <= status < 300


class _StubPage:
    """Just enough of a Page to answer `page.request.get(...)`."""

    def __init__(self, response):
        self._response = response
        self.requested = []
        self.goto_calls = []

    @property
    def request(self):
        return self

    async def get(self, url, **kwargs):
        self.requested.append((url, kwargs))
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def goto(self, *a, **kw):
        self.goto_calls.append(a)

    async def wait_for_timeout(self, ms):
        return None


class _StubField:
    """A form field that can be told to misbehave the way the Vue editor did:
    accept a fill and then hold something else entirely."""

    def __init__(self, value="", sticky=None):
        self.value = value
        self.sticky = sticky  # if set, every fill lands on this instead
        self.fills = []

    async def input_value(self):
        return self.value

    async def fill(self, text):
        self.fills.append(text)
        self.value = self.sticky if self.sticky is not None else text


@pytest.mark.asyncio
async def test_a_field_holding_the_wrong_text_is_corrected_before_save():
    """The observed corruption: the title field ended up holding
    "team lunchAug 20, 2026" - the datepicker's display string appended to
    the title the human confirmed - and was saved that way."""
    page = _StubPage(None)
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")
    field = _StubField(value="team lunchAug 20, 2026")

    await browser._verify_text_field(field, "team lunch", "title")

    assert field.value == "team lunch"
    assert field.fills == ["team lunch"], "it should correct the field, once"


@pytest.mark.asyncio
async def test_an_uncorrectable_field_fails_instead_of_saving():
    """If the field cannot be made to hold the confirmed value, nothing is
    saved - better a loud failure than an event whose title is not what the
    human approved."""
    page = _StubPage(None)
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")
    field = _StubField(value="junk", sticky="junk")

    with pytest.raises(NcalToolError) as exc:
        await browser._verify_text_field(field, "team lunch", "title")

    assert "Nothing has been saved" in str(exc.value)


@pytest.mark.asyncio
async def test_a_correct_field_is_left_alone():
    page = _StubPage(None)
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")
    field = _StubField(value="team lunch")

    await browser._verify_text_field(field, "team lunch", "title")

    assert field.fills == [], "a field that is already right must not be rewritten"


@pytest.mark.asyncio
async def test_auth_probe_reports_signed_out_on_401():
    """The regression that matters: Nextcloud answers an unauthenticated
    non-browser request with a bare 401 at the *requested* URL - it does not
    redirect, and APIResponse.url never shows a redirect target anyway. A
    probe that looked for "/login" in the URL therefore said "signed in"
    unconditionally, and every calendar tool ran against a login page with no
    prompt ever shown to the human."""
    page = _StubPage(_StubResponse(401, "http://localhost:8080/ocs/v2.php/cloud/user?format=json"))
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is False
    assert page.goto_calls == [], "the probe must never navigate the human's page"


@pytest.mark.asyncio
async def test_auth_probe_reports_signed_in_on_200():
    page = _StubPage(_StubResponse(200, "http://localhost:8080/ocs/v2.php/cloud/user?format=json"))
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is True
    assert page.goto_calls == []


@pytest.mark.asyncio
async def test_auth_probe_treats_a_transport_error_as_signed_out():
    """Erring toward False costs one sign-in prompt; erring toward True is a
    silent failure against a page the tools cannot operate."""
    page = _StubPage(RuntimeError("connection refused"))
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is False


# ---------------------------------------------------------------------------
# BUG-019 - block_calendar's leave precondition
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blocking_without_leave_refuses_and_never_applies(authed_page):
    """Trace 3289fce5169a: asked only to block the calendar, the model went
    off to assemble an apply_leave. The gate makes that structurally
    impossible - block_calendar cannot apply for leave at all."""
    questions = []
    start, end = await _free_window(authed_page, 5)
    script = [
        tool_call("c1", "block_calendar", {"start": start.isoformat(), "end": end.isoformat()}),
        tool_call("c2", "finish", {"summary": "Your leave is not applied yet."}),
    ]
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    calendar = RecordingCalendar([])
    loop.ncal.create_event = calendar

    await loop.run(f"block my calendar from {start} to {end}, I'll be on leave")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert payload["needs_leave"] is True
    assert payload["uncovered_dates"] == [
        (start + timedelta(days=i)).isoformat() for i in range(5)
    ]
    assert "Do NOT call apply_leave" in payload["message"]
    assert calendar.calls == [], "nothing may be created while leave is missing"
    assert questions == [], "the user must not be asked to confirm a block that cannot happen"


@pytest.mark.asyncio
async def test_blocking_with_leave_creates_one_multi_day_event(authed_page):
    """With leave actually on record, the block goes through as a single
    spanning event - not five, and not one per weekday."""
    questions = []
    start, end = await _free_window(authed_page, 5)
    created = await browser_tools.apply_leave(
        authed_page, "UNPAID", start.isoformat(), end.isoformat(), reason="away"
    )
    request_id = created.get("request_id")
    assert request_id, f"fixture could not book the covering leave: {created}"

    try:
        script = [
            tool_call("c1", "block_calendar", {"start": start.isoformat(), "end": end.isoformat()}),
            tool_call("c2", "finish", {"summary": "Calendar blocked."}),
        ]
        loop = make_loop(authed_page, script, _yes_recorder(questions))
        calendar = RecordingCalendar([{"ok": True, "message": "Created"}])
        loop.ncal.create_event = calendar

        await loop.run(f"block my calendar from {start} to {end}")

        assert len(calendar.calls) == 1, "a range must be one event, not one per day"
        call = calendar.calls[0]
        assert call["date"] == start.isoformat()
        assert call["end_date"] == end.isoformat()
        assert call["title"] == BLOCK_EVENT_TITLE
        assert (call["start_time"], call["end_time"]) == (BLOCK_START_TIME, BLOCK_END_TIME)
        assert len(questions) == 1 and "Confirm?" in questions[0]
    finally:
        await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_pending_leave_is_enough_to_unblock_the_gate(authed_page):
    """A submitted request counts: the user has done their part, and waiting
    on a manager to block your own calendar would be absurd."""
    start, end = await _free_window(authed_page, 3)
    created = await browser_tools.apply_leave(
        authed_page, "UNPAID", start.isoformat(), end.isoformat(), reason="away"
    )
    request_id = created.get("request_id")
    assert request_id, f"fixture could not book the covering leave: {created}"

    try:
        rows = await browser_tools.read_leave_requests(authed_page, None)
        status = next(r["status"] for r in rows if r["id"] == request_id)
        assert status == "pending", f"fixture expected a pending request, got {status!r}"

        script = [
            tool_call("c1", "block_calendar", {"start": start.isoformat(), "end": end.isoformat()}),
            tool_call("c2", "finish", {"summary": "Calendar blocked."}),
        ]
        loop = make_loop(authed_page, script, _yes_recorder([]))
        calendar = RecordingCalendar([{"ok": True, "message": "Created"}])
        loop.ncal.create_event = calendar

        await loop.run(f"block my calendar from {start} to {end}")

        assert _tool_payloads(loop)[0].get("ok") is True
        assert len(calendar.calls) == 1
    finally:
        await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_declining_the_block_creates_nothing(authed_page):
    """The confirmation is a real gate, not a notification."""
    start, end = await _free_window(authed_page, 5)
    created = await browser_tools.apply_leave(
        authed_page, "UNPAID", start.isoformat(), end.isoformat(), reason="away"
    )
    request_id = created.get("request_id")
    assert request_id, f"fixture could not book the covering leave: {created}"

    try:
        async def deny(question: str) -> str:
            return "no"

        script = [
            tool_call("c1", "block_calendar", {"start": start.isoformat(), "end": end.isoformat()}),
            tool_call("c2", "finish", {"summary": "Left the calendar alone."}),
        ]
        loop = make_loop(authed_page, script, deny)
        calendar = RecordingCalendar([])
        loop.ncal.create_event = calendar

        await loop.run(f"block my calendar from {start} to {end}")

        assert calendar.calls == []
        assert _tool_payloads(loop)[0]["ok"] is False
    finally:
        await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_a_backwards_range_is_rejected_before_anything_is_asked(authed_page):
    start, end = await _free_window(authed_page, 5)
    script = [
        tool_call(
            "c1",
            "block_calendar",
            {"start": end.isoformat(), "end": start.isoformat()},
        ),
        tool_call("c2", "finish", {"summary": "Those dates are backwards."}),
    ]
    questions = []
    loop = make_loop(authed_page, script, _yes_recorder(questions))
    calendar = RecordingCalendar([])
    loop.ncal.create_event = calendar

    await loop.run("block my calendar")

    payload = _tool_payloads(loop)[0]
    assert payload["ok"] is False
    assert "before the start date" in payload["error"]
    assert questions == [] and calendar.calls == []
