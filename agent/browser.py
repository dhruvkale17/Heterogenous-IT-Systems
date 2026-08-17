"""Headed Chromium session and the human-in-the-loop auth handshake.

The agent never types into the login form. It opens a real, visible browser
window, navigates to /login, and then waits - the human types their own
credentials. Once the app clearly shows a logged-in state (the dashboard nav
renders), the session's storage_state is persisted so a later run can skip
straight past this step.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from .events import AUTH_OK, AWAITING_AUTH, EventEmitter


class AuthTimeoutError(Exception):
    pass


class AgentBrowser:
    """Owns the Playwright process, browser, context and page for one run."""

    def __init__(self, web_base_url: str, storage_state_path: Path):
        self.web_base_url = web_base_url.rstrip("/")
        self.storage_state_path = storage_state_path
        self._playwright: Optional[Playwright] = None
        self._browser = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

    async def start(self) -> None:
        self._playwright = await async_playwright().start()
        # Headed: the whole point is that the human can see and use this window.
        self._browser = await self._playwright.chromium.launch(headless=False, args=["--window-size=1280,900"])
        self.context = await self._browser.new_context(viewport={"width": 1280, "height": 900})
        self.page = await self.context.new_page()

    async def stop(self) -> None:
        if self.context:
            await self.context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def _is_session_valid(self) -> bool:
        """Ask the API directly rather than guessing from the DOM."""
        try:
            resp = await self.page.request.get(f"{self.web_base_url.replace('5173', '8010')}/api/auth/me")
            return resp.ok
        except Exception:
            return False

    async def ensure_authenticated(
        self,
        emitter: EventEmitter,
        api_base_url: str,
        force: bool = False,
        timeout_seconds: int = 180,
    ) -> dict:
        """Get a logged-in session, prompting the human if needed.

        Returns the authenticated user's info ({email, full_name, role}).
        """
        if force and self.storage_state_path.exists():
            self.storage_state_path.unlink()

        if not force and self.storage_state_path.exists():
            await self.context.add_cookies(_cookies_from_storage_state(self.storage_state_path))
            await self.page.goto(f"{self.web_base_url}/dashboard")
            me = await self._fetch_me(api_base_url)
            if me is not None:
                return me
            # Saved cookie no longer works - fall through to a fresh login.

        await self.page.goto(f"{self.web_base_url}/login")
        await emitter.emit(
            AWAITING_AUTH,
            {
                "message": "Waiting for you to sign in in the browser window…",
                "timeout_seconds": timeout_seconds,
            },
        )

        deadline = time.monotonic() + timeout_seconds
        poll_interval = 0.5
        while time.monotonic() < deadline:
            me = await self._fetch_me(api_base_url)
            if me is not None:
                storage = await self.context.storage_state()
                self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
                self.storage_state_path.write_text(_json_dump(storage))
                # `system` on every auth event, so the console can name the
                # application that was signed into instead of inferring it
                # from the payload's shape. The calendar's AUTH_OK carries no
                # user record at all, and the console rendered its missing
                # fields as "signed in as undefined (undefined)".
                await emitter.emit(AUTH_OK, {"system": "Leave Management", "user": me})
                return me
            await asyncio.sleep(poll_interval)

        raise AuthTimeoutError(
            f"No successful sign-in detected within {timeout_seconds}s. Aborting this run."
        )

    async def _fetch_me(self, api_base_url: str) -> Optional[dict]:
        try:
            resp = await self.page.request.get(f"{api_base_url}/api/auth/me")
            if resp.ok:
                return await resp.json()
        except Exception:
            pass
        return None


def _cookies_from_storage_state(path: Path) -> list:
    import json

    data = json.loads(path.read_text())
    return data.get("cookies", [])


def _json_dump(obj) -> str:
    import json

    return json.dumps(obj, indent=2)


# ---------------------------------------------------------------------------
# data-testid contract - mirrors web/src/testids.ts exactly
# ---------------------------------------------------------------------------

LOGIN_EMAIL = "login-email"
LOGIN_PASSWORD = "login-password"
LOGIN_SUBMIT = "login-submit"
LOGIN_ERROR = "login-error"

NAV_DASHBOARD = "nav-dashboard"
NAV_APPLY = "nav-apply"
NAV_MYLEAVES = "nav-myleaves"
NAV_APPROVALS = "nav-approvals"
NAV_LOGOUT = "nav-logout"
NAV_USER_NAME = "nav-user-name"

APPLY_TYPE = "apply-type"
APPLY_START = "apply-start"
APPLY_END = "apply-end"
APPLY_HALFDAY = "apply-halfday"
APPLY_REASON = "apply-reason"
APPLY_SUBMIT = "apply-submit"
APPLY_ERROR = "apply-error"
APPLY_SUCCESS = "apply-success"

CANCEL_CONFIRM = "cancel-confirm"
CANCEL_DIALOG = "cancel-dialog"
CANCEL_SUCCESS = "cancel-success"
CANCEL_ERROR = "cancel-error"

HOLIDAY_LIST = "holiday-list"


def leave_row(request_id: int) -> str:
    return f"leave-row-{request_id}"


def leave_status(request_id: int) -> str:
    return f"leave-status-{request_id}"


def leave_cancel(request_id: int) -> str:
    return f"leave-cancel-{request_id}"


def balance_row(code: str) -> str:
    return f"balance-row-{code}"


def balance_available(code: str) -> str:
    return f"balance-available-{code}"


def approval_row(request_id: int) -> str:
    return f"approval-row-{request_id}"


def approval_approve(request_id: int) -> str:
    return f"approval-approve-{request_id}"


def approval_reject(request_id: int) -> str:
    return f"approval-reject-{request_id}"


def approval_note(request_id: int) -> str:
    return f"approval-note-{request_id}"


APPROVAL_SUCCESS = "approval-success"
APPROVAL_ERROR = "approval-error"


PAGE_PATHS = {
    "dashboard": "/dashboard",
    "apply_leave": "/apply",
    "my_leaves": "/my-leaves",
    "approvals": "/approvals",
}

NAV_TESTIDS = {
    "dashboard": NAV_DASHBOARD,
    "apply_leave": NAV_APPLY,
    "my_leaves": NAV_MYLEAVES,
    "approvals": NAV_APPROVALS,
}


# ---------------------------------------------------------------------------
# The tool verbs. Each drives the real page and returns compact JSON.
#
# Nine are available to everyone; read_pending_approvals and decide_leave back
# the three manager-only tools, which prompt.py hands out by role.
# ---------------------------------------------------------------------------
class ToolError(Exception):
    """Raised for a tool-usage problem (bad args, element not found) -
    distinct from a *business rule* rejection, which comes back as ok=False
    JSON so the model can reason about it instead of crashing the loop.
    """


async def goto_page(page: Page, target: str) -> Dict[str, Any]:
    if target not in PAGE_PATHS:
        raise ToolError(f"Unknown page '{target}'. Valid: {list(PAGE_PATHS)}")
    nav_testid = NAV_TESTIDS[target]
    link = page.get_by_test_id(nav_testid)
    if await link.count() > 0:
        await link.click()
    else:
        await page.goto(f"{_origin(page)}{PAGE_PATHS[target]}")
    await page.wait_for_url(f"**{PAGE_PATHS[target]}", timeout=10_000)
    # wait_for_url only confirms the client-side route changed, not that the
    # page's own data fetch (e.g. GET /api/leaves) has finished - every
    # read_* tool queries the DOM immediately after this returns, and could
    # legitimately see zero rows while that fetch is still in flight
    # (confirmed live: read_leave_requests returned [] once, then 16 items
    # on an identical retry). networkidle catches the fetch actually
    # settling; confirmed live against this Vite dev server that its HMR
    # websocket does not block it (resolved in <1s), so this stays cheap.
    # Not a hard failure if it doesn't settle in time - that's exactly the
    # no-wait behavior this replaces, so falling through is no worse.
    try:
        await page.wait_for_load_state("networkidle", timeout=5_000)
    except Exception:
        pass
    return {"ok": True, "page": target}


async def read_balances(page: Page) -> List[Dict[str, Any]]:
    await _ensure_on(page, "dashboard", fresh=True)
    rows = []
    cards = page.locator("[data-testid^='balance-row-']")
    count = await cards.count()
    for i in range(count):
        card = cards.nth(i)
        testid = await card.get_attribute("data-testid")
        code = testid.replace("balance-row-", "")
        name = (await card.locator(".balance-name").inner_text()).strip()
        available_text = (await card.locator(f"[data-testid='balance-available-{code}']").inner_text()).strip()
        detail = card.locator(".balance-detail")
        detail_text = (await detail.inner_text()).strip() if await detail.count() > 0 else None
        rows.append(
            {
                "code": code,
                "name": name,
                "available": available_text,
                "detail": detail_text,
            }
        )
    return rows


async def read_leave_requests(page: Page, status: Optional[str] = None) -> List[Dict[str, Any]]:
    await _ensure_on(page, "my_leaves", fresh=True)
    rows = []
    trs = page.locator("[data-testid^='leave-row-']")
    count = await trs.count()
    for i in range(count):
        tr = trs.nth(i)
        testid = await tr.get_attribute("data-testid")
        req_id = int(testid.replace("leave-row-", ""))
        cells = tr.locator("td")
        cell_texts = [
            (await cells.nth(j).inner_text()).strip() for j in range(await cells.count())
        ]
        # id, type, dates, days, reason, status, [action]
        row_status = (
            await tr.locator(f"[data-testid='leave-status-{req_id}']").inner_text()
        ).strip()
        if status and row_status != status:
            continue
        # Read the machine-readable ISO dates from data attributes rather than
        # parsing the displayed text: the page shows "10 - 12 August 2026" for
        # humans, and changing that formatting must never break the tools or
        # give the model an ambiguous date to reason about.
        rows.append(
            {
                "id": req_id,
                "type": cell_texts[1] if len(cell_texts) > 1 else None,
                "start_date": await tr.get_attribute("data-start"),
                "end_date": await tr.get_attribute("data-end"),
                "dates": cell_texts[2] if len(cell_texts) > 2 else None,
                "days": cell_texts[3] if len(cell_texts) > 3 else None,
                "reason": cell_texts[4] if len(cell_texts) > 4 else None,
                "status": row_status,
            }
        )
    return rows


async def read_holidays(page: Page) -> List[Dict[str, str]]:
    # Holidays aren't surfaced in the SPA UI in this prototype; read via the
    # already-authenticated API session instead of adding a page nobody asked for.
    resp = await page.request.get(f"{_api_origin(page)}/api/holidays")
    if not resp.ok:
        raise ToolError(f"Could not read holidays (HTTP {resp.status}).")
    return await resp.json()


async def validate_leave(
    page: Page,
    leave_type: str,
    start: str,
    end: str,
    half_day: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Dry-run the request against the server's real rules, writing nothing.

    Used before the confirmation gate so the human is never asked to approve
    something that cannot succeed. Goes through the already-authenticated
    session, same as read_holidays.
    """
    resp = await page.request.post(
        f"{_api_origin(page)}/api/leaves/validate",
        data={
            "leave_type": leave_type.upper(),
            "start_date": start,
            "end_date": end,
            "half_day": half_day,
            "reason": reason,
        },
    )
    if not resp.ok:
        raise ToolError(f"Could not validate the request (HTTP {resp.status}).")
    return await resp.json()


async def apply_leave(
    page: Page,
    leave_type: str,
    start: str,
    end: str,
    half_day: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    await _ensure_on(page, "apply_leave")

    await page.get_by_test_id(APPLY_TYPE).select_option(value=leave_type.upper())
    await page.get_by_test_id(APPLY_START).fill(start)
    await page.get_by_test_id(APPLY_END).fill(end)

    halfday_box = page.get_by_test_id(APPLY_HALFDAY)
    if await halfday_box.count() > 0:
        checked = await halfday_box.is_checked()
        if checked != bool(half_day):
            await halfday_box.click()

    if reason:
        await page.get_by_test_id(APPLY_REASON).fill(reason)

    await page.get_by_test_id(APPLY_SUBMIT).click()

    success = page.get_by_test_id(APPLY_SUCCESS)
    error = page.get_by_test_id(APPLY_ERROR)
    try:
        await success.or_(error).wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError("Apply form did not respond (no success or error banner appeared).")

    if await error.count() > 0 and await error.is_visible():
        text = (await error.inner_text()).strip()
        return {"ok": False, "errors": [line for line in text.split("\n") if line]}

    text = (await success.inner_text()).strip()
    request_id = _extract_request_id(text)
    return {"ok": True, "request_id": request_id, "message": text}


async def cancel_leave(page: Page, request_id: int) -> Dict[str, Any]:
    await _ensure_on(page, "my_leaves", fresh=True)
    cancel_btn = page.get_by_test_id(leave_cancel(request_id))
    if await cancel_btn.count() == 0:
        raise ToolError(f"No cancel button for request #{request_id} (already resolved, or wrong id).")
    await cancel_btn.click()

    dialog = page.get_by_test_id(CANCEL_DIALOG)
    await dialog.wait_for(state="visible", timeout=5_000)
    await page.get_by_test_id(CANCEL_CONFIRM).click()

    success = page.get_by_test_id(CANCEL_SUCCESS)
    error = page.get_by_test_id(CANCEL_ERROR)
    try:
        await success.or_(error).wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError("Cancel action did not respond (no success or error banner appeared).")

    if await error.count() > 0 and await error.is_visible():
        return {"ok": False, "error": (await error.inner_text()).strip()}

    return {"ok": True, "status": "cancelled", "message": (await success.inner_text()).strip()}


async def read_pending_approvals(page: Page) -> List[Dict[str, Any]]:
    """Read the manager's queue of requests awaiting a decision.

    Same shape as read_leave_requests, plus the employee the request belongs
    to - a manager deciding someone else's leave needs to know whose it is.
    Only managers can reach this page at all; the nav link is not rendered for
    anyone else and the API refuses the call.
    """
    await _ensure_on(page, "approvals", fresh=True)
    rows = []
    trs = page.locator("[data-testid^='approval-row-']")
    count = await trs.count()
    for i in range(count):
        tr = trs.nth(i)
        testid = await tr.get_attribute("data-testid")
        req_id = int(testid.replace("approval-row-", ""))
        cells = tr.locator("td")
        cell_texts = [
            (await cells.nth(j).inner_text()).strip() for j in range(await cells.count())
        ]
        # id, employee, type, dates, days, reason, note, [actions]
        rows.append(
            {
                "id": req_id,
                "employee": cell_texts[1] if len(cell_texts) > 1 else None,
                "type": cell_texts[2] if len(cell_texts) > 2 else None,
                "start_date": await tr.get_attribute("data-start"),
                "end_date": await tr.get_attribute("data-end"),
                "dates": cell_texts[3] if len(cell_texts) > 3 else None,
                "days": cell_texts[4] if len(cell_texts) > 4 else None,
                "reason": cell_texts[5] if len(cell_texts) > 5 else None,
            }
        )
    return rows


async def decide_leave(
    page: Page, request_id: int, approve: bool, note: Optional[str] = None
) -> Dict[str, Any]:
    """Approve or reject a pending request through the real approvals page.

    The note goes into the row's own input before the button is clicked, so
    the decision and its note are submitted by the page exactly as they would
    be for a human manager - this stays on the UI rather than shortcutting to
    the API, which is the whole point of the browser agent.
    """
    await _ensure_on(page, "approvals")  # not fresh: a decision acts on the queue the
    # manager was actually shown, which is what the confirmation was built
    # from. Reloading under them would also defeat BUG-016's guarantee that
    # an API rejection reaches the manager as a banner rather than a silent
    # no-op - the row vanishing before the click is not the same as being
    # told why it failed.

    testid = approval_approve(request_id) if approve else approval_reject(request_id)
    button = page.get_by_test_id(testid)
    if await button.count() == 0:
        raise ToolError(
            f"No {'approve' if approve else 'reject'} button for request #{request_id}. "
            "It is not in your pending queue - it may already be decided, or it may "
            "belong to someone who does not report to you."
        )

    if note:
        note_box = page.get_by_test_id(approval_note(request_id))
        if await note_box.count() > 0:
            await note_box.fill(note)

    await button.click()

    success = page.get_by_test_id(APPROVAL_SUCCESS)
    error = page.get_by_test_id(APPROVAL_ERROR)
    try:
        await success.or_(error).wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError(
            "Approvals page did not respond (no success or error banner appeared)."
        )

    if await error.count() > 0 and await error.is_visible():
        return {"ok": False, "error": (await error.inner_text()).strip()}

    return {
        "ok": True,
        "status": "approved" if approve else "rejected",
        "request_id": request_id,
        "message": (await success.inner_text()).strip(),
    }


async def screenshot(page: Page, path: str) -> Dict[str, Any]:
    await page.screenshot(path=path)
    return {"ok": True, "path": path}


def _extract_request_id(message: str) -> Optional[int]:
    import re

    m = re.search(r"#(\d+)", message)
    return int(m.group(1)) if m else None


# What each page's rows look like once rendered. Used to tell "this list is
# genuinely empty" apart from "this list has not painted yet".
PAGE_ROW_MARKERS = {
    "my_leaves": "[data-testid^='leave-row-']",
    "approvals": "[data-testid^='approval-row-']",
    "dashboard": "[data-testid^='balance-row-']",
}


async def _settle_rows(page: Page, selector: str, timeout_ms: int = 8_000) -> int:
    """Wait until a list stops growing, then report how many rows it has.

    `networkidle` only says the network went quiet; React still has to render
    what arrived, and that lands after the fact - measurably so once a list
    runs to a few hundred rows. Reading during that gap returns a short list,
    which is indistinguishable from a genuinely short one.

    Polling until the count repeats covers both cases without a fixed sleep:
    an empty list reads 0 twice and returns at once, a long one settles as
    soon as rendering catches up.
    """
    locator = page.locator(selector)
    previous = -1
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        count = await locator.count()
        if count == previous:
            return count
        previous = count
        await page.wait_for_timeout(150)
    return await locator.count()


async def _ensure_on(page: Page, page_key: str, fresh: bool = False) -> None:
    """Land on `page_key`, optionally forcing its data to be re-fetched.

    `fresh=True` matters whenever the caller needs to see a row written since
    this page last rendered. Navigating is a no-op when the SPA is already on
    the path, so the rendered list - and its cached query - can be older than
    the database. Confirmed live twice: a request created moments earlier was
    missing from the list, so cancelling it failed with "No cancel button for
    request #270 (already resolved, or wrong id)" - which reads like a product
    bug about that request's state rather than the stale page it actually was;
    and a fixture reading the same list booked leave straight over an existing
    request it had failed to see (#301).

    This is the staleness ncal/browser.py hits with Nextcloud's Vue router,
    here in the LMS SPA, and it needs the same hard reload - plus a wait for
    the rows to paint, because reloading on its own just moves the race.
    """
    path = PAGE_PATHS[page_key]
    if path not in page.url:
        await goto_page(page, page_key)
    elif fresh:
        await page.reload(wait_until="networkidle")

    if fresh and page_key in PAGE_ROW_MARKERS:
        await _settle_rows(page, PAGE_ROW_MARKERS[page_key])


def _origin(page: Page) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(page.url)
    return f"{parts.scheme}://{parts.netloc}"


def _api_origin(page: Page) -> str:
    # The web app runs on :5173, the API on :8010 in this prototype.
    return _origin(page).replace("5173", "8010")
