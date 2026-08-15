"""Persistent Chromium session driving a local, self-hosted Nextcloud
Calendar instance.

Same shape as the abandoned gcal/browser.py, minus the reason that attempt
failed: Nextcloud is our own local Docker container, so there's no
third-party anti-automation login wall to hit. Playwright's bundled
Chromium is fine here - no need for a real Chrome install.

Auth is still human-in-the-loop by design, even though this particular
instance's admin password is a throwaway dev credential we generated
ourselves: the point is to keep this code safe to point at someone's real
self-hosted Nextcloud too, where the password would be real. This code
never fills in a password field - it opens a real, visible browser window
and waits for a human to sign in.

Selector strategy, confirmed live against a real Nextcloud Calendar
session (app version 6.5.3):

- Event entries render as `<a class="fc-event">` (FullCalendar's own stable
  class, unrelated to Nextcloud's UI version) with `.fc-event-time` /
  `.fc-event-title` children. Not ARIA role="link" - that only holds when
  events are sparse; a busy day collapses them into unlabelled plain <div>s
  with no accessible role at all, confirmed live.
- "Create new event" opens a "Simple event editor" popover directly - no
  dropdown menu step, unlike Google Calendar. Title, location and
  description are plain text inputs `.fill()` works on normally.
- The date fields (`input[placeholder="Select date"]`) are also plain
  text inputs `.fill()` works on directly, format "Aug 13, 2026" (no
  leading zero on day).
- The time fields are NOT plain text inputs, despite looking like one.
  They open a spinner-style picker (`@vuepic/vue-datepicker`) that ignores
  typed text entirely. The only reliable way to set a time is: click the
  time input, click its "Open hours overlay" button, click the grid cell
  for the target hour (24h, "00".."23"), click "Open minutes overlay",
  click the grid cell for the target minute - and the minute grid only
  offers 5-minute steps ("00","05",...,"55"), so arbitrary minutes get
  rounded to the nearest 5.
"""

from __future__ import annotations

from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright


class ToolError(Exception):
    """A tool-usage problem (missing element, navigation timeout) - distinct
    from a business-rule rejection, which comes back as {"ok": False} JSON
    so the caller can reason about it."""


def _format_date(d: date_cls) -> str:
    """date -> the datepicker's display format, e.g. "Aug 13, 2026"."""
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _round_to_5(minute: int) -> int:
    return min(55, max(0, round(minute / 5) * 5))


def _expected_time_str(hour: int, minute: int) -> str:
    """24h hour/minute -> the time picker's display format, e.g. "2:05 PM"."""
    period = "AM" if hour < 12 else "PM"
    hour12 = hour % 12 or 12
    return f"{hour12}:{minute:02d} {period}"


class NextcloudBrowser:
    """Owns one persistent Playwright/Chromium profile for the life of the
    MCP server process. Lazily started on first use, reused across every
    subsequent tool call.

    Two lifecycles:
    - Standalone (`NextcloudBrowser(base_url, profile_dir)` + `start()`):
      launches and owns its own browser/profile - the MCP server's use.
    - Borrowed (`from_existing_page`): wraps a page some other owner (the
      LMS browser agent) already opened and is responsible for closing.
      Used when SSO means one authenticated browser session already covers
      both apps, so a second browser/profile would be redundant. `stop()`
      is a no-op here - the real owner's lifecycle is untouched.
    """

    def __init__(self, base_url: str, profile_dir: Optional[Path] = None):
        self.base_url = base_url.rstrip("/")
        self.profile_dir = profile_dir
        self._playwright: Optional[Playwright] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self._owns_browser = True

    @classmethod
    def from_existing_page(cls, page: Page, base_url: str) -> "NextcloudBrowser":
        """Wrap an already-open page instead of launching a new browser.

        `list_events`/`create_event` and their helpers only ever touch
        `self.page`/`self.base_url`, so nothing else about them changes.
        """
        instance = cls(base_url)
        instance.page = page
        instance._owns_browser = False
        return instance

    async def start(self) -> None:
        if self.profile_dir is None:
            raise ToolError("start() needs a profile_dir - use from_existing_page() to wrap an existing page instead")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        self.context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=False,
            viewport={"width": 1280, "height": 900},
        )
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()

    async def stop(self) -> None:
        if not self._owns_browser:
            return
        if self.context:
            await self.context.close()
        if self._playwright:
            await self._playwright.stop()

    async def is_signed_in(self) -> bool:
        """Quick, non-blocking probe - does the page land on an authenticated
        Nextcloud view, or get redirected to /login?"""
        try:
            await self.page.goto(f"{self.base_url}/apps/calendar", wait_until="domcontentloaded")
        except Exception:
            return False
        return "/login" not in self.page.url

    async def _read_visible_events(self) -> List[Dict[str, Any]]:
        """Read event entries out of whatever calendar grid view is
        currently loaded.

        Not ARIA role="link": that only holds when events are sparse.
        Confirmed live - once several events land in the same slot (dense
        day), Nextcloud/FullCalendar renders them as plain unlabelled <div>s
        with no accessible role at all, though the underlying <a> is still
        there. `.fc-event` is FullCalendar's own stable class, present
        regardless of density, with `.fc-event-time` / `.fc-event-title`
        holding the two pieces directly - more reliable than parsing
        rendered text into lines."""
        events_locator = self.page.locator("a.fc-event")
        try:
            count = await events_locator.count()
        except Exception as exc:
            raise ToolError(f"Could not read the calendar grid: {exc}")

        events: List[Dict[str, Any]] = []
        for i in range(count):
            entry = events_locator.nth(i)
            try:
                time_range = (await entry.locator(".fc-event-time").inner_text()).strip()
                title = (await entry.locator(".fc-event-title").inner_text()).strip()
            except Exception:
                continue
            if not title:
                continue
            events.append({"title": title, "time": time_range})
        return events

    async def list_events(self, range: str = "today") -> List[Dict[str, Any]]:
        """Read the calendar view for `range` ("today" | "tomorrow" | "this_week")."""
        today = date_cls.today()
        if range == "today":
            view, target = "timeGridDay", today
        elif range == "tomorrow":
            view, target = "timeGridDay", today + timedelta(days=1)
        elif range == "this_week":
            view, target = "timeGridWeek", today
        else:
            raise ToolError(f"Unknown range '{range}' (expected today/tomorrow/this_week)")

        try:
            await self.page.goto(
                f"{self.base_url}/apps/calendar/{view}/{target.isoformat()}",
                wait_until="domcontentloaded",
            )
            # Nextcloud's Vue Router doesn't refetch when the target URL
            # matches the page's current URL (e.g. calling list_events twice
            # in a row, or right after create_event leaves the page on this
            # same view/date) - confirmed live: a just-created event was
            # invisible here even though its CalDAV PUT had already
            # succeeded (201), because the in-memory event list was never
            # invalidated. A hard reload forces a real refetch every time.
            # "domcontentloaded" alone isn't enough either - the event data
            # itself loads asynchronously after that fires (confirmed live:
            # still empty right after), so wait for the network to actually
            # go quiet.
            await self.page.reload(wait_until="networkidle")
        except Exception as exc:
            raise ToolError(f"Could not open the calendar view: {exc}")

        return await self._read_visible_events()

    async def _set_time(self, time_input, hour: int, minute: int) -> None:
        """Fill one of the masked time pickers via its hour/minute overlay
        grids - typing into the field directly does nothing (see module
        docstring). Small settling waits between steps: this picker animates
        open/closed with a CSS transition, and clicking through it faster
        than that lands on an element mid-transition (confirmed live - a
        `dp__overlay_cell ... subtree intercepts pointer events` failure).

        Verifies the resulting field value and retries once: confirmed live
        that this picker occasionally ends up at 12:00 AM instead of the
        selected time with no error raised anywhere in the process - a
        silent wrong-value failure, not a crash, so it has to be checked
        for explicitly rather than trusted."""
        minute = _round_to_5(minute)
        expected = _expected_time_str(hour, minute)

        for attempt in range(2):
            await time_input.click()
            await self.page.wait_for_timeout(300)

            hours_overlay_btn = self.page.get_by_role("button", name="Open hours overlay")
            await hours_overlay_btn.click()
            await self.page.wait_for_timeout(300)
            hours_overlay = self.page.get_by_role("dialog", name="hours overlay")
            hour_cell = hours_overlay.get_by_role("gridcell").get_by_text(f"{hour:02d}", exact=True)
            try:
                await hour_cell.click(timeout=5_000)
            except Exception:
                raise ToolError(f"Could not select hour {hour:02d} in the time picker")
            await self.page.wait_for_timeout(300)

            minutes_overlay_btn = self.page.get_by_role("button", name="Open minutes overlay")
            await minutes_overlay_btn.click()
            await self.page.wait_for_timeout(300)
            minutes_overlay = self.page.get_by_role("dialog", name="minutes overlay")
            minute_cell = minutes_overlay.get_by_role("gridcell").get_by_text(f"{minute:02d}", exact=True)
            try:
                await minute_cell.click(timeout=5_000)
            except Exception:
                raise ToolError(f"Could not select minute {minute:02d} in the time picker")
            await self.page.wait_for_timeout(300)

            actual = await time_input.input_value()
            # The field renders a narrow no-break space (U+202F) before
            # AM/PM, not a plain space - normalize before comparing.
            if actual.replace(" ", " ") == expected:
                return
        raise ToolError(f"Time picker shows {actual!r} after selecting {expected!r} (gave up after retry)")

    async def create_event(
        self,
        title: str,
        date: str,
        start_time: str,
        end_time: str,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a real event via the Calendar app's "Simple event editor".

        Returns {"ok": True, "message": ...} or {"ok": False, "error": ...}.
        """
        try:
            event_date = datetime.strptime(date, "%Y-%m-%d").date()
            start_h, start_m = (int(p) for p in start_time.split(":"))
            end_h, end_m = (int(p) for p in end_time.split(":"))
        except ValueError as exc:
            raise ToolError(f"Bad date/time: {exc}")

        try:
            # networkidle, not domcontentloaded (same fix as list_events):
            # on a cold/first-ever navigation to this page in a fresh browser
            # session, domcontentloaded fires before Nextcloud's Vue app has
            # actually rendered - confirmed live, this timed out waiting for
            # "Create new event" on a fresh AgentBrowser session, then
            # succeeded immediately once assets were warm on the retry.
            await self.page.goto(f"{self.base_url}/apps/calendar/timeGridDay/{event_date.isoformat()}", wait_until="networkidle")
            await self.page.get_by_role("button", name="Create new event").click(timeout=15_000)

            # Scoped to the popover itself: `input[placeholder="Select
            # date"]` also matches the sidebar's own mini-calendar
            # navigation datepicker, which is always present on the page -
            # unscoped, that silently corrupts which fields actually get
            # filled (confirmed live: a stray, wrong-field fill landed in
            # the title box).
            popover = self.page.locator(".event-popover")
            title_input = popover.get_by_role("textbox", name="Title")
            await title_input.wait_for(state="visible", timeout=10_000)
            await title_input.fill(title)

            date_inputs = popover.locator('input[placeholder="Select date"]')
            time_inputs = popover.locator('input[placeholder="Select time"]')
            formatted_date = _format_date(event_date)
            await date_inputs.nth(0).fill(formatted_date)
            await date_inputs.nth(1).fill(formatted_date)

            await self._set_time(time_inputs.nth(0), start_h, start_m)
            # The time picker doesn't auto-close when another field is
            # clicked - its overlay keeps intercepting pointer events until
            # explicitly dismissed by clicking elsewhere in the dialog.
            await title_input.click()
            await self.page.wait_for_timeout(300)
            await self._set_time(time_inputs.nth(1), end_h, end_m)
            await title_input.click()
            await self.page.wait_for_timeout(300)

            if description:
                await popover.get_by_placeholder("Add a description", exact=False).fill(description)
                # The rich-text editor auto-linkifies domain/filename-like
                # text (confirmed live: "...test.py" got turned into a link
                # with its own icon) asynchronously after typing, which
                # reflows the popover (it has an animated max-height).
                # Clicking Save before that settles sometimes swallows the
                # click entirely - confirmed a plain description never hits
                # this, only ones matching a link-like pattern. This wait
                # makes it much less likely but NOT fully reliable in
                # testing (known flaky edge case, not fully solved) -
                # descriptions containing a bare domain/filename are the
                # trigger to watch for if create_event ever silently times
                # out in practice.
                await self.page.wait_for_timeout(1500)

            save_button = popover.get_by_role("button", name="Save")
            await save_button.click()
            # Not `popover.wait_for(state="detached")`: that hung
            # consistently even though the popover reliably closed within a
            # few seconds on other checks. Every observed failure here was
            # the popover closing *slowly*, not the click failing to
            # register (the CalDAV PUT always fired on the first click when
            # checked directly) - so this polls generously rather than
            # retrying the click, which would risk a duplicate PUT (each
            # Save issues a new event UUID) if the first one actually landed.
            for _ in range(40):
                if await popover.count() == 0:
                    break
                await self.page.wait_for_timeout(500)
            else:
                raise ToolError("Event editor did not close after Save")
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Could not create the event: {exc}")

        return {
            "ok": True,
            "message": f"Created '{title}' on {date} {start_time}-{end_time}",
        }
