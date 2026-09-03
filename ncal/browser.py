"""Persistent Chromium session driving a local, self-hosted Nextcloud
Calendar instance.

Nextcloud runs as a local Docker container, so Playwright's bundled Chromium
is enough here - no real Chrome install needed.

Auth is human-in-the-loop by design, even though this particular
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
- "Create new event" opens a "Simple event editor" popover directly, with no
  intermediate menu step. Title, location and description are plain text
  inputs `.fill()` works on normally.
- The date fields (`input[placeholder="Select date"]`) are also plain
  text inputs `.fill()` works on directly, format "Aug 13, 2026" (no
  leading zero on day).
- "All day" is a checkbox inside `.event-popover__all-day`, labelled "All
  day". Its real `<input type="checkbox">` sits underneath @nextcloud/vue's
  own styled content span, so an ordinary `.check()` times out on the
  "receives pointer events" actionability check and clicking the visible
  label does nothing at all (both confirmed live). `check(force=True)` on
  the input works; turning it on removes both time fields from the popover.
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

import asyncio
import os
import re
import time
from datetime import date as date_cls
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright


class ToolError(Exception):
    """A tool-usage problem (missing element, navigation timeout) - distinct
    from a business-rule rejection, which comes back as {"ok": False} JSON
    so the caller can reason about it."""


class EventMayExistError(ToolError):
    """create_event failed at a point where the write may already have landed.

    The distinction matters to the caller, not to this module: every other
    failure in create_event is raised strictly *before* the Save click, so
    nothing was written and a retry is free. This one is raised after Save,
    where the CalDAV PUT has very likely succeeded and only the UI failed to
    settle - and since each Save issues a fresh event UUID, retrying would
    create a duplicate rather than converge. A caller that suppresses
    re-confirmation on retry (agent/loop.py's confirmation ledger) must treat
    this case as "verify, do not retry"."""


# `list_events(range=...)` shadows the builtin inside that method, and the
# parameter has to keep its name for the tool schema's sake.
range_builtin = range


def _parse_day(value: str, field: str) -> date_cls:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ToolError(f"{field} must be YYYY-MM-DD - got {value!r}.")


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


# Nextcloud Calendar's responsive cutoff. At or above this the "Create new
# event" button is a real button with that accessible name; below it the app
# collapses and the name disappears from the accessibility tree.
CALENDAR_MIN_VIEWPORT_WIDTH = 1024


def _missing_create_button_reason(width: Optional[int]) -> str:
    if width is not None and width < CALENDAR_MIN_VIEWPORT_WIDTH:
        return (
            f"The calendar's \"Create new event\" button is not reachable at a "
            f"{width}px viewport - Nextcloud collapses it below "
            f"{CALENDAR_MIN_VIEWPORT_WIDTH}px. Nothing has been created. Widen the "
            f"browser window (BROWSER_WINDOW_WIDTH) and try again; retrying at this "
            f"size will fail the same way."
        )
    return (
        "Could not find the calendar's \"Create new event\" button, so nothing has "
        "been created. The Calendar app may not have finished loading."
    )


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
        self.context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=False,
            args=[f"--window-size={width},{height}"],
            viewport={"width": width, "height": height},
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
        """Navigate to Calendar and verify that its visible grid rendered."""
        try:
            await self.page.goto(f"{self.base_url}/apps/calendar", wait_until="domcontentloaded")
        except Exception:
            return False
        return await self.is_signed_in_probe(timeout_ms=5_000)

    async def is_signed_in_probe(self, timeout_ms: int = 250) -> bool:
        """Check the currently rendered page without navigating or using HTTP.

        For polling while a human may be actively using self.page (e.g.
        mid-type on the login form): is_signed_in() calls self.page.goto(),
        which would yank the page away from under them on every poll tick.
        Instead, this observes the URL and the visible FullCalendar grid—the
        same evidence a human has. A false negative costs one unnecessary
        sign-in prompt; a false positive would send tools into a login page.
        """
        if "/login" in self.page.url or "/apps/calendar" not in self.page.url:
            return False
        grid = self.page.locator(".fc-view-harness, .fc-view, .fc").first
        try:
            await grid.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            return False
        return True

    async def open_login(self) -> None:
        """Put the window on Nextcloud's login page, keeping Calendar as the
        return destination.

        A failed /apps/calendar navigation can be a bare 401 rather than a
        redirect, so the login UI is opened explicitly rather than hoped for.
        """
        if "/login" not in self.page.url:
            await self.page.goto(
                f"{self.base_url}/login?redirect_url=%2Fapps%2Fcalendar",
                wait_until="domcontentloaded",
            )

    async def wait_until_signed_in(self, timeout_seconds: float) -> bool:
        """Poll until a human has signed in, or the deadline passes.

        Never navigates while the human may be mid-type on the login form -
        that was the old "the page keeps reloading itself" failure. Some
        Nextcloud configurations land on Dashboard or Files rather than the
        redirect target, so a completed transition away from /login is
        followed by one verifying navigation to Calendar.
        """
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if await self.is_signed_in_probe():
                return True
            url = self.page.url
            if "/login" not in url and "/apps/calendar" not in url:
                if await self.is_signed_in():
                    return True
            await asyncio.sleep(0.5)
        return False

    async def _settle_grid(self, timeout_ms: int = 10_000) -> None:
        """Wait until the calendar grid has actually rendered.

        Load-bearing for anything that treats "no events" as meaningful. The
        grid paints after `networkidle` fires, so reading in that gap returns
        an empty list - and an empty list is indistinguishable from a day that
        genuinely has nothing on it.

        That ambiguity produced the worst failure in this file: delete_event
        verified its own work by re-reading the day, saw an unpainted grid,
        concluded the event was gone and reported `ok: True`. Two events were
        reported deleted that are still in CalDAV today - one of them after I
        told the user it was confirmed removed. Establishing that the grid
        exists BEFORE counting is what makes zero trustworthy.
        """
        harness = self.page.locator(".fc-view-harness, .fc-view, .fc").first
        try:
            await harness.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            raise ToolError(
                "The calendar grid never rendered, so its contents cannot be trusted. "
                "No conclusion has been drawn about what is or is not on this day."
            )
        # Then let the event count stop moving: events stream in after the
        # grid frame itself appears.
        events = self.page.locator("a.fc-event")
        previous = -1
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            count = await events.count()
            if count == previous:
                return
            previous = count
            await self.page.wait_for_timeout(200)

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
        # Read the whole grid in one evaluation rather than a round trip per
        # field, and pick up the day each event sits in: FullCalendar stamps
        # `data-date` on the cell/column that owns the event. Week and month
        # views used to return title and time only, so an agent that had just
        # listed a month still had to ask the user which date an event was on
        # - asking for something it had this moment read (BUG-034).
        try:
            scraped = await self.page.evaluate(
                """() => Array.from(document.querySelectorAll('a.fc-event')).map(el => {
                    const owner = el.closest('[data-date]');
                    const col = el.closest('.fc-daygrid-day, .fc-timegrid-col');
                    return {
                      title: (el.querySelector('.fc-event-title') || {}).innerText || '',
                      time: (el.querySelector('.fc-event-time') || {}).innerText || '',
                      date: (owner && owner.getAttribute('data-date'))
                            || (col && col.getAttribute('data-date')) || '',
                    };
                })"""
            )
        except Exception as exc:
            raise ToolError(f"Could not read the calendar grid: {exc}")

        events: List[Dict[str, Any]] = []
        for entry in scraped:
            title = (entry.get("title") or "").strip()
            time_range = (entry.get("time") or "").strip()
            day = (entry.get("date") or "").strip()
            if not title:
                continue
            if day:
                events.append({"title": title, "time": time_range, "date": day})
                continue
            events.append({"title": title, "time": time_range})
        return events

    async def _open_view(self, view: str, target: date_cls) -> None:
        """Load one calendar view and wait until it is genuinely readable."""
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
            try:
                await self.page.reload(wait_until="networkidle", timeout=15_000)
            except Exception:
                # networkidle is a heuristic for "the event data has arrived",
                # not the fact itself - and Nextcloud does not always go quiet
                # (confirmed live: a 30s reload timeout failed list_events on a
                # page that had in fact loaded). _settle_grid below is the real
                # check: it waits for the grid and then for the event count to
                # stop moving, and raises its own honest error if the grid
                # never renders. So a slow reload is not a reason to fail here
                # - it is a reason to stop waiting and go ask the grid.
                pass
        except Exception as exc:
            raise ToolError(f"Could not open the calendar view: {exc}")
        await self._settle_grid()

    async def read_day(self, day: date_cls) -> List[Dict[str, Any]]:
        """Every event on one specific day, however far away it is.

        A day view addresses any date directly - five months out costs exactly
        the same as tomorrow - which is what makes the whole tool work at
        arbitrary distance rather than only inside the current week.
        """
        await self._open_view("timeGridDay", day)
        events = await self._read_visible_events()
        for event in events:
            event["date"] = day.isoformat()
        return events

    async def list_events(
        self,
        range: Optional[str] = None,
        date: Optional[str] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        max_days: int = 62,
    ) -> List[Dict[str, Any]]:
        """Read the calendar, addressed by preset range, a single date, or a span.

        The presets used to be the *only* way in, which capped the agent at
        the current week: an event a fortnight out could be created and
        deleted by date but never seen, so the model burned its whole step
        budget calling today/tomorrow/this_week in rotation and finally told
        the user the tool could not reach the date - confirmed live.

        `date` and `start`/`end` remove that ceiling. Every returned event
        carries the day it belongs to, so a caller can act on the right one
        without inferring it from which view happened to be loaded.
        """
        today = date_cls.today()

        if date:
            day = _parse_day(date, "date")
            return await self.read_day(day)

        if start or end:
            first = _parse_day(start, "start") if start else today
            last = _parse_day(end, "end") if end else first
            if last < first:
                raise ToolError(f"end {last.isoformat()} is before start {first.isoformat()}.")
            span = (last - first).days + 1
            if span > max_days:
                raise ToolError(
                    f"That span is {span} days; this reads at most {max_days} at a time. "
                    "Ask for a narrower range, or a single date."
                )
            collected: List[Dict[str, Any]] = []
            for offset in range_builtin(span):
                collected.extend(await self.read_day(first + timedelta(days=offset)))
            return collected

        preset = (range or "today").strip().lower()
        if preset == "today":
            return await self.read_day(today)
        if preset == "tomorrow":
            return await self.read_day(today + timedelta(days=1))
        if preset in ("this_week", "week"):
            await self._open_view("timeGridWeek", today)
            return await self._read_visible_events()
        if preset == "next_week":
            await self._open_view("timeGridWeek", today + timedelta(days=7))
            return await self._read_visible_events()
        if preset in ("this_month", "month"):
            await self._open_view("dayGridMonth", today.replace(day=1))
            return await self._read_visible_events()
        raise ToolError(
            f"Unknown range '{range}'. Use today/tomorrow/this_week/next_week/this_month, "
            "or pass date=YYYY-MM-DD for one day, or start=/end= for a span."
        )

    async def _verify_text_field(self, field, expected: str, label: str) -> None:
        """Read a field back and correct it once if it does not hold `expected`.

        The editor is a Vue app, and text meant for one field occasionally
        lands in another: confirmed live, an event was saved with the title
        "team lunchAug 20, 2026" - the datepicker's own display string
        appended to the title the human had already confirmed. The tool still
        reported success, because nothing checked what the form actually held
        before saving it.

        `_set_time` has verified its own result since it was written, for the
        same reason. This extends that habit to the fields it did not cover.
        Everything here happens before Save, so a correction costs nothing and
        a failure writes nothing at all.
        """
        for _ in range(2):
            if (await field.input_value()).strip() == expected.strip():
                return
            await field.fill(expected)
            await self.page.wait_for_timeout(200)

        actual = (await field.input_value()).strip()
        if actual != expected.strip():
            raise ToolError(
                f"The {label} field holds {actual!r} but should hold {expected!r}. "
                "Nothing has been saved."
            )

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

    def _viewport_width(self) -> Optional[int]:
        try:
            size = self.page.viewport_size
            return int(size["width"]) if size else None
        except Exception:
            return None

    async def _set_all_day(self, popover) -> None:
        """Turn on the editor's "All day" switch, and confirm it took.

        `force=True` is not laziness. @nextcloud/vue renders the real
        `<input type="checkbox">` underneath its own styled content span, so
        Playwright's "receives pointer events" check never passes and a plain
        `.check()` times out; clicking the visible "All day" label instead
        does nothing at all (both confirmed live against Calendar 6.5.3).
        Forcing the click is the only thing that works, which is precisely why
        the state is read back afterwards rather than assumed - and this all
        happens before Save, so a failure here writes nothing.
        """
        checkbox = popover.get_by_role("checkbox", name="All day").first
        try:
            await checkbox.check(force=True, timeout=10_000)
        except Exception as exc:
            raise ToolError(f"Could not switch the event to all-day: {exc}")
        await self.page.wait_for_timeout(400)
        if not await checkbox.is_checked():
            raise ToolError(
                "The editor's 'All day' switch did not turn on, so this would have been "
                "saved as a timed event instead. Nothing has been saved."
            )

    async def create_event(
        self,
        title: str,
        date: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        description: Optional[str] = None,
        end_date: Optional[str] = None,
        all_day: bool = False,
    ) -> Dict[str, Any]:
        """Create a real event via the Calendar app's "Simple event editor".

        `end_date` (YYYY-MM-DD) makes the event span multiple days; omitted,
        it defaults to `date` and the event is single-day as before. The
        editor always had two date fields - this only stops us writing the
        same value into both.

        `all_day` occupies whole days rather than a slot inside them, and
        makes `start_time`/`end_time` meaningless - they are not merely
        ignored but rejected if supplied, because an all-day event that
        quietly dropped the times a caller asked for would be a silent
        wrong-value failure of exactly the kind this module keeps finding.

        Returns {"ok": True, "message": ...} or {"ok": False, "error": ...}.
        """
        if all_day and (start_time or end_time):
            raise ToolError(
                "An all-day event has no start_time or end_time. Either omit them, "
                "or set all_day=false. Nothing has been created."
            )
        if not all_day and not (start_time and end_time):
            raise ToolError(
                "A timed event needs both start_time and end_time (HH:MM, 24-hour). "
                "For a whole day, set all_day=true instead. Nothing has been created."
            )

        try:
            event_date = datetime.strptime(date, "%Y-%m-%d").date()
            event_end_date = (
                datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else event_date
            )
            if all_day:
                start_h = start_m = end_h = end_m = 0
            else:
                start_h, start_m = (int(p) for p in start_time.split(":"))
                end_h, end_m = (int(p) for p in end_time.split(":"))
        except ValueError as exc:
            raise ToolError(f"Bad date/time: {exc}")

        if event_end_date < event_date:
            raise ToolError(
                f"End date {event_end_date.isoformat()} is before start date "
                f"{event_date.isoformat()}."
            )

        # A same-day event that ends before it starts is never what anyone
        # meant. Nextcloud does not reject it - it silently rolls the end into
        # the following day, and a request for "12:00 to 2pm" written as
        # 12:00-02:00 became a fourteen-hour overnight booking (confirmed
        # live, id=24). The agent then told the user it had kept the same
        # 12:00-14:00 time, so the mistake was invisible from the chat.
        if not all_day and event_end_date == event_date and (end_h, end_m) <= (start_h, start_m):
            raise ToolError(
                f"end_time {end_time} is not after start_time {start_time} on the same day. "
                f"If you meant the afternoon, use 24-hour time (e.g. {end_h + 12:02d}:{end_m:02d}). "
                "Nothing has been created."
            )

        try:
            # networkidle, not domcontentloaded (same fix as list_events):
            # on a cold/first-ever navigation to this page in a fresh browser
            # session, domcontentloaded fires before Nextcloud's Vue app has
            # actually rendered - confirmed live, this timed out waiting for
            # "Create new event" on a fresh AgentBrowser session, then
            # succeeded immediately once assets were warm on the retry.
            await self.page.goto(f"{self.base_url}/apps/calendar/timeGridDay/{event_date.isoformat()}", wait_until="networkidle")
            # Retried once, because networkidle still isn't a guarantee the
            # Vue app has mounted: confirmed live, this exact click timed out
            # on a cold navigation and then succeeded immediately on the very
            # next attempt once assets were warm. Strictly pre-Save, so a
            # retry here cannot duplicate anything - contrast the Save poll
            # below, which deliberately does not retry for that reason.
            try:
                await self.page.get_by_role("button", name="Create new event").click(timeout=15_000)
            except Exception:
                await self.page.reload(wait_until="networkidle")
                try:
                    await self.page.get_by_role("button", name="Create new event").click(timeout=15_000)
                except Exception:
                    # Say WHY, rather than re-raising a bare Playwright timeout.
                    # Below a 1024px viewport this button stays in the DOM but
                    # is no longer exposed as a button with that name, so the
                    # locator can never match and every retry costs another 15s
                    # for the same reason. A run burned four attempts and two
                    # minutes on this before anyone could see the cause.
                    raise ToolError(_missing_create_button_reason(self._viewport_width()))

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

            # All day first: switching it on removes both time fields from the
            # popover, so anything written into them beforehand is discarded
            # along with the fields. The date fields survive the switch, but
            # they are filled afterwards anyway - the toggle re-renders that
            # row, and reading a value back is only meaningful once nothing
            # else is going to redraw it.
            if all_day:
                await self._set_all_day(popover)

            date_inputs = popover.locator('input[placeholder="Select date"]')
            await date_inputs.nth(0).fill(_format_date(event_date))
            await date_inputs.nth(1).fill(_format_date(event_end_date))

            if not all_day:
                time_inputs = popover.locator('input[placeholder="Select time"]')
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

            # Last thing before the write: confirm the form still holds what
            # the human approved. The title is checked because that is the
            # field observed to get corrupted, and because it is the part of
            # the confirmation the user actually reads.
            await self._verify_text_field(title_input, title, "title")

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
                raise EventMayExistError(
                    "Event editor did not close after Save - the event may or may not "
                    "have been created. Check the calendar before trying again; do not "
                    "simply retry, as that would create a duplicate."
                )
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Could not create the event: {exc}")

        span = date if event_end_date == event_date else f"{date} to {end_date}"
        when = "all day" if all_day else f"{start_time}-{end_time}"
        return {
            "ok": True,
            "message": f"Created '{title}' on {span} {when}",
        }

    async def _open_menu_containing_delete(self) -> "Any":
        """Open the event popover's ⋯ menu and return the menu holding Delete.

        The step the first version of delete_event missed entirely: it assumed
        the popover "carries the destructive action directly" and looked for a
        Delete button that does not exist in the DOM until a menu is opened.
        No amount of searching finds an element that has not been rendered.

        Keyed on `.action-item__menutoggle` - @nextcloud/vue's own class for
        an NcActions trigger, so it survives translation, unlike matching the
        word "Actions".

        Scoped to the popover, never page-wide: three separate buttons on this
        page carry aria-label "Actions", and the header's is the calendar view
        switcher. An unscoped match opens Day/Week/Month/Year/List instead of
        the event's menu - confirmed live, it is what an early version of this
        did.

        And it tries each visible toggle rather than trusting the first: the
        popover really does render two of them (also confirmed live), so
        "which one is the event's" is an ordering assumption. Opening one and
        checking whether Delete is actually in it turns that assumption into a
        test.
        """
        popover = self.page.locator(".event-popover")
        toggles = popover.locator(".action-item__menutoggle:visible")
        count = await toggles.count()
        if count == 0:
            raise ToolError(
                "The event popover has no actions (⋯) menu, so Delete was never reachable. "
                "Nothing has been deleted."
            )

        for index in range(count):
            await toggles.nth(index).click(timeout=10_000)
            await self.page.wait_for_timeout(700)
            menu = self.page.locator(".action-item__popper:visible, [role='menu']:visible")
            if await menu.count() and await self._delete_control(menu.first) is not None:
                return menu.first
            # Wrong menu - close it before trying the next toggle, or the
            # open popper will swallow the click.
            await self.page.keyboard.press("Escape")
            await self.page.wait_for_timeout(400)

        raise ToolError(
            "Opened the event's actions menu but none of them offered Delete. "
            "Nothing has been deleted."
        )

    async def _delete_control(self, menu) -> "Any":
        """The Delete control inside an opened menu, or None.

        Two tiers, both scoped to the menu. The anchored regex keeps tier one
        off "Duplicate" and "Export", which sit directly beside Delete; tier
        two covers a relabelled or re-translated control without ever ranging
        over the rest of the page, because a loose match on an unrecoverable
        action could land on one of those neighbours.
        """
        for role in ("menuitem", "button"):
            control = menu.get_by_role(role, name=re.compile(r"^\s*delete\b", re.I))
            if await control.count():
                return control.first

        candidates = menu.locator("button, [role='menuitem'], a")
        for i in range(await candidates.count()):
            item = candidates.nth(i)
            try:
                label = ((await item.inner_text()) or "").strip()
                aria = (await item.get_attribute("aria-label")) or ""
            except Exception:
                continue
            if re.match(r"^\s*(delete|remove)\b", f"{label} {aria}".strip(), re.I):
                return item
        return None

    async def _capture_failure(self, artifact_dir: Optional[Path], label: str) -> None:
        """Save the DOM and a screenshot when a selector gives out.

        Not used to make decisions - only so a human can see exactly what the
        page looked like at the moment it failed. Every selector bug in this
        file so far has been diagnosed by guessing from a grep.
        """
        if artifact_dir is None:
            return
        try:
            artifact_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%H%M%S")
            (artifact_dir / f"{label}-{stamp}.html").write_text(await self.page.content())
            await self.page.screenshot(path=str(artifact_dir / f"{label}-{stamp}.png"))
        except Exception:
            pass  # diagnostics must never mask the real failure

    async def delete_event(
        self, title: str, date: str, artifact_dir: Optional[Path] = None
    ) -> Dict[str, Any]:
        """Delete the event titled `title` on `date`, through the real UI.

        Reads the day back afterwards and only reports success once the event
        is actually gone. A delete that silently did nothing is worse than one
        that fails loudly - the user would be told their calendar was cleared
        while the entry sat there.
        """
        try:
            event_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ToolError(f"Bad date: {exc}")

        try:
            await self.page.goto(
                f"{self.base_url}/apps/calendar/timeGridDay/{event_date.isoformat()}",
                wait_until="networkidle",
            )
            # Same reason as list_events: the Vue router will not refetch when
            # the target URL already matches, so the grid can be stale.
            await self.page.reload(wait_until="networkidle")

            target = self.page.locator("a.fc-event").filter(
                has=self.page.locator(".fc-event-title", has_text=title)
            )
            if await target.count() == 0:
                present = [e["title"] for e in await self._read_visible_events()]
                return {
                    "ok": False,
                    "error": (
                        f"No event titled '{title}' on {date}. "
                        + (f"That day has: {', '.join(present)}." if present else "That day is empty.")
                        + " Nothing has been deleted."
                    ),
                }

            await target.first.click()
            await self.page.wait_for_timeout(800)
            try:
                menu = await self._open_menu_containing_delete()
                control = await self._delete_control(menu)
                if control is None:  # menu changed between locating and clicking
                    raise ToolError("The Delete control vanished before it could be clicked.")
                await control.click(timeout=8_000)
            except ToolError:
                # Tier 3: keep what the page actually looked like, so the next
                # fix is grounded in the real DOM rather than a guess. Three
                # selectors in this file were written blind before this
                # existed; each cost a live debugging session.
                await self._capture_failure(artifact_dir, "delete-not-found")
                raise
            await self.page.wait_for_timeout(1000)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Could not delete the event: {exc}")

        # Verify against the page rather than trusting the click - and settle
        # the grid first, because an unpainted grid reads as "nothing here"
        # and that is exactly how this reported two deletions that never
        # happened.
        await self.page.reload(wait_until="networkidle")
        await self._settle_grid()
        remaining = [e["title"] for e in await self._read_visible_events()]
        if any(title in name for name in remaining):
            return {
                "ok": False,
                "error": (
                    f"'{title}' is still on the calendar for {date} after the delete was "
                    "attempted. Nothing can be assumed to have been removed - tell the user "
                    "to check their calendar."
                ),
            }

        return {"ok": True, "message": f"Deleted '{title}' from {date}"}
