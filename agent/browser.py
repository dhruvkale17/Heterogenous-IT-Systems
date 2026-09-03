"""Headed Chromium session and the human-in-the-loop auth handshake.

The agent never types into the login form. It opens a real, visible browser
window, navigates to /login, and then waits - the human types their own
credentials. Once the app clearly shows a logged-in state (the dashboard nav
renders), the session's storage_state is persisted so a later run can skip
straight past this step.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from .events import AUTH_OK, AWAITING_AUTH, EventEmitter

# Where the LMS lives. Read from configuration, not from the page - see
# `_lms_origin` for why that distinction is load-bearing. Same env var
# `agent/server.py` builds AgentBrowser from, so the two cannot disagree.
LMS_WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173").rstrip("/")

# The requests that still stand. Same pair cancel_leave treats as cancellable,
# deliberately: "which of my leaves are live?" and "which could I cancel?" are
# the same question asked two ways.
ACTIVE_LEAVE_STATUSES = ("pending", "approved")


class AuthTimeoutError(Exception):
    pass


class AgentBrowser:
    """Owns the Playwright process, browser, context and page for one run."""

    def __init__(self, web_base_url: str, storage_state_path: Path, headless: bool = True):
        self.web_base_url = web_base_url.rstrip("/")
        self.storage_state_path = storage_state_path
        self.headless = headless
        self._playwright: Optional[Playwright] = None
        self._browser = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

    async def start(self) -> None:
        self._playwright = await async_playwright().start()
        await self._launch()

    async def relaunch(self, headless: bool) -> None:
        """Swap between a visible window and none, carrying the session over.

        A window is only needed while a human is typing their password. Once
        they have, the session lives in cookies and localStorage, so it can be
        handed to a fresh browser that draws nothing - verified live: a
        Nextcloud session established headed still reports `OC.currentUser` and
        opens the event editor after the headed browser has been closed.

        Playwright cannot toggle headlessness on a running browser, so this
        exports the state, closes everything below the Playwright process, and
        launches again seeded from it. Callers must do this BEFORE the MCP
        servers bind, because they capture `page` and would keep pointing at
        the browser that just went away.
        """
        if headless == self.headless and self._browser is not None:
            return
        await self.save_state()
        await self._close_browser()
        self.headless = headless
        await self._launch()

    async def _launch(self) -> None:
        # Headed: the whole point is that the human can see and use this window.
        # Size is configurable because this window sits on the user's screen for
        # the whole run, beside the console they are reading. 1280x900 filled
        # most of a laptop display; 960x720 is enough for the LMS and for
        # Nextcloud's calendar grid while leaving the console visible.
        # 1100, not less: Nextcloud Calendar collapses its "Create new event"
        # button below a 1024px viewport - it stays in the DOM but stops being
        # exposed as a button with that accessible name, so get_by_role waits
        # the full timeout and dies (confirmed live: 1024 works, 1000 does
        # not). A 960px window shrank to fit the user's screen turned every
        # calendar write into "Timeout 15000ms exceeded waiting for
        # get_by_role(\"Create new event\")" with no hint as to why. The margin
        # above 1024 is deliberate - sitting exactly on a breakpoint is how
        # this comes back.
        width = int(os.getenv("BROWSER_WINDOW_WIDTH", "1100"))
        height = int(os.getenv("BROWSER_WINDOW_HEIGHT", "720"))
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless, args=[f"--window-size={width},{height}"]
        )
        # Seeded with storage_state rather than add_cookies: localStorage is
        # part of a Nextcloud session too, and add_cookies restores only half
        # of it. This is also what makes the headed -> headless handoff work.
        self.context = await self._browser.new_context(
            viewport={"width": width, "height": height},
            storage_state=str(self.storage_state_path)
            if self.storage_state_path.exists()
            else None,
        )
        self.page = await self.context.new_page()

    async def save_state(self) -> None:
        """Persist cookies and localStorage for the next launch or the next run."""
        if self.context is None:
            return
        try:
            storage = await self.context.storage_state()
        except Exception:
            return
        self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage_state_path.write_text(_json_dump(storage))

    async def _close_browser(self) -> None:
        if self.context:
            await self.context.close()
        if self._browser:
            await self._browser.close()
        self.context = self._browser = self.page = None

    async def probe_signed_in(self) -> Optional[dict]:
        """Who is signed in, or None - without prompting anyone.

        The half of `ensure_authenticated` that needs no human, so a caller can
        find out whether a window is required before opening one.
        """
        try:
            await self.page.goto(f"{self.web_base_url}/dashboard")
        except Exception:
            return None
        return await self._read_signed_in_user(timeout_ms=8_000)

    async def stop(self) -> None:
        await self._close_browser()
        if self._playwright:
            await self._playwright.stop()

    async def ensure_authenticated(
        self,
        emitter: EventEmitter,
        force: bool = False,
        timeout_seconds: int = 180,
    ) -> dict:
        """Get a logged-in session, prompting the human if needed.

        Returns the authenticated user's info ({email, full_name, role}).

        Authentication is detected only from the rendered application shell.
        The SPA may call its own backend while loading, exactly as it does for
        a human, but the automation never probes an identity endpoint itself.
        """
        if force and self.storage_state_path.exists():
            self.storage_state_path.unlink()
        if force:
            await self.context.clear_cookies()

        if not force:
            # The context was already seeded from storage_state at launch.
            me = await self.probe_signed_in()
            if me is not None:
                return me
            # Saved session no longer works - fall through to a fresh login.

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
            me = await self._read_signed_in_user(timeout_ms=250)
            if me is not None:
                await self.save_state()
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

    async def _read_signed_in_user(self, timeout_ms: int) -> Optional[dict]:
        """Read the signed-in identity from visible text in the app header."""
        name = self.page.get_by_test_id(NAV_USER_NAME)
        try:
            await name.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            return None

        email = self.page.get_by_test_id(NAV_USER_EMAIL)
        role = self.page.get_by_test_id(NAV_USER_ROLE)
        try:
            values = {
                "full_name": (await name.inner_text()).strip(),
                "email": (await email.inner_text()).strip(),
                "role": (await role.inner_text()).strip().lower(),
            }
        except Exception:
            return None
        return values if all(values.values()) else None


# Kept although nothing calls it any more: the context is now seeded with the
# whole storage_state at launch, which restores localStorage as well as
# cookies. Left here because it documents the shape of the file.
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
NAV_USER_EMAIL = "nav-user-email"
NAV_USER_ROLE = "nav-user-role"

APPLY_TYPE = "apply-type"
APPLY_START = "apply-start"
APPLY_END = "apply-end"
APPLY_HALFDAY = "apply-halfday"
APPLY_REASON = "apply-reason"
APPLY_VALIDATE = "apply-validate"
APPLY_VALIDATION_RESULT = "apply-validation-result"
APPLY_VALIDATION_DAYS = "apply-validation-days"
APPLY_VALIDATION_ERROR = "apply-validation-error"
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


# Mirrors web/src/testids.ts. The page's own status control, driven rather than
# bypassed: the rendered list is what is being read (§5.3).
APPROVAL_STATUS_FILTER = "approval-status-filter"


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
# Nine are available to everyone; read_team_leave_requests and decide_leave back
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
        await page.goto(f"{_lms_origin(page)}{PAGE_PATHS[target]}")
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
        # "active" is not a status the LMS stores - it is the pair that still
        # stands, which is exactly the set cancel_leave will act on. The user
        # asking to see "my applied leaves" means these; cancelled and rejected
        # ones are history and answering with them buries what they asked for.
        if status == "active":
            if row_status not in ACTIVE_LEAVE_STATUSES:
                continue
        elif status and row_status != status:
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
    """Read the holiday table rendered on the dashboard."""
    await _ensure_on(page, "dashboard", fresh=True)
    table = page.get_by_test_id(HOLIDAY_LIST)
    try:
        await table.wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError("The public-holiday table did not render on the dashboard.")

    rows = table.locator("tbody tr[data-testid^='holiday-row-']")
    loaded = table.locator(
        "tbody tr[data-testid^='holiday-row-'], tbody tr[data-testid='holiday-empty']"
    ).first
    try:
        await loaded.wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError("The public-holiday table stayed in its loading state.")
    await _settle_rows(page, "[data-testid^='holiday-row-']")
    holidays = []
    for index in range(await rows.count()):
        cells = rows.nth(index).locator("td")
        if await cells.count() < 2:
            continue
        holidays.append(
            {
                "day": (await cells.nth(0).inner_text()).strip(),
                "name": (await cells.nth(1).inner_text()).strip(),
            }
        )
    return holidays


async def _fill_leave_form(
    page: Page,
    leave_type: str,
    start: str,
    end: str,
    half_day: bool,
    reason: Optional[str],
) -> bool:
    """Fill the visible form and report whether half-day is available."""
    await _ensure_on(page, "apply_leave")
    await page.get_by_test_id(APPLY_TYPE).select_option(value=leave_type.upper())
    # Let React render type-dependent controls such as the half-day checkbox.
    await page.wait_for_timeout(50)
    await page.get_by_test_id(APPLY_START).fill(start)
    await page.get_by_test_id(APPLY_END).fill(end)

    halfday_box = page.get_by_test_id(APPLY_HALFDAY)
    halfday_available = await halfday_box.count() > 0
    if halfday_available:
        checked = await halfday_box.is_checked()
        if checked != bool(half_day):
            await halfday_box.click()

    # Always fill this field, including with an empty string. Otherwise a
    # previous check can leak its reason into the next request.
    await page.get_by_test_id(APPLY_REASON).fill(reason or "")
    return halfday_available


async def validate_leave(
    page: Page,
    leave_type: str,
    start: str,
    end: str,
    half_day: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Fill the form, click its visible check action, and read the result."""
    halfday_available = await _fill_leave_form(
        page, leave_type, start, end, half_day, reason
    )
    if half_day and not halfday_available:
        return {
            "ok": False,
            "errors": [
                {
                    "code": "HALF_DAY_UNAVAILABLE_IN_UI",
                    "field": "half_day",
                    "message": (
                        "The selected leave type does not offer a half-day option "
                        "in the application form."
                    ),
                    "context": {},
                }
            ],
            "days": 0,
        }

    # Field changes clear any prior result. Wait for React to commit that
    # state so a fast check can never accidentally read an older banner.
    result = page.get_by_test_id(APPLY_VALIDATION_RESULT)
    await page.wait_for_timeout(50)
    if await result.count() and await result.is_visible():
        raise ToolError("The leave form kept a stale validation result after its fields changed.")

    await page.get_by_test_id(APPLY_VALIDATE).click()
    try:
        await result.wait_for(state="visible", timeout=8_000)
    except Exception:
        raise ToolError("The leave form did not show a validation result.")

    ok = (await result.get_attribute("data-validation-ok")) == "true"
    if ok:
        shown = (await page.get_by_test_id(APPLY_VALIDATION_DAYS).inner_text()).strip()
        try:
            days = float(shown)
        except ValueError:
            raise ToolError(f"The validation result showed an unreadable day count: {shown!r}.")
        return {"ok": True, "errors": [], "days": days}

    import json

    errors = []
    rendered = page.get_by_test_id(APPLY_VALIDATION_ERROR)
    for index in range(await rendered.count()):
        item = rendered.nth(index)
        raw_context = await item.get_attribute("data-error-context") or "{}"
        try:
            context = json.loads(raw_context)
        except json.JSONDecodeError:
            context = {}
        errors.append(
            {
                "code": await item.get_attribute("data-error-code") or "UI_VALIDATION",
                "field": await item.get_attribute("data-error-field") or "",
                "message": (await item.inner_text()).strip(),
                "context": context,
            }
        )
    if not errors:
        raise ToolError("The form said the request was invalid but showed no reason.")
    return {"ok": False, "errors": errors, "days": 0}


async def apply_leave(
    page: Page,
    leave_type: str,
    start: str,
    end: str,
    half_day: bool = False,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    halfday_available = await _fill_leave_form(
        page, leave_type, start, end, half_day, reason
    )
    if half_day and not halfday_available:
        return {
            "ok": False,
            "errors": [
                "The selected leave type does not offer a half-day option in the application form."
            ],
        }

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


async def read_team_leave_requests(
    page: Page, status: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Read a manager's reports' leave requests, filtered by status.

    Same shape as read_leave_requests, plus the employee the request belongs
    to - a manager deciding someone else's leave needs to know whose it is.
    Only managers can reach this page at all; the nav link is not rendered for
    anyone else and the API refuses the call.

    Defaults to `pending`, which is the decision queue and the reason a manager
    comes here. It used to be the only thing this could return, at every layer:
    a manager could act on a request but never look back at one, and "show me
    the leave my team submitted" had no answer anywhere in the system.

    The filter is driven through the page's own control rather than requested
    out of band, because the rendered list is the thing being read - asking the
    API directly would report rows the manager cannot see on screen.
    """
    await _ensure_on(page, "approvals", fresh=True)

    wanted = (status or "pending").strip().lower()
    select = page.get_by_test_id(APPROVAL_STATUS_FILTER)
    if await select.count() and (await select.input_value()) != wanted:
        await select.select_option(wanted)
        # The list is refetched on change; wait for the new rows rather than
        # reading whatever the previous filter left on screen.
        await page.wait_for_load_state("networkidle")
        await _settle_rows(page, "[data-testid^='approval-row-']")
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
        # id, employee, type, dates, days, reason, status, note, [actions]
        rows.append(
            {
                "id": req_id,
                "employee": cell_texts[1] if len(cell_texts) > 1 else None,
                "status": cell_texts[6] if len(cell_texts) > 6 else None,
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
    # Origin as well as path. Nextcloud serves `/apps/dashboard`, and this
    # window is shared with it - a bare `path in page.url` test reads that as
    # "already on the LMS dashboard" and leaves every read below pointed at
    # the wrong application. Same root cause as `_lms_origin`.
    if not page.url.startswith(_lms_origin(page)) or path not in page.url:
        await goto_page(page, page_key)
    elif fresh:
        await page.reload(wait_until="networkidle")

    if fresh and page_key in PAGE_ROW_MARKERS:
        await _settle_rows(page, PAGE_ROW_MARKERS[page_key])


def _lms_origin(page: Page) -> str:
    """The LMS's own origin - remembered, never inferred from `page.url`.

    This used to read the origin off whatever the page was currently showing,
    which is correct exactly while the browser is on the LMS. It is not: this
    one headed window is shared with Nextcloud Calendar (ADR-004), so any
    calendar tool leaves it on Nextcloud's origin. Every LMS navigation after
    that built its URL from Nextcloud's host and landed on a 404 that renders
    as an empty page - so `read_leave_requests` returned nothing and reported
    it as fact, which is the failure this codebase least tolerates.

    Confirmed live once approved leave started writing a calendar event of its
    own (ARCHITECTURE.md §6.5), which made the calendar a normal step in an
    LMS task rather than a rare one: seven tests failed with the page sitting
    at `http://localhost:8080/my-leaves` - the LMS's path on Nextcloud's host.

    `page` is still taken so callers read naturally and so this stays the one
    place to change if a run ever drives two LMS instances.
    """
    return LMS_WEB_URL
