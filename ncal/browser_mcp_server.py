"""MCP server exposing a self-hosted Nextcloud Calendar as tools, backed by
real browser automation (no Nextcloud/CalDAV API calls).

One persistent
`NextcloudBrowser` shared across every tool call for the life of this
process (lazily started on first use), because a browser session can't be
recreated per call the way a stateless DB session can (see
`lms/direct_mcp_server.py` for that contrasting case).

Auth note: an MCP tool call is a synchronous request/response a client may
time out on, so this never blocks for minutes waiting for a human to sign
in. Instead, any tool that needs auth checks once; if not signed in, it
returns immediately and asks the caller to retry after signing in in the
visible browser window.

Run it:
    .venv/bin/python -m ncal.browser_mcp_server
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer

from ncal.browser import EventMayExistError, NextcloudBrowser, ToolError

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.getenv("NEXTCLOUD_URL", "http://localhost:8080")
PROFILE_DIR = Path(os.getenv("NCAL_CHROME_PROFILE_DIR", ROOT / "ncal" / ".storage" / "chrome-profile"))

mcp = MCPServer(
    name="nextcloud-calendar",
    instructions=(
        "Tools for a self-hosted Nextcloud Calendar, driven through the "
        "real browser UI (not the CalDAV API). Always confirm the exact "
        "title, date and time with the user before calling create_event. "
        "If a tool returns auth_required, tell the user to sign in in the "
        "browser window that just opened, then call the tool again."
    ),
)

_browser: Optional[NextcloudBrowser] = None


async def _get_browser() -> NextcloudBrowser:
    global _browser
    if _browser is None:
        _browser = NextcloudBrowser(BASE_URL, PROFILE_DIR)
        await _browser.start()
    return _browser


async def _require_signed_in(browser: NextcloudBrowser) -> Optional[dict]:
    """Returns an auth_required error dict if not signed in, else None."""
    if await browser.is_signed_in():
        return None
    return {
        "ok": False,
        "auth_required": True,
        "message": (
            "Not signed in to Nextcloud yet. Please sign in in the browser "
            "window that just opened, then call this tool again."
        ),
    }


@mcp.tool()
async def list_events(range: str = "today") -> dict:
    """List calendar events for a range: "today", "tomorrow", or "this_week"."""
    browser = await _get_browser()
    auth_error = await _require_signed_in(browser)
    if auth_error:
        return auth_error
    try:
        events = await browser.list_events(range)
    except ToolError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "events": events}


@mcp.tool()
async def create_event(
    title: str,
    date: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    description: Optional[str] = None,
    all_day: bool = False,
) -> dict:
    """Create a calendar event. Dates are YYYY-MM-DD, times are HH:MM (24h).

    Set all_day=true to occupy the whole day and omit both times.

    Confirm the exact title, date and time with the user before calling
    this - it creates a real event on their calendar.
    """
    browser = await _get_browser()
    auth_error = await _require_signed_in(browser)
    if auth_error:
        return auth_error
    try:
        return await browser.create_event(
            title, date, start_time, end_time, description, all_day=all_day
        )
    except ToolError as exc:
        return {"ok": False, "error": str(exc)}


def build_server(
    browser: NextcloudBrowser,
    name: str = "nextcloud-calendar",
    artifact_dir: Optional[Path] = None,
) -> MCPServer:
    """An MCP server whose tools drive an *already-open* browser.

    The standalone server above owns its own Chromium, which is right for an
    external client but wrong for the agent: the agent has one headed window
    that the human signed into, and Nextcloud's SSO session covers the LMS too.
    A second browser would mean a second login and a second session.

    Binding to the instance (not to its methods) keeps the tools honest about
    late changes - a test that swaps `browser.create_event` still sees its
    stand-in called, because the lookup happens per invocation.
    """
    server = MCPServer(
        name=name,
        instructions=(
            "Tools for a self-hosted Nextcloud Calendar, driven through the real "
            "browser UI. Dates are YYYY-MM-DD and times are HH:MM 24-hour."
        ),
    )

    @server.tool()
    async def list_events(
        range: Optional[str] = None,
        date: Optional[str] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> dict:
        """Read calendar events. Give a preset range (today/tomorrow/this_week/
        next_week/this_month), OR date=YYYY-MM-DD for one specific day at any
        distance, OR start and end for a span. Every event carries its date."""
        try:
            events = await browser.list_events(range=range, date=date, start=start, end=end)
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "events": events}

    @server.tool()
    async def create_event(
        title: str,
        date: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        description: Optional[str] = None,
        end_date: Optional[str] = None,
        all_day: bool = False,
    ) -> dict:
        """Create a calendar event. end_date makes it span multiple days.

        all_day=true books whole days instead of a slot inside them; omit
        start_time and end_time when you use it, they are rejected together.

        A failure reports whether the write may already have landed, via
        `may_have_been_created`. That distinction decides whether a retry is
        safe, and it cannot travel as an exception type across a protocol
        boundary - so it travels in the payload instead.
        """
        try:
            return await browser.create_event(
                title=title, date=date, start_time=start_time,
                end_time=end_time, description=description, end_date=end_date,
                all_day=all_day,
            )
        except EventMayExistError as exc:
            # Raised only after the Save click, where the CalDAV write has
            # very likely succeeded and each retry would mint a new UUID.
            return {"ok": False, "may_have_been_created": True, "error": str(exc)}
        except ToolError as exc:
            # Strictly before the write: nothing was created, retry is free.
            return {"ok": False, "may_have_been_created": False, "error": str(exc)}

    @server.tool()
    async def delete_event(title: str, date: str) -> dict:
        """Delete the event with this exact title on this date. The day is
        re-read afterwards; success is only reported once it is really gone."""
        try:
            # artifact_dir is bound when the server is built, not passed per
            # call: where a failure snapshot lands is the caller's business,
            # and putting a filesystem path in the tool contract would leak
            # agent internals into the protocol.
            return await browser.delete_event(
                title=title, date=date, artifact_dir=artifact_dir
            )
        except ToolError as exc:
            return {"ok": False, "error": str(exc)}

    return server


if __name__ == "__main__":
    mcp.run()
