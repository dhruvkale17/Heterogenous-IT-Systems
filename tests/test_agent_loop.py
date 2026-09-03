"""Control-flow tests for AgentLoop, using a scripted fake LLM instead of a
real model. This proves the guardrails (one tool call per turn, retry and
step budgets, the hard confirmation gate on cancel_leave) work regardless of
whether LM Studio is running - the loop's correctness shouldn't depend on
model availability. Real browser tools still execute against the live LMS,
so this also re-validates the tool wiring end to end.
"""

import asyncio
import json
import os
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent.browser import AgentBrowser
from agent.events import FINAL, EventEmitter
from agent.loop import AgentLoop

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"


def tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


class FakeLLM:
    """Returns pre-scripted assistant messages in order, ignoring the actual
    conversation content - just enough to drive AgentLoop deterministically.
    """

    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0

    async def chat(self, messages, tools=None):
        self.calls += 1
        if not self.script:
            # Fall back to finishing so a bug can't spin the loop forever.
            return {"role": "assistant", "content": "done", "tool_calls": []}
        return self.script.pop(0)

    async def aclose(self):
        pass


@pytest.fixture
async def authed_page():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "loop_storage_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    emitter = EventEmitter("loop-test", SCRATCH / "traces")

    async def simulate_human_login():
        await asyncio.sleep(1.0)
        page = browser.page
        await page.get_by_test_id("login-email").fill("alice@corp.com")
        await page.get_by_test_id("login-password").fill("demo1234")
        await page.get_by_test_id("login-submit").click()

    login_task = asyncio.create_task(simulate_human_login())
    me = await browser.ensure_authenticated(emitter, force=True, timeout_seconds=20)
    await login_task

    yield browser.page
    await browser.stop()


def _live_request_ids() -> set:
    """Ids of every request that could still collide with a future booking."""
    from sqlmodel import Session, select

    from lms.app.models import LeaveRequest, LeaveStatus, engine

    with Session(engine) as session:
        return {
            row.id
            for row in session.exec(
                select(LeaveRequest).where(
                    LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved])
                )
            ).all()
        }


@pytest.fixture(autouse=True)
def _release_whatever_the_test_files():
    """Cancel what a test files, whether or not it reaches its own cleanup.

    Most tests already cancel what they create in a `finally`. That is not
    enough, because several assert on the conversation *before* that block:
    an assertion that fails - because behaviour changed, say - skips the
    cleanup entirely and leaves a live request behind. The next run picks the
    same fixture date, the server correctly refuses it as an overlap, and one
    stale expectation resurfaces as a date collision in a different test,
    where it reads as a product bug. That is how this database reached 137
    requests, six of them approved and sitting squarely on fixture dates.

    A test's own `finally` is still the right place to clean up: it runs at
    once and keeps the test readable. This is the backstop for the case that
    block cannot cover - its own test failing before it.

    Cancelling through `leave_service` rather than the page keeps the balances
    honest and works after the browser is closed.
    """
    before = _live_request_ids()
    yield

    leaked = _live_request_ids() - before
    if not leaked:
        return

    from sqlmodel import Session

    from lms.app import leave_service
    from lms.app.models import LeaveRequest, engine

    with Session(engine) as session:
        for request_id in sorted(leaked):
            row = session.get(LeaveRequest, request_id)
            if row is None:
                continue
            try:
                leave_service.cancel_leave(session, row.user_id, request_id)
            except leave_service.LeaveValidationError:
                # Already resolved, or started - either way it is inert now.
                pass


async def make_loop(page, script, ask_user_fn=None, **kw):
    llm = FakeLLM(script)
    emitter = EventEmitter("loop-test", SCRATCH / "traces")
    ask_user_fn = ask_user_fn or (lambda q: _const("yes"))
    from ncal.browser import NextcloudBrowser
    ncal = NextcloudBrowser.from_existing_page(page, os.getenv("NEXTCLOUD_URL", "http://localhost:8080"))
    client = await connect_mcp(page, ncal)
    return AgentLoop(
        page=page,
        emitter=emitter,
        ask_user=ask_user_fn,
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url=os.getenv("NEXTCLOUD_URL", "http://localhost:8080"),
        llm=llm,
        mcp_client=client,
        **kw,
    ), llm


async def _const(value):
    return value


@pytest.mark.asyncio
async def test_apply_leave_end_to_end(authed_page):
    from agent import browser as browser_tools

    start = _distinct_weekday(7)
    script = [
        tool_call("c1", "apply_leave", {
            "leave_type": "WFH", "start": start, "end": start, "reason": "remote day",
        }),
        tool_call("c2", "finish", {"summary": f"Applied for WFH on {start}."}),
    ]
    loop, llm = await make_loop(authed_page, script)
    result = await loop.run("Apply for WFH, remote day")
    assert "WFH" in result
    assert llm.calls == 2

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    try:
        assert payload["ok"] is True
        assert payload["request_id"] is not None
    finally:
        if payload.get("request_id"):
            await browser_tools.cancel_leave(authed_page, payload["request_id"])


@pytest.mark.asyncio
async def test_cancel_requires_confirmation_and_honours_no(authed_page):
    """Creates its own cancellable request rather than relying on seeded
    request #2 - test_cancel_confirmed_actually_cancels legitimately cancels
    that one for real, so any assertion that #2 is still 'approved' breaks
    on a rerun against the same database."""
    from agent import browser as browser_tools

    start = _distinct_weekday(8)
    created = await browser_tools.apply_leave(authed_page, "WFH", start, start)
    request_id = created["request_id"]

    try:
        script = [
            tool_call("c1", "cancel_leave", {"request_id": request_id}),
            tool_call("c2", "finish", {"summary": "Stopped."}),
        ]

        async def deny(question: str) -> str:
            assert "cancel" in question.lower()
            return "no"

        loop, _ = await make_loop(authed_page, script, ask_user_fn=deny)
        await loop.run(f"Cancel request {request_id}")

        tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
        payload = json.loads(tool_msgs[0]["content"])
        assert payload["ok"] is False
        assert "not confirm" in payload["message"].lower()

        # And the request must genuinely still be live, not cancelled.
        rows = await browser_tools.read_leave_requests(authed_page)
        row = next(r for r in rows if r["id"] == request_id)
        assert row["status"] == "pending"
    finally:
        await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_cancel_confirmed_actually_cancels(authed_page):
    script = [
        tool_call("c1", "cancel_leave", {"request_id": 2}),
        tool_call("c2", "finish", {"summary": "Cancelled."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const("yes"))
    await loop.run("Cancel request 2")

    from agent import browser as browser_tools

    rows = await browser_tools.read_leave_requests(authed_page)
    row = next(r for r in rows if r["id"] == 2)
    assert row["status"] == "cancelled"


@pytest.mark.asyncio
async def test_only_one_tool_call_executed_per_turn(authed_page):
    multi_call_msg = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "read_balances", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "read_holidays", "arguments": "{}"}},
        ],
    }
    script = [multi_call_msg, tool_call("c2", "finish", {"summary": "done"})]
    loop, _ = await make_loop(authed_page, script)
    await loop.run("do two things at once")

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 2  # one real result, one "skipped" result
    ids = {m["tool_call_id"] for m in tool_msgs}
    assert ids == {"a", "b"}
    skipped = json.loads(next(m["content"] for m in tool_msgs if m["tool_call_id"] == "b"))
    assert skipped["ok"] is False
    assert "one tool call is processed per turn" in skipped["error"].lower()


@pytest.mark.asyncio
async def test_invalid_args_trigger_retry_then_give_up(authed_page):
    # apply_leave without required fields, repeated forever - loop must give up.
    bad_call = tool_call("x", "apply_leave", {"leave_type": "ANNUAL"})  # missing start/end
    script = [bad_call] * 10
    loop, _ = await make_loop(authed_page, script, max_retries=2, max_steps=20)
    result = await loop.run("apply for annual leave")
    assert "gave up" in result.lower()


@pytest.mark.asyncio
async def test_step_budget_is_enforced(authed_page):
    script = [tool_call(f"c{i}", "read_balances", {}) for i in range(50)]
    loop, _ = await make_loop(authed_page, script, max_steps=3)
    result = await loop.run("just keep reading balances")
    assert "step budget" in result.lower()


@pytest.mark.asyncio
async def test_ledger_corrects_a_false_finish_summary(authed_page):
    """Reproduces a real failure observed in manual testing: the model
    cancelled one request, had a second cancellation denied by the human,
    asked its own follow-up confirmation question, got "yes" - but never
    actually retried the cancel_leave call, then finished claiming success
    anyway. The deterministic ledger must correct this in the final text,
    and the real leave request must be left untouched in the database.
    """
    page = authed_page
    from agent import browser as browser_tools

    # Slot-allocated, not offset-from-today. A local "+15 / +16 days, then skip
    # the weekend" helper silently collapsed both dates onto the same Monday
    # whenever today was a Friday (+15 -> Saturday, +16 -> Sunday, both
    # advancing to the same Monday). The second apply_leave then hit the
    # server's genuine OVERLAP rule, returned no request_id, and the test died
    # on a KeyError - so the suite passed or failed depending on which weekday
    # it was run. That is exactly the fixture-vs-product confusion
    # `_distinct_weekday` exists to prevent (BUG-009); use it.
    start1 = _distinct_weekday(18)
    start2 = _distinct_weekday(19)

    r1 = await browser_tools.apply_leave(page, "WFH", start1, start1)
    r2 = await browser_tools.apply_leave(page, "WFH", start2, start2)
    id1, id2 = r1["request_id"], r2["request_id"]

    try:
        # Order of ask_user calls the loop will actually make: hard gate for
        # id1 (yes); the calendar-release offer that now follows any
        # successful cancellation (no - this test is about the ledger, not the
        # calendar, and declining leaves the cancellation itself untouched);
        # hard gate for id2 (no - denied); then the model's own follow-up
        # question about id2 (yes) - which the buggy script below never acts
        # on. Miscounting here is not a harmless off-by-one: every answer
        # shifts onto the wrong question, and the "no" meant for id2's gate
        # lands on the calendar offer instead, so id2 really does get
        # cancelled and the test contradicts the bug it reproduces.
        responses = iter(["yes", "no", "no", "yes"])

        async def scripted_ask(question: str) -> str:
            return next(responses)

        false_summary = f"Leave Request #{id2} has been cancelled after confirmation."
        script = [
            tool_call("c1", "cancel_leave", {"request_id": id1}),
            tool_call("c2", "cancel_leave", {"request_id": id2}),
            tool_call("c3", "ask_user", {"question": f"Do you confirm cancelling Leave Request #{id2}?"}),
            tool_call("c4", "finish", {"summary": false_summary}),  # bug: never retried id2
        ]
        loop, _ = await make_loop(page, script, ask_user_fn=scripted_ask)
        result = await loop.run(f"cancel {id1} and {id2}")

        # The model's own (wrong) claim is still shown...
        assert false_summary in result
        # ...but the ledger, built only from real tool results, corrects it.
        assert "Verified outcome" in result
        assert f"Cancelled request #{id1} - succeeded." in result
        assert f"Cancel request #{id2} did NOT complete" in result

        rows = await browser_tools.read_leave_requests(page)
        row1 = next(r for r in rows if r["id"] == id1)
        row2 = next(r for r in rows if r["id"] == id2)
        assert row1["status"] == "cancelled"
        assert row2["status"] == "pending"  # ground truth: never actually cancelled
    finally:
        # This test deliberately leaves id2 uncancelled (that's the bug being
        # reproduced) - clean it up so a rerun against the same dev database
        # never collides with a request this test itself left behind.
        await browser_tools.cancel_leave(page, id2)


@pytest.mark.asyncio
async def test_finish_rejected_as_first_action_with_no_prior_tool_call(authed_page):
    """BUG-002: a model could previously call finish as its very first move,
    with nothing checked and nothing done, and claim any success it liked -
    the ledger only corrects a claim against a result that was actually
    attempted, so a claim with zero attempts behind it had nothing to
    contradict it. finish must now be rejected until at least one other
    tool has run, and the rejection must not itself end the task.
    """
    fabricated = "Your leave request has been cancelled successfully."
    script = [
        tool_call("c1", "finish", {"summary": fabricated}),  # rejected: nothing checked yet
        tool_call("c2", "read_balances", {}),  # a real tool call satisfies the guard
        tool_call("c3", "finish", {"summary": "Here are your balances."}),
    ]
    loop, llm = await make_loop(authed_page, script)
    result = await loop.run("cancel my leave")

    # The fabricated first attempt must never become the run's actual output.
    assert fabricated not in result
    assert result == "Here are your balances."
    # All three scripted turns had to run - the first finish was rejected,
    # not silently allowed or silently skipped.
    assert llm.calls == 3


@pytest.mark.asyncio
async def test_repeated_first_move_finish_gives_up_cleanly(authed_page):
    """If a model keeps trying to finish first no matter how many times it's
    told to check real state first, the run must still terminate cleanly via
    the existing retry budget rather than loop forever."""
    script = [tool_call(f"c{i}", "finish", {"summary": "Done."}) for i in range(10)]
    loop, _ = await make_loop(authed_page, script, max_retries=2, max_steps=20)
    result = await loop.run("cancel my leave")
    assert "gave up" in result.lower()


@pytest.mark.asyncio
async def test_bare_text_reply_is_nudged_before_ending_the_run(authed_page):
    """BUG-003: a model answering in plain text with no tool call (often a
    clarifying question it forgot to route through ask_user) used to end the
    run immediately - the human's reply would then start a brand-new run
    with no memory of the question. One nudge must be given a chance to
    redirect the model to an explicit tool call before that happens.
    """
    question = "Do you want to cancel the approved Annual Leave request from June 18 to June 22?"
    script = [
        {"role": "assistant", "content": question, "tool_calls": []},  # bare text - must be nudged, not final
        tool_call("c2", "ask_user", {"question": question}),
        tool_call("c3", "finish", {"summary": "Understood, leaving it as is."}),
    ]
    loop, llm = await make_loop(authed_page, script, ask_user_fn=lambda q: _const("no, leave it"))
    result = await loop.run("cancel my June leave")

    # The bare question must not have become the final answer by itself.
    assert result == "Understood, leaving it as is."
    assert llm.calls == 3
    # The nudge must actually appear in the transcript sent back to the model.
    nudge_texts = [m["content"] for m in loop.last_messages if m.get("role") == "user"]
    assert any("must respond with a tool call" in t for t in nudge_texts)


@pytest.mark.asyncio
async def test_bare_text_ends_the_run_once_the_nudge_budget_is_spent(authed_page):
    """Nudging is budgeted, not unlimited (BUG-012 widened it from a single
    one-shot). Once the budget is spent, a model still replying in prose must
    end the run rather than looping forever."""
    script = [
        {"role": "assistant", "content": "First question?", "tool_calls": []},
        {"role": "assistant", "content": "Still no tool call.", "tool_calls": []},
    ]
    loop, llm = await make_loop(authed_page, script, max_retries=1)
    result = await loop.run("cancel my leave")
    assert result == "Still no tool call."
    assert llm.calls == 2


def _next_christmas_range() -> tuple[str, str]:
    """A range ending on Dec 24 (a seeded holiday) and starting on the
    nearest prior weekday (guaranteed to be a real working day - no other
    December holiday falls before the 24th). This proves the working-day
    preview is genuinely computed - it must show fewer days than the raw
    calendar span - while still leaving at least one real working day so
    the request can actually be submitted.

    Only the working-day-preview test needs a holiday in range; every other
    test uses `_distinct_weekday` so they cannot collide with each other.
    """
    year = date.today().year
    end = date(year, 12, 24)
    start = end - timedelta(days=1)
    while start.weekday() >= 5:
        start -= timedelta(days=1)
    return start.isoformat(), end.isoformat()


def _next_weekday_on_or_after(start: date, weekday: int) -> date:
    """The first date on or after `start` falling on `weekday` (Mon=0).

    Used to build dates that deliberately do or do not match a weekday the
    test's user text names, without hardcoding a calendar.
    """
    day = start
    while day.weekday() != weekday:
        day += timedelta(days=1)
    return day


def _days_already_taken() -> set:
    """Every day a live request already covers, read from the database.

    The overlap rule counts pending and approved alike, so a request left
    behind by an earlier run makes its dates unbookable for the next one -
    and the resulting OVERLAP failure looks exactly like a product bug. The
    `reserved` window in `_bookable_days` covers the *seeded* demo history,
    which is known in advance; this covers whatever has accumulated since,
    which is not. `_cleanup` in test_approvals.py guards the same hazard from
    the other side (BUG-009), but only for requests that test created: a run
    that dies before its teardown still leaves rows behind, and only reading
    the database can see those.
    """
    from sqlmodel import Session, select

    from lms.app.models import LeaveRequest, LeaveStatus, engine

    taken = set()
    with Session(engine) as session:
        live = session.exec(
            select(LeaveRequest).where(
                LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved])
            )
        ).all()
        for request in live:
            day = request.start_date
            while day <= request.end_date:
                taken.add(day)
                day += timedelta(days=1)
    return taken


_BOOKABLE_DAYS: list = []


def _bookable_days() -> list:
    """Every day this year that a leave request could actually be booked on.

    Balances are only seeded for the current year, so a slot that drifts into
    January fails with "No allocation exists for <next year>" - a fixture
    problem that looks exactly like a product bug. Building the list once,
    bounded by 31 December, makes that impossible regardless of how far into
    the year "today" has moved. Seeded demo requests are skipped too, as are
    days already taken by requests an earlier run left behind.

    The list is computed once per session and cached. Tests book days as they
    run, so recomputing would shrink the list mid-run and slide every slot's
    date sideways - two tests that asked for different slots could then land
    on the same day, which is the precise collision the slots exist to
    prevent.
    """
    global _BOOKABLE_DAYS
    if _BOOKABLE_DAYS:
        return _BOOKABLE_DAYS

    from lms.app.seed import _holidays_for

    today = date.today()
    holidays = {d for d, _ in _holidays_for(today.year)}
    # The seeded history: an approved trip at +40..+46 and a pending day at
    # +14. Leave a wide berth so no test collides with demo data.
    reserved = {today + timedelta(days=n) for n in range(10, 50)}
    taken = _days_already_taken()

    days = []
    day = today + timedelta(days=55)
    end_of_year = date(today.year, 12, 31)
    while day <= end_of_year:
        if (
            day.weekday() < 5
            and day not in holidays
            and day not in reserved
            and day not in taken
        ):
            days.append(day)
        day += timedelta(days=1)
    _BOOKABLE_DAYS = days
    return days


def _distinct_weekday(slot: int) -> str:
    """A future working day unique to each caller.

    Several tests deliberately leave a request behind (or assert nothing was
    created), so they must not share dates: overlapping dates trip the
    server's genuine OVERLAP rule and the failure looks like a product bug
    rather than a test-fixture clash.
    """
    days = _bookable_days()
    if not days:
        pytest.skip("no bookable days left in the current year for test fixtures")
    # Space slots out so adjacent ones can never be adjacent calendar days,
    # and wrap rather than run off the end of the year.
    day = days[(slot * 3) % len(days)]
    return day.isoformat()


@pytest.mark.asyncio
async def test_apply_leave_confirmation_shows_accurate_working_day_preview(authed_page):
    """BUG-005: apply_leave used to submit straight through with no
    confirmation at all. The gate must fire unconditionally, and the day
    count in the confirmation must be the real working-day count (holidays
    excluded) computed the same way the server computes it - not just the
    raw calendar span the model happened to pick.
    """
    from agent import browser as browser_tools
    from lms.app.leave_service import calculate_working_days

    start_str, end_str = _next_christmas_range()
    holidays_raw = await browser_tools.read_holidays(authed_page)
    holidays = {date.fromisoformat(h["day"]) for h in holidays_raw}
    expected_days = calculate_working_days(
        date.fromisoformat(start_str), date.fromisoformat(end_str), False, holidays
    )
    # Sanity check the fixture is actually exercising a holiday, not a fluke,
    # and still leaves a submittable request (at least one real working day).
    full_span = (date.fromisoformat(end_str) - date.fromisoformat(start_str)).days + 1
    assert 0 < expected_days < full_span

    captured_questions = []

    async def capturing_ask_user(question: str) -> str:
        captured_questions.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "WFH", "start": start_str, "end": end_str, "reason": "covering year-end"},
        ),
        tool_call("c2", "finish", {"summary": "Applied."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=capturing_ask_user)
    result = await loop.run("apply for WFH over the holidays, covering year-end")

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    apply_result = json.loads(tool_msgs[0]["content"])

    try:
        # Two questions, not one. The leave's confirmation and the calendar
        # offer were once a single combined yes; that tied two writes to two
        # different systems to one answer, and let the question promise a
        # calendar entry that could still fail (BUG-037).
        assert len(captured_questions) == 2
        q = captured_questions[0]
        assert f"{expected_days:g} working day" in q
        assert "WFH" in q
        # Dates are shown human-readably with weekday names, not as raw ISO -
        # "Wednesday, 23 December 2026" makes a wrong date obvious in a way
        # "2026-12-23" does not (BUG-010).
        from agent.dates import format_range

        assert format_range(start_str, end_str) in q
        assert start_str not in q  # no raw ISO leaking into user-facing text
        assert "covering year-end" in q
        assert "Confirm? (yes/no)" in q
        # The event is named in its own question, asked only once the leave
        # is really filed - so nothing is promised before it can be delivered.
        assert 'Leave: covering year-end' in captured_questions[1]

        # The submission really happened...
        assert apply_result["ok"] is True
        assert apply_result["request_id"]
        # ...and a single clean success needs no "Verified outcome" footer -
        # the model's own summary already says it (BUG-008). "Clean" now
        # spans both halves: when the calendar half fails the footer MUST
        # appear, because a filed leave whose day is missing from the
        # calendar is exactly the discrepancy the footer exists to surface.
        # Which branch runs depends on whether this machine has a live
        # Nextcloud session, so the test asserts the rule, not the weather.
        if apply_result["calendar"]["ok"]:
            assert result == "Applied."
        else:
            assert "Verified outcome" in result
            assert "NOT created" in result
    finally:
        # This test deliberately submits a real request - clean it up so a
        # rerun on the same fixed holiday dates doesn't collide with itself.
        if apply_result.get("request_id"):
            await browser_tools.cancel_leave(authed_page, apply_result["request_id"])
        # And the calendar event it now brings with it, for the same reason.
        if apply_result.get("calendar", {}).get("ok"):
            try:
                await loop.ncal.delete_event(
                    title=apply_result["calendar"]["title"], date=start_str
                )
            except Exception:
                pass


@pytest.mark.asyncio
async def test_apply_leave_denied_confirmation_blocks_submission(authed_page):
    """A 'no' at the confirmation gate must leave the database untouched and
    be reported accurately in the ledger - not as 'unknown error'."""
    from agent import browser as browser_tools

    start_str = _distinct_weekday(1)
    end_str = start_str
    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "WFH", "start": start_str, "end": end_str, "reason": "remote day"},
        ),
        tool_call("c2", "finish", {"summary": "Done."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const("no"))
    result = await loop.run("apply for WFH, remote day")

    assert "did NOT succeed: Application aborted: user did not confirm." in result
    assert "unknown error" not in result.lower()

    rows = await browser_tools.read_leave_requests(authed_page)
    # Filter to *pending* matches specifically - a cancelled leftover with
    # the same dates from another test run is an expected, harmless artifact.
    pending_matching = [
        r
        for r in rows
        if r["type"] == "Work From Home" and r["start_date"] == start_str and r["status"] == "pending"
    ]
    assert pending_matching == []  # nothing was actually submitted


@pytest.mark.asyncio
async def test_apply_leave_unclear_reply_surfaces_verbatim_text_not_a_false_no(authed_page):
    """BUG-006: a confirmation reply that isn't a plain yes/no (e.g. the user
    supplying a reason instead of answering yes/no) used to be silently
    collapsed into "no" and the actual words thrown away, never even
    reaching the model. It must now be surfaced verbatim so the model can
    act on it, and must not be misreported as a plain decline.
    """
    from agent import browser as browser_tools

    start_str = _distinct_weekday(2)
    end_str = start_str
    user_reply = "it's a doctor appointment"
    script = [
        tool_call("c1", "apply_leave", {"leave_type": "CASUAL", "start": start_str, "end": end_str, "reason": "family matter"}),
        tool_call("c2", "finish", {"summary": "Could not confirm."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const(user_reply))
    result = await loop.run("apply for casual leave, family matter")

    # The essential BUG-006 guarantee: the user's literal words reach the
    # *model*, via the tool result, so it can act on them next turn.
    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    apply_result = json.loads(tool_msgs[0]["content"])
    assert apply_result["ok"] is False
    assert apply_result["confirmed"] is False
    assert user_reply in apply_result["message"]

    # But it must NOT be reported to the user as a failed attempt (BUG-008):
    # an unclear confirmation reply is a handshake step, not an attempt
    # against the system, and the user already saw it happen in the chat.
    assert "Verified outcome" not in result
    assert "did NOT succeed" not in result

    rows = await browser_tools.read_leave_requests(authed_page)
    pending_matching = [
        r for r in rows if r["type"] == "Casual Leave" and r["start_date"] == start_str and r["status"] == "pending"
    ]
    assert pending_matching == []  # nothing was actually submitted


@pytest.mark.asyncio
async def test_apply_leave_negative_reply_still_aborts_cleanly(authed_page):
    """Regression guard: a genuine decline must still behave exactly as
    before the three-way reply classification was added."""
    start_str = _distinct_weekday(3)
    script = [
        tool_call("c1", "apply_leave", {"leave_type": "CASUAL", "start": start_str, "end": start_str, "reason": "family matter"}),
        tool_call("c2", "finish", {"summary": "Done."}),
    ]
    for negative_word in ["no", "nope", "cancel"]:
        loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const(negative_word))
        result = await loop.run("apply for casual leave, family matter")
        assert "did NOT succeed: Application aborted: user did not confirm." in result


@pytest.mark.asyncio
async def test_cancel_leave_unclear_reply_does_not_cancel(authed_page):
    """Same fix, mirrored for cancel_leave: an unclear reply must surface
    verbatim and must not cancel anything.

    Uses its own freshly-created request rather than a seeded id - other
    tests in this file (e.g. test_cancel_confirmed_actually_cancels)
    legitimately cancel request #2 for real, so asserting this test's target
    starts "approved" can't safely depend on shared seed state or test order.
    """
    from agent import browser as browser_tools

    start_str = _distinct_weekday(4)
    apply_result = await browser_tools.apply_leave(authed_page, "WFH", start_str, start_str)
    request_id = apply_result["request_id"]

    try:
        user_reply = "wait, let me check something first"
        script = [
            tool_call("c1", "cancel_leave", {"request_id": request_id}),
            tool_call("c2", "finish", {"summary": "Paused."}),
        ]
        loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const(user_reply))
        result = await loop.run(f"cancel request {request_id}")

        # Same split as the apply_leave case: the words must reach the model
        # (BUG-006) but must not be reported to the user as a failed attempt
        # (BUG-008).
        tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
        cancel_result = json.loads(tool_msgs[0]["content"])
        assert cancel_result["ok"] is False
        assert cancel_result["confirmed"] is False
        assert user_reply in cancel_result["message"]

        assert "Verified outcome" not in result
        assert "did NOT complete" not in result

        rows = await browser_tools.read_leave_requests(authed_page)
        row = next(r for r in rows if r["id"] == request_id)
        assert row["status"] == "pending"  # untouched
    finally:
        await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_ledger_still_shown_when_several_mutations_happen(authed_page):
    """BUG-008 hides the ledger for a single clean success. It must NOT hide
    it for a multi-step run - that is precisely the case BUG-001 exists to
    catch, where a small model loses track and misreports one of several
    actions. Two successful cancellations in one run must still be listed.
    """
    from agent import browser as browser_tools

    first = _distinct_weekday(5)
    second = _distinct_weekday(6)
    r1 = await browser_tools.apply_leave(authed_page, "WFH", first, first)
    r2 = await browser_tools.apply_leave(authed_page, "WFH", second, second)
    id1, id2 = r1["request_id"], r2["request_id"]

    script = [
        tool_call("c1", "cancel_leave", {"request_id": id1}),
        tool_call("c2", "cancel_leave", {"request_id": id2}),
        tool_call("c3", "finish", {"summary": "Both cancelled."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const("yes"))
    result = await loop.run(f"cancel {id1} and {id2}")

    assert "Verified outcome" in result
    assert f"Cancelled request #{id1} - succeeded." in result
    assert f"Cancelled request #{id2} - succeeded." in result


@pytest.mark.asyncio
async def test_apply_leave_without_a_reason_is_never_confirmed(authed_page):
    """BUG-011: the user must never be shown a half-filled confirmation.
    A missing reason has to be collected *before* the yes/no question, not
    left as "no reason given" for the user to correct inside their answer.
    """
    from agent import browser as browser_tools

    start = _distinct_weekday(9)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call("c1", "apply_leave", {"leave_type": "CASUAL", "start": start, "end": start}),
        tool_call("c2", "finish", {"summary": "Stopped - no reason given."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
    await loop.run("apply for casual leave")

    # The confirmation gate must not have run at all.
    assert asked == []

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False
    assert payload["needs"] == ["reason"]
    assert "ask_user" in payload["message"]
    assert "Do not invent a value." in payload["message"]

    # And nothing reached the database.
    rows = await browser_tools.read_leave_requests(authed_page)
    assert [r for r in rows if r["start_date"] == start] == []


@pytest.mark.asyncio
async def test_blank_reason_counts_as_missing(authed_page):
    """A whitespace-only reason is not a reason - otherwise the model could
    satisfy the check with `reason: " "` and put an empty one in front of
    the user anyway."""
    start = _distinct_weekday(10)
    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "CASUAL", "start": start, "end": start, "reason": "   "},
        ),
        tool_call("c2", "finish", {"summary": "Stopped."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const("yes"))
    await loop.run("apply for casual leave")

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False
    assert payload["needs"] == ["reason"]


@pytest.mark.asyncio
async def test_model_can_recover_by_asking_then_reapplying(authed_page):
    """The rejection must be a workable instruction, not a dead end: after
    ask_user supplies the reason, the same call with it filled in should
    reach the confirmation and submit."""
    from agent import browser as browser_tools

    start = _distinct_weekday(11)
    questions = []

    async def answer(question: str) -> str:
        questions.append(question)
        # First question is the model asking for a reason; the second is the
        # orchestrator's own confirmation gate; the third offers the calendar
        # entry that goes with the leave once it is filed.
        return "dentist" if len(questions) == 1 else "yes"

    script = [
        tool_call("c1", "apply_leave", {"leave_type": "CASUAL", "start": start, "end": start}),
        tool_call("c2", "ask_user", {"question": "What is the reason for this leave?"}),
        tool_call(
            "c3",
            "apply_leave",
            {"leave_type": "CASUAL", "start": start, "end": start, "reason": "dentist"},
        ),
        tool_call("c4", "finish", {"summary": "Applied."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=answer)
    result = await loop.run("apply for casual leave")

    assert len(questions) == 3
    assert "reason" in questions[0].lower()
    # The confirmation only appears once the request is complete, and it
    # carries the reason the user actually gave.
    assert "dentist" in questions[1]
    assert "Confirm? (yes/no)" in questions[1]
    # The calendar entry is a separate decision, asked after the leave is
    # filed rather than promised alongside it (BUG-037).
    assert "calendar" in questions[2].lower()

    rows = await browser_tools.read_leave_requests(authed_page)
    created = [r for r in rows if r["start_date"] == start and r["status"] == "pending"]
    try:
        assert len(created) == 1
        # An applied leave now also books an all-day calendar event, so a
        # "clean" run means both halves landed and the ledger footer stays
        # hidden (BUG-008). When the calendar half fails the footer MUST
        # appear - a filed leave whose day is missing from the calendar is
        # the discrepancy it exists to surface. Which branch runs depends on
        # whether this machine has a live Nextcloud session (a password login
        # to the LMS does not create one), so assert the rule, not the
        # weather. See ARCHITECTURE.md §6.5.
        if "Verified outcome" in result:
            assert "Calendar event for that leave" in result
            assert "succeeded" in result
        else:
            assert result == "Applied."
    finally:
        for row in created:
            await browser_tools.cancel_leave(authed_page, row["id"])


@pytest.mark.asyncio
async def test_wrong_weekday_is_blocked_before_the_confirmation(authed_page):
    """BUG-012: asked for "next friday", the model resolved a Tuesday. The
    cross-check must stop that before the user is shown a confirmation, so a
    wrong date never arrives looking plausible.
    """
    from agent import browser as browser_tools

    # A Tuesday, deliberately mismatching the "friday" the user asks for.
    tuesday = _next_weekday_on_or_after(date.today() + timedelta(days=7), 1).isoformat()
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "CASUAL", "start": tuesday, "end": tuesday, "reason": "doctor appointment"},
        ),
        tool_call("c2", "finish", {"summary": "Stopped."}),
    ]
    # Compare request ids before/after rather than checking whether the date
    # is free - seeded demo data may already sit on it, and that would look
    # like a leak that never happened.
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
    await loop.run("Casual leave, next friday, doctor appointment")

    # The confirmation gate must not have run.
    assert asked == []

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False
    assert "the user said Friday" in payload["message"]
    assert "Nothing has been submitted." in payload["message"]

    after = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}
    assert after == before  # nothing was created


@pytest.mark.asyncio
async def test_matching_weekday_reaches_the_confirmation(authed_page):
    """The cross-check must not get in the way when the date is right."""
    from agent import browser as browser_tools

    friday = _next_weekday_on_or_after(date.today() + timedelta(days=7), 4).isoformat()
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "CASUAL", "start": friday, "end": friday, "reason": "doctor appointment"},
        ),
        tool_call("c2", "finish", {"summary": "Applied."}),
    ]
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
    await loop.run("Casual leave, next friday, doctor appointment")

    # The confirmation, then the separate calendar offer (BUG-037).
    assert len(asked) == 2
    assert "Friday" in asked[0]
    assert "Confirm? (yes/no)" in asked[0]

    rows = await browser_tools.read_leave_requests(authed_page)
    created = [r for r in rows if r["id"] not in before]
    try:
        assert len(created) == 1
        assert created[0]["start_date"] == friday
    finally:
        for row in created:
            await browser_tools.cancel_leave(authed_page, row["id"])


@pytest.mark.asyncio
async def test_a_correction_reply_becomes_the_text_the_check_uses(authed_page):
    """The confirmation gate's own reply replaces the text the cross-check
    judges against, so a correction is what the *next* attempt is measured
    by rather than the original request.

    Note the check is deliberately lenient about negation: a reply like
    "not Tuesday, make it Friday" names both weekdays, and a Tuesday date
    still satisfies "any named weekday is covered". That case is caught by
    the user reading the confirmation, not by this check - see BUG-012.
    """
    friday = _next_weekday_on_or_after(date.today() + timedelta(days=21), 4).isoformat()
    replies = iter(["actually make it monday", "yes"])

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "CASUAL", "start": friday, "end": friday, "reason": "dentist"},
        ),
        # The model ignores the correction and retries the same Friday.
        tool_call(
            "c2",
            "apply_leave",
            {"leave_type": "CASUAL", "start": friday, "end": friday, "reason": "dentist"},
        ),
        tool_call("c3", "finish", {"summary": "Stopped."}),
    ]
    loop, _ = await make_loop(authed_page, script, ask_user_fn=lambda q: _const(next(replies)))
    await loop.run("Casual leave next friday, dentist")

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    # First attempt matched "friday" from the task, so it reached the gate.
    first = json.loads(tool_msgs[0]["content"])
    assert first["confirmed"] is False
    assert "actually make it monday" in first["message"]
    # The correction named Monday, so the identical Friday retry is blocked.
    second = json.loads(tool_msgs[1]["content"])
    assert second["ok"] is False
    assert "the user said Monday" in second["message"]


@pytest.mark.asyncio
async def test_bare_text_gets_several_nudges_not_just_one(authed_page):
    """BUG-012: the nudge was one-shot per run, so a model that drifted into
    prose a second time ended the task dead - including right after a user
    correction. It now gets the standard retry budget."""
    script = [
        {"role": "assistant", "content": "First question?", "tool_calls": []},
        {"role": "assistant", "content": "Second question?", "tool_calls": []},
        tool_call("c1", "read_balances", {}),
        tool_call("c2", "finish", {"summary": "Recovered."}),
    ]
    loop, llm = await make_loop(authed_page, script, max_retries=3)
    result = await loop.run("tell me about my leave")

    # Both bare replies were nudged rather than ending the run, and the model
    # recovered on the third turn.
    assert result == "Recovered."
    assert llm.calls == 4


@pytest.mark.asyncio
async def test_nudges_do_not_consume_the_task_step_budget(authed_page):
    """A nudge is a correction, not progress. Charging the step budget for
    the model's formatting habit shortened every run it touched - measured
    live on nemotron, which opens with prose in most runs. With max_steps=3
    the two bare replies below would previously have left one step for the
    whole task; the work must still complete.

    The loop cannot spin on this: nudges are separately capped by max_retries.
    """
    script = [
        {"role": "assistant", "content": "Some prose", "tool_calls": []},
        {"role": "assistant", "content": "More prose", "tool_calls": []},
        tool_call("c1", "read_balances", {}),
        tool_call("c2", "finish", {"summary": "Done despite the prose."}),
    ]
    loop, llm = await make_loop(authed_page, script, max_steps=3, max_retries=3)
    result = await loop.run("tell me about my leave")

    assert result == "Done despite the prose."
    assert llm.calls == 4


@pytest.mark.asyncio
async def test_a_nullish_status_filter_lists_everything_instead_of_nothing(authed_page):
    """BUG-026: the model sent the string "None" for the optional status
    filter. It was passed straight into a string comparison, matched no row,
    and the empty list was indistinguishable from an empty account - the agent
    told the user "there are currently no leave requests on file for you"
    while a pending request sat in the database."""
    script = [
        tool_call("c1", "read_leave_requests", {"status": "None"}),
        tool_call("c2", "finish", {"summary": "Listed."}),
    ]
    loop, _ = await make_loop(authed_page, script)
    await loop.run("show me my leave")

    payload = json.loads(
        next(m["content"] for m in loop.last_messages if m.get("role") == "tool")
    )
    assert "requests" in payload, f"expected a real listing, got {payload}"
    assert payload["requests"], "a null-ish filter must list everything, not nothing"


@pytest.mark.asyncio
async def test_an_unusable_status_filter_fails_loudly(authed_page):
    """A filter that cannot be honoured must not come back as an empty list -
    silence there becomes a false statement of fact to the user."""
    script = [
        tool_call("c1", "read_leave_requests", {"status": "banana"}),
        tool_call("c2", "finish", {"summary": "Could not read."}),
    ]
    loop, _ = await make_loop(authed_page, script)
    await loop.run("show me my banana leave")

    payload = json.loads(
        next(m["content"] for m in loop.last_messages if m.get("role") == "tool")
    )
    assert payload["ok"] is False
    assert "not a leave status" in payload["error"]
    assert "do not treat this as an empty list" in payload["error"]


@pytest.mark.asyncio
async def test_cancelling_leave_refunds_the_balance_the_agent_reads(authed_page):
    """Cancelling must give the days back, and the agent must *see* it.

    Asserts the numbers the agent actually reads, through the same browser
    verbs a real run uses, rather than through the API - the user's complaint
    would be "I cancelled it but I still owe the days", and that is a claim
    about what the agent reports, not about what the service stored.

    Note this particular sequence cannot go stale: every read_balances here
    arrives from a different page (/apply, /my-leaves), so it navigates and
    re-fetches regardless. The staleness path is covered separately below.
    """
    from agent import browser as browser_tools

    def annual(balances):
        row = next(b for b in balances if b["code"] == "ANNUAL")
        return float(row["available"])

    start = _distinct_weekday(13)
    before = annual(await browser_tools.read_balances(authed_page))

    created = await browser_tools.apply_leave(
        authed_page, "ANNUAL", start, start, reason="balance refund check"
    )
    request_id = created["request_id"]
    cancelled = False
    try:
        during = annual(await browser_tools.read_balances(authed_page))
        assert during == before - 1, f"a pending day should be held: {before} -> {during}"

        result = await browser_tools.cancel_leave(authed_page, request_id)
        assert result["ok"] is True
        cancelled = True

        after = annual(await browser_tools.read_balances(authed_page))
        assert after == before, f"cancelling must refund the day: {before} -> {during} -> {after}"
    finally:
        if not cancelled:
            await browser_tools.cancel_leave(authed_page, request_id)


@pytest.mark.asyncio
async def test_balances_reread_on_the_same_page_reflect_an_out_of_band_change(authed_page):
    """A balance can change without the agent having navigated anywhere: a
    manager approves, another tab cancels, a colleague's action lands. If
    read_balances trusts the page it is already sitting on, it reports numbers
    that were true a minute ago and the user is told they still owe days they
    have back (BUG-025).

    Mutating over the API keeps the browser on /dashboard throughout, which is
    exactly the case a navigation would otherwise mask.
    """
    import httpx

    from agent import browser as browser_tools

    def annual(balances):
        return float(next(b for b in balances if b["code"] == "ANNUAL")["available"])

    start = _distinct_weekday(14)
    before = annual(await browser_tools.read_balances(authed_page))
    assert "/dashboard" in authed_page.url, "read_balances should leave us on the dashboard"

    with httpx.Client(base_url=API_URL, follow_redirects=True, timeout=15) as client:
        client.post("/api/auth/login", json={"email": "alice@corp.com", "password": "demo1234"})
        created = client.post(
            "/api/leaves",
            json={
                "leave_type": "ANNUAL",
                "start_date": start,
                "end_date": start,
                "reason": "out of band",
            },
        )
        assert created.status_code == 200, created.text
        request_id = created.json()["id"]
        try:
            # Same page, no navigation - only a re-fetch can reveal this.
            during = annual(await browser_tools.read_balances(authed_page))
            assert during == before - 1, (
                f"a balance change made while the page sat still was not seen: "
                f"{before} -> {during}"
            )
        finally:
            client.post(f"/api/leaves/{request_id}/cancel")

    after = annual(await browser_tools.read_balances(authed_page))
    assert after == before, f"the refund was not seen either: {after} != {before}"


class _CostedLLM(FakeLLM):
    """A FakeLLM that reports token usage, the way a real provider does."""

    def __init__(self, script, per_turn):
        super().__init__(script)
        self._per_turn = per_turn
        self.last_usage = None

    async def chat(self, messages, tools=None):
        msg = await super().chat(messages, tools)
        self.last_usage = dict(self._per_turn)
        return msg


@pytest.mark.asyncio
async def test_token_usage_is_recorded_per_turn_and_totalled(authed_page):
    """The provider reports what every turn cost and the agent used to throw
    it away, so a run's price was invisible - reconstructable only by
    re-measuring the prompt by hand. It now lands in the trace per turn and
    as a run total on the final event."""
    events = []

    async def sink(event):
        events.append(event)

    emitter = EventEmitter("usage-test", SCRATCH / "traces", sink=sink)
    llm = _CostedLLM(
        [
            tool_call("c1", "read_balances", {}),
            tool_call("c2", "finish", {"summary": "Read them."}),
        ],
        {"prompt": 4875, "completion": 1020, "total": 5895, "reasoning": 900},
    )
    from ncal.browser import NextcloudBrowser
    ncal = NextcloudBrowser.from_existing_page(
        authed_page, os.getenv("NEXTCLOUD_URL", "http://localhost:8080")
    )
    loop = AgentLoop(
        page=authed_page,
        emitter=emitter,
        ask_user=lambda q: _const("yes"),
        user_name="Alice Chen",
        user_role="employee",
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url=os.getenv("NEXTCLOUD_URL", "http://localhost:8080"),
        llm=llm,
        # Without a client no system tool resolves, so read_balances would
        # fail and the loop would burn its retry budget instead of taking the
        # two turns this test is counting.
        mcp_client=await connect_mcp(authed_page, ncal),
    )
    await loop.run("what are my balances?")

    usage_events = [e for e in events if e.type == "usage"]
    assert len(usage_events) == 2, "one usage event per model turn"
    assert usage_events[0].payload["turn"] == 1
    assert usage_events[0].payload["reasoning"] == 900

    assert loop.token_usage["total"] == 5895 * 2
    assert loop.token_usage["reasoning"] == 1800
    assert loop.token_usage["turns"] == 2

    final = next(e for e in events if e.type == "final")
    assert final.payload["usage"]["total"] == 11790


@pytest.mark.asyncio
async def test_a_provider_that_reports_no_usage_still_runs(authed_page):
    """Usage is opt-in: a provider (or a test's stand-in) that reports
    nothing must contribute nothing rather than break the run."""
    script = [
        tool_call("c1", "read_balances", {}),
        tool_call("c2", "finish", {"summary": "Read them."}),
    ]
    loop, _ = await make_loop(authed_page, script)  # plain FakeLLM: no last_usage
    result = await loop.run("what are my balances?")

    assert result == "Read them."
    assert loop.token_usage == {}


@pytest.mark.asyncio
async def test_impossible_request_is_rejected_before_any_confirmation(authed_page):
    """BUG-013: the user used to be asked to confirm a request that then
    failed on an overlap. Their decision was spent on nothing, and the real
    reason arrived only after the confirmation. Pre-flight validation must
    catch it first, and hand back the server's exact wording.
    """
    from agent import browser as browser_tools

    # Park a request, then deliberately request a range that covers it.
    blocker_start = _distinct_weekday(12)
    blocker = await browser_tools.apply_leave(
        authed_page, "CASUAL", blocker_start, blocker_start, reason="dentist"
    )
    blocker_id = blocker["request_id"]

    overlap_start = (date.fromisoformat(blocker_start) - timedelta(days=1)).isoformat()
    overlap_end = (date.fromisoformat(blocker_start) + timedelta(days=1)).isoformat()

    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {
                "leave_type": "ANNUAL",
                "start": overlap_start,
                "end": overlap_end,
                "reason": "Vacation",
            },
        ),
        tool_call("c2", "finish", {"summary": "Could not apply."}),
    ]
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    try:
        loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
        await loop.run("apply for annual leave, vacation")

        # Exactly one thing was put to the user, and it is the explanation -
        # never a confirmation for a request that cannot succeed.
        assert len(asked) == 1
        shown = asked[0]
        assert "Confirm? (yes/no)" not in shown

        # BUG-014: the specifics must be in the text the *user* sees, built in
        # code - not left to the model to relay.
        assert f"#{blocker_id}" in shown
        assert "Casual Leave" in shown
        assert "overlaps" in shown
        assert "pending" in shown
        assert "Nothing has been submitted." in shown

        tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
        payload = json.loads(tool_msgs[0]["content"])
        assert payload["ok"] is False
        assert payload["shown_to_user"] == shown
        assert payload["user_reply"] == "yes"
        # The model is told not to repeat what the user has already been shown.
        assert "already been shown" in payload["message"]

        after = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}
        assert after == before  # nothing written
    finally:
        await browser_tools.cancel_leave(authed_page, blocker_id)


@pytest.mark.asyncio
async def test_every_overlapping_request_is_named_not_just_the_first(authed_page):
    """BUG-014: reporting only the first clash makes the user clear conflicts
    one round-trip at a time. All of them must be listed at once."""
    from agent import browser as browser_tools

    # Both days come from the bookable list rather than being counted off the
    # calendar by hand. Adding two days and stepping over weekends still lands
    # on public holidays - with the slot near year-end it picked 31 December,
    # which the server refuses, leaving `b` with no request_id and the failure
    # surfacing in this test's own teardown.
    bookable = _bookable_days()
    first = date.fromisoformat(_distinct_weekday(14))
    second = next(day for day in bookable if day > first)
    first_start, second_start = first.isoformat(), second.isoformat()

    a = await browser_tools.apply_leave(
        authed_page, "CASUAL", first_start, first_start, reason="one"
    )
    b = await browser_tools.apply_leave(
        authed_page, "WFH", second_start, second_start, reason="two"
    )

    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "different dates then"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {
                "leave_type": "ANNUAL",
                "start": first_start,
                "end": second_start,
                "reason": "Vacation",
            },
        ),
        tool_call("c2", "finish", {"summary": "Could not apply."}),
    ]
    try:
        loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
        await loop.run("apply for annual leave, vacation")

        assert len(asked) == 1
        shown = asked[0]
        assert f"#{a['request_id']}" in shown
        assert f"#{b['request_id']}" in shown
        assert "Casual Leave" in shown
        assert "Work From Home" in shown
    finally:
        await browser_tools.cancel_leave(authed_page, a["request_id"])
        await browser_tools.cancel_leave(authed_page, b["request_id"])


@pytest.mark.asyncio
async def test_preflight_validation_writes_nothing(authed_page):
    """The dry run must be genuinely read-only - otherwise it would create
    the very request it is checking for."""
    from agent import browser as browser_tools

    start = _distinct_weekday(13)
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    result = await browser_tools.validate_leave(
        authed_page, "CASUAL", start, start, reason="checkup"
    )
    assert result["ok"] is True
    assert result["days"] == 1

    after = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}
    assert after == before


@pytest.mark.asyncio
async def test_preflight_uses_the_same_rules_as_a_real_submission(authed_page):
    """The dry run reuses `validate_leave_request` server-side, so its verdict
    must match what an actual submission decides - a divergence here would be
    worse than no pre-flight at all."""
    from agent import browser as browser_tools

    # A weekend-only range: zero working days, rejected by the real rules.
    saturday = _next_weekday_on_or_after(date.today() + timedelta(days=14), 5)
    sunday = (saturday + timedelta(days=1)).isoformat()

    preflight = await browser_tools.validate_leave(
        authed_page, "CASUAL", saturday.isoformat(), sunday, reason="weekend"
    )
    assert preflight["ok"] is False
    assert any("working day" in e["message"] for e in preflight["errors"])

    # And the real submission agrees.
    real = await browser_tools.apply_leave(
        authed_page, "CASUAL", saturday.isoformat(), sunday, reason="weekend"
    )
    assert real["ok"] is False


@pytest.mark.asyncio
async def test_an_invented_reason_never_reaches_the_user(authed_page):
    """BUG-015: replays the real failure - the user asked for leave without
    stating a reason, and the model submitted "Family gathering" anyway. The
    confirmation must not be shown, and nothing may be written.
    """
    from agent import browser as browser_tools

    start = _distinct_weekday(15)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {
                "leave_type": "ANNUAL",
                "start": start,
                "end": start,
                "reason": "Family gathering",  # never said by the user
            },
        ),
        tool_call("c2", "finish", {"summary": "Stopped."}),
    ]
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
    await loop.run("apply for annual leave on that day")

    assert asked == []  # no confirmation for a reason the user never gave

    tool_msgs = [m for m in loop.last_messages if m.get("role") == "tool"]
    payload = json.loads(tool_msgs[0]["content"])
    assert payload["ok"] is False
    assert payload["needs"] == ["reason"]
    assert "the user never said that" in payload["message"]

    after = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}
    assert after == before


@pytest.mark.asyncio
async def test_a_reason_the_user_actually_gave_is_accepted(authed_page):
    """The check must not obstruct the normal path: a reason stated in the
    user's own request goes straight through to the confirmation."""
    from agent import browser as browser_tools

    start = _distinct_weekday(16)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {
                "leave_type": "ANNUAL",
                "start": start,
                "end": start,
                "reason": "doctor appointment",
            },
        ),
        tool_call("c2", "finish", {"summary": "Applied."}),
    ]
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    loop, _ = await make_loop(authed_page, script, ask_user_fn=record)
    await loop.run("apply annual leave, I have a doctor appointment")

    # The confirmation, then the separate calendar offer (BUG-037).
    assert len(asked) == 2
    assert "doctor appointment" in asked[0]
    assert "Confirm? (yes/no)" in asked[0]

    rows = await browser_tools.read_leave_requests(authed_page)
    created = [r for r in rows if r["id"] not in before]
    try:
        assert len(created) == 1
    finally:
        for row in created:
            await browser_tools.cancel_leave(authed_page, row["id"])


@pytest.mark.asyncio
async def test_asking_the_user_for_a_reason_grounds_the_retry(authed_page):
    """The recovery path must work end to end: rejected invention →
    ask_user → the user's words → confirmation → submitted."""
    from agent import browser as browser_tools

    start = _distinct_weekday(17)
    questions = []

    async def answer(question: str) -> str:
        questions.append(question)
        return "dentist" if len(questions) == 1 else "yes"

    script = [
        tool_call(
            "c1",
            "apply_leave",
            {"leave_type": "ANNUAL", "start": start, "end": start, "reason": "Personal reasons"},
        ),
        tool_call("c2", "ask_user", {"question": "What is the reason for this leave?"}),
        tool_call(
            "c3",
            "apply_leave",
            {"leave_type": "ANNUAL", "start": start, "end": start, "reason": "dentist"},
        ),
        tool_call("c4", "finish", {"summary": "Applied."}),
    ]
    before = {r["id"] for r in await browser_tools.read_leave_requests(authed_page)}

    loop, _ = await make_loop(authed_page, script, ask_user_fn=answer)
    await loop.run("apply for annual leave")

    assert len(questions) == 3
    assert "reason" in questions[0].lower()
    assert "dentist" in questions[1]  # the user's own word reaches the confirmation
    # Third is the calendar offer, asked only once the leave is filed (BUG-037).
    assert "calendar" in questions[2].lower()

    rows = await browser_tools.read_leave_requests(authed_page)
    created = [r for r in rows if r["id"] not in before]
    try:
        assert len(created) == 1
        assert created[0]["reason"] == "dentist"
    finally:
        for row in created:
            await browser_tools.cancel_leave(authed_page, row["id"])


# --- MCP wiring for tests -------------------------------------------------
#
# The agent reaches every system tool over MCP, so a loop under test needs a
# connected client or nothing will execute. These build the real browser-backed
# servers over the same authenticated page the fixture opened, which means the
# tests exercise the actual runtime path (client -> protocol -> server ->
# adapter) rather than a mock of it.
#
# The calendar server binds to the NextcloudBrowser *instance*, so a test that
# replaces `loop.ncal.create_event` still has its stand-in called - the lookup
# happens per invocation, inside the server.

async def connect_mcp(page, ncal):
    from agent.mcp_client import McpToolClient
    from lms.browser_mcp_server import build_server as build_lms_server
    from ncal.browser_mcp_server import build_server as build_calendar_server

    client = McpToolClient()
    await client.connect_in_process("leave-management", build_lms_server(page))
    await client.connect_in_process("nextcloud-calendar", build_calendar_server(ncal))
    return client
