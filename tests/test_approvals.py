"""Manager approvals: the browser verbs, and the gates around them.

Two levels are covered here. The first half drives `read_team_leave_requests`
and `decide_leave` against the live app with no LLM involved - if those fail,
the tools are broken and no prompt work will help. The second half scripts a
fake LLM through `AgentLoop` to prove the gates hold: a decision on someone
else's leave cannot happen without a human confirmation, a rejection cannot
happen without a note the manager actually gave, and a request id the model
invented is caught before anyone is asked to approve anything.

**Every fixture here books leave for Bob.** Only Alice gets seeded history
(`_seed_alice_history`) and every other test file drives Alice, so using Bob
means these tests cannot collide with anyone else's dates - the overlap rule
is per-user. That matters because approval tests consume queue state by
design: they turn a pending request into a decided one, so they must bring
their own (BUG-009).
"""

import asyncio
import json
import os
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from agent.browser import AgentBrowser, ToolError
from agent.events import EventEmitter
from agent.loop import AgentLoop
from agent import browser as browser_tools

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"

MANAGER = ("maya@corp.com", "demo1234")
EMPLOYEE = ("bob@corp.com", "demo1234")


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _bob_workday(slot: int) -> str:
    """A working day unique to each caller, well clear of every other test.

    Starts far enough out that nothing seeded reaches it, skips weekends and
    public holidays, and is bounded by 31 December because balances only
    exist for the current year - a slot that drifted into January would fail
    with "No allocation exists for <next year>", a fixture bug that reads
    exactly like a product bug.
    """
    from lms.app.seed import _holidays_for

    today = date.today()
    holidays = {d for d, _ in _holidays_for(today.year)}
    end_of_year = date(today.year, 12, 31)

    days = []
    day = today + timedelta(days=60)
    while day <= end_of_year:
        if day.weekday() < 5 and day not in holidays:
            days.append(day)
        day += timedelta(days=1)
    if not days:
        pytest.skip("no bookable days left in the current year for approval fixtures")
    # Space slots out so two of them can never land on adjacent calendar days.
    return days[(slot * 4) % len(days)].isoformat()


@contextmanager
def _client(credentials):
    """A logged-in API client. Cookies persist on the client, same as a browser.

    Used only to set up and tear down fixture data - never to exercise the
    behaviour under test, which always goes through the real page.
    """
    client = httpx.Client(base_url=API_URL, timeout=10.0)
    try:
        resp = client.post(
            "/api/auth/login", json={"email": credentials[0], "password": credentials[1]}
        )
        resp.raise_for_status()
        yield client
    finally:
        client.close()


def _create_pending_for_bob(slot: int, leave_type: str = "WFH", reason: str = "fixture") -> tuple:
    """Put one fresh pending request in Maya's queue. Returns (id, iso_date)."""
    day = _bob_workday(slot)
    with _client(EMPLOYEE) as client:
        resp = client.post(
            "/api/leaves",
            json={
                "leave_type": leave_type,
                "start_date": day,
                "end_date": day,
                "reason": reason,
            },
        )
        assert resp.status_code == 200, f"fixture setup failed: {resp.text}"
        return resp.json()["id"], day


def _status_of(request_id: int) -> str:
    """Ground truth, read straight from the database rather than the page."""
    from sqlmodel import Session

    from lms.app.models import LeaveRequest, engine

    with Session(engine) as session:
        row = session.get(LeaveRequest, request_id)
        return row.status.value if row else "missing"


def _note_of(request_id: int):
    from sqlmodel import Session

    from lms.app.models import LeaveRequest, engine

    with Session(engine) as session:
        row = session.get(LeaveRequest, request_id)
        return row.decision_note if row else None


def _cleanup(request_id: int) -> None:
    """Return the request to a state that cannot collide with a later run.

    Both outcomes a test can leave behind have to be undone: still pending,
    and approved. The overlap rule counts pending and approved alike, so an
    approved leftover breaks the *next* run's fixture setup - which then looks
    like a product bug rather than the test-hygiene problem it is (BUG-009).
    Rejected and cancelled requests are already inert.
    """
    if _status_of(request_id) not in ("pending", "approved"):
        return
    with _client(EMPLOYEE) as client:
        client.post(f"/api/leaves/{request_id}/cancel")


async def _login_as(browser: AgentBrowser, credentials):
    """Run the real auth handshake, with the human's typing simulated."""
    emitter = EventEmitter("approvals-test", SCRATCH / "traces")

    async def simulate_human_login():
        await asyncio.sleep(1.0)
        page = browser.page
        await page.get_by_test_id("login-email").fill(credentials[0])
        await page.get_by_test_id("login-password").fill(credentials[1])
        await page.get_by_test_id("login-submit").click()

    login_task = asyncio.create_task(simulate_human_login())
    me = await browser.ensure_authenticated(emitter, force=True, timeout_seconds=20)
    await login_task
    return me


@pytest.fixture
async def manager_page():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "approvals_manager_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    me = await _login_as(browser, MANAGER)
    assert me["role"] == "manager"

    yield browser.page
    await browser.stop()


@pytest.fixture
async def employee_page():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "approvals_employee_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    me = await _login_as(browser, EMPLOYEE)
    assert me["role"] == "employee"

    yield browser.page
    await browser.stop()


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
    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0
        self.tools_seen = None

    async def chat(self, messages, tools=None):
        self.calls += 1
        self.tools_seen = tools
        if not self.script:
            return {"role": "assistant", "content": "done", "tool_calls": []}
        return self.script.pop(0)

    async def aclose(self):
        pass


async def _const(value):
    return value


async def make_loop(page, script, ask_user_fn=None, role="manager", name="Maya Rodriguez", **kw):
    llm = FakeLLM(script)
    emitter = EventEmitter("approvals-test", SCRATCH / "traces")
    ask_user_fn = ask_user_fn or (lambda q: _const("yes"))
    from ncal.browser import NextcloudBrowser
    from tests.test_agent_loop import connect_mcp
    ncal = NextcloudBrowser.from_existing_page(page, os.getenv("NEXTCLOUD_URL", "http://localhost:8080"))
    client = await connect_mcp(page, ncal)
    return (
        AgentLoop(
            page=page,
            emitter=emitter,
            ask_user=ask_user_fn,
            user_name=name,
            user_role=role,
            screenshots_dir=SCRATCH / "shots",
            # Required since the Nextcloud work gave AgentLoop a calendar
            # session. Nothing in this file touches the calendar, but the
            # constructor needs it - without it every test here died at
            # construction with a TypeError instead of testing an approval.
            ncal_base_url=os.getenv("NEXTCLOUD_URL", "http://localhost:8080"),
            llm=llm,
            mcp_client=client,
            **kw,
        ),
        llm,
    )


# ---------------------------------------------------------------------------
# Level 1: the browser verbs, no LLM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_team_leave_requests_lists_a_reports_request(manager_page):
    request_id, day = _create_pending_for_bob(1)
    try:
        rows = await browser_tools.read_team_leave_requests(manager_page)
        match = next((r for r in rows if r["id"] == request_id), None)
        assert match is not None, f"#{request_id} missing from {rows}"
        assert match["employee"] == "Bob Okafor"
        # ISO comes from the data attributes, not the human-formatted cell.
        assert match["start_date"] == day
        assert match["end_date"] == day
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_approve_marks_the_request_approved(manager_page):
    request_id, _ = _create_pending_for_bob(2)
    try:
        result = await browser_tools.decide_leave(manager_page, request_id, approve=True)
        assert result["ok"] is True
        assert result["status"] == "approved"
        assert f"#{request_id}" in result["message"]
        assert _status_of(request_id) == "approved"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_reject_marks_the_request_rejected_and_stores_the_note(manager_page):
    request_id, _ = _create_pending_for_bob(3)
    try:
        result = await browser_tools.decide_leave(
            manager_page, request_id, approve=False, note="team is short staffed"
        )
        assert result["ok"] is True
        assert result["status"] == "rejected"
        assert _status_of(request_id) == "rejected"
        # The note went through the page's own input, not a direct API call.
        assert _note_of(request_id) == "team is short staffed"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_approving_a_request_not_in_the_queue_raises(manager_page):
    await browser_tools.goto_page(manager_page, "approvals")
    with pytest.raises(ToolError) as excinfo:
        await browser_tools.decide_leave(manager_page, 999_999, approve=True)
    assert "999999" in str(excinfo.value)


@pytest.mark.asyncio
async def test_a_failed_decision_surfaces_in_the_error_banner(manager_page):
    """BUG-016: the page used to swallow API failures entirely.

    Load the queue while the request is pending, cancel it behind the page's
    back, then click Approve. The API answers 422 (no longer pending) and the
    manager must be told - previously this was an unhandled promise rejection
    and the row simply sat there with no feedback at all.
    """
    request_id, _ = _create_pending_for_bob(4)
    try:
        await browser_tools.read_team_leave_requests(manager_page)  # queue now on screen
        with _client(EMPLOYEE) as client:
            client.post(f"/api/leaves/{request_id}/cancel")

        result = await browser_tools.decide_leave(manager_page, request_id, approve=True)
        assert result["ok"] is False
        assert result["error"], "an error banner should have carried the reason"
        assert _status_of(request_id) == "cancelled"
    finally:
        _cleanup(request_id)


# ---------------------------------------------------------------------------
# Level 2: the gates, driven through AgentLoop with a scripted model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_requires_confirmation_and_honours_no(manager_page):
    """The gate is the whole point: this decision lands on someone who is not
    in the conversation and never sees the confirmation."""
    request_id, _ = _create_pending_for_bob(5)
    asked = []

    async def decline(question: str) -> str:
        asked.append(question)
        return "no"

    try:
        script = [
            tool_call("c1", "approve_leave", {"request_id": request_id}),
            tool_call("c2", "finish", {"summary": "Did not approve."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=decline)
        await loop.run(f"approve request {request_id}")

        assert len(asked) == 1
        assert "Confirm? (yes/no)" in asked[0]
        assert _status_of(request_id) == "pending"  # ground truth: untouched
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_confirmation_is_built_from_the_queue_not_the_model(manager_page):
    """The model supplies only a request id. The employee's name, the leave
    type and the real dates in the confirmation are all read from the live
    page, so the model cannot misdescribe what it is about to approve."""
    request_id, day = _create_pending_for_bob(6, leave_type="CASUAL")
    asked = []

    async def decline(question: str) -> str:
        asked.append(question)
        return "no"

    try:
        script = [
            tool_call("c1", "approve_leave", {"request_id": request_id}),
            tool_call("c2", "finish", {"summary": "Stopped."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=decline)
        await loop.run(f"approve {request_id}")

        question = asked[0]
        assert "APPROVE" in question
        assert "Bob Okafor" in question
        assert "Casual" in question
        # The human-formatted date carries the weekday, so a wrong one is obvious.
        assert date.fromisoformat(day).strftime("%A") in question
        assert "balance" in question
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_rejection_without_a_note_never_reaches_confirmation(manager_page):
    request_id, _ = _create_pending_for_bob(7)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    try:
        script = [
            tool_call("c1", "reject_leave", {"request_id": request_id, "note": "   "}),
            tool_call("c2", "finish", {"summary": "Could not reject."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=record)
        await loop.run(f"reject request {request_id}")

        assert asked == [], "the user must not be asked to confirm an incomplete rejection"
        assert _status_of(request_id) == "pending"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_a_rejection_note_the_manager_never_gave_is_refused(manager_page):
    """BUG-015 applied to decisions: an invented note lands on the employee's
    permanent record. Presence is not provenance."""
    request_id, _ = _create_pending_for_bob(8)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    try:
        script = [
            tool_call(
                "c1",
                "reject_leave",
                {"request_id": request_id, "note": "Insufficient staffing coverage"},
            ),
            tool_call("c2", "finish", {"summary": "Could not reject."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=record)
        # The manager never used any of those words.
        await loop.run(f"reject request {request_id}")

        assert asked == [], "an invented note must be caught before any confirmation"
        assert _status_of(request_id) == "pending"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_a_note_the_manager_did_give_is_accepted(manager_page):
    request_id, _ = _create_pending_for_bob(9)
    asked = []

    async def confirm(question: str) -> str:
        asked.append(question)
        return "yes"

    try:
        script = [
            tool_call(
                "c1", "reject_leave", {"request_id": request_id, "note": "short staffed"}
            ),
            tool_call("c2", "finish", {"summary": "Rejected."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=confirm)
        await loop.run(f"reject request {request_id}, we are short staffed that week")

        assert len(asked) == 1
        assert "REJECT" in asked[0]
        assert "short staffed" in asked[0]
        assert _status_of(request_id) == "rejected"
        assert _note_of(request_id) == "short staffed"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_an_invented_request_id_is_caught_and_the_real_queue_shown(manager_page):
    """BUG-013/BUG-014 applied to approvals: the manager is never asked to
    approve something that cannot happen, and the explanation naming what is
    actually pending is generated in code rather than left to the model."""
    request_id, _ = _create_pending_for_bob(10)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "ok"

    try:
        script = [
            tool_call("c1", "approve_leave", {"request_id": 987_654}),
            tool_call("c2", "finish", {"summary": "Could not find it."}),
        ]
        loop, _ = await make_loop(manager_page, script, ask_user_fn=record)
        await loop.run("approve request 987654")

        assert len(asked) == 1
        explanation = asked[0]
        assert "987654" in explanation
        assert "Confirm? (yes/no)" not in explanation
        # The real queue is listed, so the manager has a next move.
        assert f"#{request_id}" in explanation
        assert "Bob Okafor" in explanation
        assert _status_of(request_id) == "pending"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_an_employee_cannot_approve_anything(employee_page):
    """Code enforcement, not schema filtering: even when the model is handed
    the tool name directly, the loop refuses it for a non-manager."""
    request_id, _ = _create_pending_for_bob(11)
    asked = []

    async def record(question: str) -> str:
        asked.append(question)
        return "yes"

    try:
        script = [
            tool_call("c1", "approve_leave", {"request_id": request_id}),
            tool_call("c2", "finish", {"summary": "I cannot do that."}),
        ]
        loop, _ = await make_loop(
            employee_page, script, ask_user_fn=record, role="employee", name="Bob Okafor"
        )
        await loop.run(f"approve request {request_id}")

        assert asked == []
        assert _status_of(request_id) == "pending"
    finally:
        _cleanup(request_id)


@pytest.mark.asyncio
async def test_the_ledger_records_a_real_approval(manager_page):
    """BUG-001 applied to decisions: the employee whose leave this is cannot
    see the conversation, so what the model claims happened is checked against
    what the tool actually returned."""
    request_id, _ = _create_pending_for_bob(12)
    try:
        false_summary = f"I have rejected request #{request_id} as you asked."
        script = [
            tool_call("c1", "approve_leave", {"request_id": request_id}),
            tool_call("c2", "cancel_leave", {"request_id": 987_654}),
            tool_call("c3", "finish", {"summary": false_summary}),
        ]
        loop, _ = await make_loop(manager_page, script)
        result = await loop.run(f"approve {request_id}")

        assert "Verified outcome" in result
        assert f"Approved request #{request_id} - succeeded." in result
        assert _status_of(request_id) == "approved"
    finally:
        _cleanup(request_id)


# ---------------------------------------------------------------------------
# Level 3: role-gated schemas (no browser needed)
# ---------------------------------------------------------------------------


def test_manager_tools_are_hidden_from_employees():
    """Role filtering now applies to the MCP-DISCOVERED set, so the tools are
    supplied here the way the loop supplies them at runtime rather than read
    from a hard-coded list that no longer exists."""
    from agent.prompt import MANAGER_TOOL_NAMES, schemas_for_role

    discovered = [
        {"type": "function", "function": {"name": n, "description": "", "parameters": {}}}
        for n in ("read_balances", "apply_leave", *MANAGER_TOOL_NAMES)
    ]
    employee = {t["function"]["name"] for t in schemas_for_role("employee", discovered)}
    manager = {t["function"]["name"] for t in schemas_for_role("manager", discovered)}

    assert MANAGER_TOOL_NAMES & employee == set()
    assert MANAGER_TOOL_NAMES <= manager
    # Stated as a relationship, not two magic numbers. The counts were 9/12
    # when only leave tools existed; the calendar work made them 11/14 and
    # then 12/15, and the literals silently went stale each time without
    # catching anything a wrong count would have caught. What actually
    # matters is that the two lists differ by exactly the manager tools.
    assert manager - employee == MANAGER_TOOL_NAMES
    assert employee == manager - MANAGER_TOOL_NAMES


def test_manager_rules_only_reach_a_managers_prompt():
    from agent.prompt import build_system_prompt

    employee = build_system_prompt(date.today(), "Bob Okafor", "employee")
    manager = build_system_prompt(date.today(), "Maya Rodriguez", "manager")

    assert "read_team_leave_requests" not in employee
    assert "read_team_leave_requests" in manager
    assert "MANAGER'S OWN WORDS" in manager


@pytest.mark.asyncio
async def test_reject_leave_requires_a_note_in_its_schema():
    """The note is what lands on the employee's record, so it must be
    mandatory in the contract and not merely requested in prose.

    Asserted against the schema the MCP server actually advertises, which is
    now the only definition of this tool - there is no second hand-written
    copy in prompt.py to drift from it.
    """
    from agent.mcp_client import McpToolClient
    from lms.browser_mcp_server import build_server

    client = McpToolClient()
    try:
        await client.connect_in_process("leave-management", build_server(object()))
        reject = client.descriptor("reject_leave")["input_schema"]
        approve = client.descriptor("approve_leave")["input_schema"]

        assert set(reject.get("required", [])) == {"request_id", "note"}
        # A note on approval is optional; on rejection it is not.
        assert set(approve.get("required", [])) == {"request_id"}
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# The sentence a manager reads before changing someone else's record
# ---------------------------------------------------------------------------


def _confirmation(days, note=None, approve=True):
    from agent.loop import AgentLoop

    class Bare(AgentLoop):
        def __init__(self):
            pass

    row = {
        "id": 4, "employee": "Alice Chen", "type": "Annual Leave",
        "start_date": "2026-09-23", "end_date": "2026-09-30",
        "dates": "23 - 30 September 2026", "days": days,
    }
    return Bare()._build_decision_confirmation(row, approve, note)


def test_the_day_count_keeps_its_noun():
    """Live wording, trace 3e8a6dc64981: "Alice Chen's Annual Leave, 6 on
    Wednesday, 23 to ...". This sentence is the only description of what a
    manager is about to do to somebody else's record, so a dropped noun is not
    cosmetic."""
    assert "6 days on Wednesday" in _confirmation("6")
    assert ", 6 on " not in _confirmation("6")


def test_a_single_day_is_singular():
    assert "1 day on " in _confirmation("1")
    assert "1 days" not in _confirmation("1")


def test_a_half_day_reads_sensibly():
    assert "0.5 days on " in _confirmation("0.5")


def test_an_unknown_day_count_is_simply_omitted():
    """Better to say nothing than to invent a number on a confirmation that
    changes a third party's balance."""
    text = _confirmation(None)
    assert "Annual Leave, on Wednesday" in text
    assert "None" not in text


def test_the_employee_is_named_twice_and_the_effect_spelled_out():
    text = _confirmation("6")
    assert text.count("Alice Chen") == 2
    assert "changes Alice Chen's leave record and balance" in text
