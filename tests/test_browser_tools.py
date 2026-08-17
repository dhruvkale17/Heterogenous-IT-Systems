"""Phase-3 check: drive the browser tools end-to-end with no LLM involved.

This is the regression net described in the plan - if these fail, the tools
themselves are broken and no amount of prompt tuning will fix the agent.
Requires the LMS API (:8010) and web (:5173) to already be running; see
run.sh. The "human" login step is simulated by filling the form directly,
since there's no person at the keyboard in CI - this still exercises the
real polling/detection logic in ensure_authenticated.
"""

import asyncio
import os
from pathlib import Path

from datetime import date, timedelta

import pytest

from agent.browser import AgentBrowser
from agent.events import EventEmitter
from agent import browser as browser_tools

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"


@pytest.fixture
async def authed_browser():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "storage_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    emitter = EventEmitter("test-run", SCRATCH / "traces")

    async def simulate_human_login():
        # Give ensure_authenticated a moment to land on /login first.
        await asyncio.sleep(1.0)
        page = browser.page
        await page.get_by_test_id("login-email").fill("alice@corp.com")
        await page.get_by_test_id("login-password").fill("demo1234")
        await page.get_by_test_id("login-submit").click()

    login_task = asyncio.create_task(simulate_human_login())
    me = await browser.ensure_authenticated(emitter, API_URL, force=True, timeout_seconds=20)
    await login_task

    assert me["email"] == "alice@corp.com"
    yield browser
    await browser.stop()



def _free_weekday(offset_days: int = 90) -> str:
    """A future working day clear of seeded demo data and of holidays.

    Hardcoded dates made this file unsafe to run twice: a request left behind
    by an earlier run trips the server's genuine OVERLAP rule, and the failure
    looks exactly like a product bug. (The BUG-009 cleanup fixed
    test_agent_loop.py but never reached this file.)
    """
    from lms.app.seed import _holidays_for

    today = date.today()
    holidays = {d for d, _ in _holidays_for(today.year)}
    day = today + timedelta(days=offset_days)
    while day.weekday() >= 5 or day in holidays:
        day += timedelta(days=1)
    return day.isoformat()

@pytest.mark.asyncio
async def test_auth_handshake_persists_session(authed_browser):
    storage_path = SCRATCH / "storage_state.json"
    assert storage_path.exists()


@pytest.mark.asyncio
async def test_read_balances(authed_browser):
    balances = await browser_tools.read_balances(authed_browser.page)
    codes = {b["code"] for b in balances}
    assert {"ANNUAL", "SICK", "CASUAL", "UNPAID", "WFH"} <= codes


@pytest.mark.asyncio
async def test_apply_and_cancel_round_trip(authed_browser):
    page = authed_browser.page

    start = _free_weekday(90)
    result = await browser_tools.apply_leave(
        page, leave_type="SICK", start=start, end=start, reason="checkup"
    )
    assert result["ok"] is True
    assert result["request_id"] is not None
    req_id = result["request_id"]

    try:
        rows = await browser_tools.read_leave_requests(page)
        assert any(r["id"] == req_id and r["status"] == "pending" for r in rows)

        cancel_result = await browser_tools.cancel_leave(page, req_id)
        assert cancel_result["ok"] is True

        rows_after = await browser_tools.read_leave_requests(page)
        assert any(r["id"] == req_id and r["status"] == "cancelled" for r in rows_after)
    finally:
        # If an assertion above fails mid-way the request must not be left
        # pending, or the next run collides with it. On the happy path it is
        # already cancelled, so a second attempt legitimately finds no Cancel
        # button - that is success, not an error.
        try:
            await browser_tools.cancel_leave(page, req_id)
        except browser_tools.ToolError:
            pass


@pytest.mark.asyncio
async def test_apply_leave_surfaces_validation_error(authed_browser):
    page = authed_browser.page
    # End before start -> the real server-side validation error should come back.
    result = await browser_tools.apply_leave(
        page, leave_type="ANNUAL", start=_free_weekday(120), end=_free_weekday(100)
    )
    assert result["ok"] is False
    assert any("before" in e.lower() for e in result["errors"])


@pytest.mark.asyncio
async def test_cancel_already_started_leave_is_rejected(authed_browser):
    """Needs a leave that has already begun, which cannot be created through
    the app: backdating is refused for everything except sick leave, and the
    rule under test only bites once a request is approved as well.

    So this depends on the seeder's past-dated approved request - a real
    dependency, previously hidden behind the hardcoded id 1. If the leave
    table has been emptied (a deliberate reset, say) there is nothing here to
    exercise, and saying so is more honest than failing as though the product
    had broken.
    """
    page = authed_browser.page
    today = date.today().isoformat()
    rows = await browser_tools.read_leave_requests(page)
    started = [
        r
        for r in rows
        if r.get("status") == "approved" and (r.get("start_date") or "9999-99-99") < today
    ]
    if not started:
        pytest.skip("no already-started approved leave on this database - reseed to cover this")

    result = await browser_tools.cancel_leave(page, started[0]["id"])
    assert result["ok"] is False
    assert "cancel" in result["error"].lower()


@pytest.mark.asyncio
async def test_goto_page_navigates_via_real_nav_link(authed_browser):
    page = authed_browser.page
    result = await browser_tools.goto_page(page, "dashboard")
    assert result == {"ok": True, "page": "dashboard"}
    assert "/dashboard" in page.url


@pytest.mark.asyncio
async def test_read_holidays(authed_browser):
    holidays = await browser_tools.read_holidays(authed_browser.page)
    assert len(holidays) > 0
    assert "day" in holidays[0] and "name" in holidays[0]
