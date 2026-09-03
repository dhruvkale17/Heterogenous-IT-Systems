"""Calendar gates: the confirmation ledger (BUG-018), the auth probe
(BUG-021), pre-save field verification (BUG-022) and delete_event (BUG-023).

Two levels, same split as `test_approvals.py`. The ledger tests replace
`loop.ncal.create_event` with a recorder so each failure mode - failed before
the write, failed after the write, succeeded - can be produced on demand;
they are about what the *loop* does with each outcome, and driving a real
Nextcloud could not produce a post-Save failure reliably anyway.
"""

import asyncio
import time
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent.browser import AgentBrowser
from agent.events import EventEmitter
from agent.loop import AgentLoop
from ncal.browser import EventMayExistError, NextcloudBrowser, ToolError as NcalToolError

from tests.test_agent_loop import FakeLLM, connect_mcp, tool_call

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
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
    await browser.ensure_authenticated(emitter, force=True, timeout_seconds=20)
    await login_task

    yield browser.page
    await browser.stop()


async def make_loop(page, script, ask_user_fn):
    emitter = EventEmitter("calendar-gates-test", SCRATCH / "traces")
    ncal = NextcloudBrowser.from_existing_page(page, os.getenv("NEXTCLOUD_URL", "http://localhost:8080"))
    client = await connect_mcp(page, ncal)
    loop = AgentLoop(
        page=page,
        emitter=emitter,
        ask_user=ask_user_fn,
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url=os.getenv("NEXTCLOUD_URL", "http://localhost:8080"),
        llm=FakeLLM(script),
        mcp_client=client,
    )

    # The Nextcloud auth handshake is not what these tests are about, and it
    # would otherwise navigate to a real Nextcloud and block for a human.
    # Stubbed as a method rather than by presetting _ncal_authed, because
    # run() deliberately clears that flag at the start of every run.
    async def _already_authenticated() -> None:
        return None

    loop._ensure_ncal_authenticated = _already_authenticated
    loop.ncal = ncal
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder([]))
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
    loop = await make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.list_events = lister

    await loop.run("show my calendar")

    assert lister.calls[0]["range"] is None, "the string 'None' must not reach the browser layer"
    assert _tool_payloads(loop)[0]["events"]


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
    loop = await make_loop(authed_page, script, human)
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
    loop = await make_loop(authed_page, script, human)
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder([]))
    loop.ncal.delete_event = RecordingDeleter(
        [{"ok": True, "message": "Deleted 'team meeting' from 2026-08-17"}]
    )

    result = await loop.run("delete team meeting")

    assert result == "Deleted 'team meeting' from 2026-08-17"
    assert "confirmed with yes" not in result
    assert "clarification step" not in result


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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    # artifact_dir is no longer passed per call: it is bound when the MCP
    # server is built, so a filesystem path never appears in the tool contract.
    # The key assertion is that the request reached the adapter with exactly
    # the fields the protocol carries.
    assert set(call) <= {"title", "date", "artifact_dir"}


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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, deny)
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
    loop = await make_loop(authed_page, script, _yes_recorder([]))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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
    loop = await make_loop(authed_page, script, _yes_recorder(questions))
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


class _StubLocator:
    def __init__(self, visible):
        self.visible = visible

    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs):
        if not self.visible:
            raise TimeoutError("not visible")


class _StubPage:
    """Just enough of a Page for UI-only auth and field-verification tests."""

    def __init__(self, url="http://localhost:8080/login", grid_visible=False):
        self.url = url
        self.grid_visible = grid_visible
        self.goto_calls = []

    def locator(self, selector):
        return _StubLocator(self.grid_visible)

    async def goto(self, *a, **kw):
        self.goto_calls.append(a)
        self.url = a[0]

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
    page = _StubPage()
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
    page = _StubPage()
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")
    field = _StubField(value="junk", sticky="junk")

    with pytest.raises(NcalToolError) as exc:
        await browser._verify_text_field(field, "team lunch", "title")

    assert "Nothing has been saved" in str(exc.value)


@pytest.mark.asyncio
async def test_a_correct_field_is_left_alone():
    page = _StubPage()
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")
    field = _StubField(value="team lunch")

    await browser._verify_text_field(field, "team lunch", "title")

    assert field.fills == [], "a field that is already right must not be rewritten"


@pytest.mark.asyncio
async def test_auth_probe_reports_signed_out_on_the_visible_login_page():
    page = _StubPage("http://localhost:8080/login")
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is False
    assert page.goto_calls == [], "the probe must never navigate the human's page"
    assert not hasattr(page, "request"), "the auth probe must not need an HTTP client"


@pytest.mark.asyncio
async def test_auth_probe_reports_signed_in_when_the_calendar_grid_is_visible():
    page = _StubPage(
        "http://localhost:8080/apps/calendar/timeGridWeek/now", grid_visible=True
    )
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is True
    assert page.goto_calls == []


@pytest.mark.asyncio
async def test_auth_probe_treats_a_non_calendar_page_as_signed_out():
    """A URL alone is insufficient; the visible Calendar grid is required."""
    page = _StubPage("http://localhost:8080/apps/files", grid_visible=True)
    browser = NextcloudBrowser.from_existing_page(page, "http://localhost:8080")

    assert await browser.is_signed_in_probe() is False


class _RoutingCalendar:
    """Calendar readiness fake with the same visible-page semantics as the
    browser adapter.  ``session_valid`` controls whether opening Calendar
    renders its grid or presents the login UI."""

    base_url = "http://localhost:8080"

    def __init__(self, page, session_valid=True):
        self.page = page
        self.session_valid = session_valid
        self.open_calls = 0

    async def is_signed_in_probe(self):
        return "/apps/calendar" in self.page.url and self.page.grid_visible

    async def is_signed_in(self):
        self.open_calls += 1
        if self.session_valid:
            await self.page.goto(f"{self.base_url}/apps/calendar")
            self.page.grid_visible = True
            return True
        self.page.url = (
            f"{self.base_url}/login?redirect_url=%2Fapps%2Fcalendar"
        )
        self.page.grid_visible = False
        return False

    # The sign-in handshake moved onto NextcloudBrowser so the loop and the
    # server could share one copy; this stand-in has to keep up with it or it
    # stops standing in for anything.
    async def open_login(self):
        if "/login" not in self.page.url:
            self.page.url = f"{self.base_url}/login?redirect_url=%2Fapps%2Fcalendar"
            self.page.grid_visible = False

    async def wait_until_signed_in(self, timeout_seconds):
        """Poll exactly as the real one does: probe, then notice a completed
        transition away from the login page and verify Calendar once."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if await self.is_signed_in_probe():
                return True
            url = self.page.url
            if "/login" not in url and "/apps/calendar" not in url:
                if await self.is_signed_in():
                    return True
            await asyncio.sleep(0.01)
        return False


class _AuthEmitter:
    def __init__(self, on_awaiting_auth=None):
        self.events = []
        self.on_awaiting_auth = on_awaiting_auth

    async def emit(self, kind, payload):
        self.events.append((kind, payload))
        if kind == "awaiting_auth" and self.on_awaiting_auth:
            self.on_awaiting_auth()


def _calendar_auth_loop(page, calendar, emitter):
    """Construct only the state used by _ensure_ncal_authenticated()."""
    loop = object.__new__(AgentLoop)
    loop.page = page
    loop.ncal = calendar
    loop.emitter = emitter
    loop._ncal_authed = False
    return loop


@pytest.mark.asyncio
async def test_every_calendar_action_opens_calendar_only_when_needed():
    """Dashboard -> Calendar, while Calendar -> no redundant navigation.

    Repeating the dashboard case proves an earlier successful auth check is
    not cached in a way that strands a later tool on the wrong application.
    """
    page = _StubPage("http://localhost:5173/dashboard")
    calendar = _RoutingCalendar(page, session_valid=True)
    emitter = _AuthEmitter()
    loop = _calendar_auth_loop(page, calendar, emitter)

    await loop._ensure_ncal_authenticated()
    assert page.url == "http://localhost:8080/apps/calendar"
    assert calendar.open_calls == 1

    # Already on the visible Calendar: execute directly.
    await loop._ensure_ncal_authenticated()
    assert calendar.open_calls == 1

    # A later tool may follow an LMS tool which returned to its dashboard.
    page.url = "http://localhost:5173/dashboard"
    page.grid_visible = False
    await loop._ensure_ncal_authenticated()
    assert page.url == "http://localhost:8080/apps/calendar"
    assert calendar.open_calls == 2
    assert emitter.events == []


@pytest.mark.asyncio
async def test_post_login_dashboard_is_routed_back_to_calendar():
    """A real sign-in may ignore its return URL and land on Dashboard."""
    page = _StubPage("http://localhost:5173/dashboard")
    calendar = _RoutingCalendar(page, session_valid=False)

    def finish_login_on_dashboard():
        calendar.session_valid = True
        page.url = "http://localhost:8080/apps/dashboard"

    emitter = _AuthEmitter(on_awaiting_auth=finish_login_on_dashboard)
    loop = _calendar_auth_loop(page, calendar, emitter)

    await loop._ensure_ncal_authenticated()

    assert page.url == "http://localhost:8080/apps/calendar"
    assert calendar.open_calls == 2
    assert [kind for kind, _ in emitter.events] == ["awaiting_auth", "auth_ok"]
