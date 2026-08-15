"""MCP server exposing a self-hosted Nextcloud Calendar as tools, backed by
real browser automation (no Nextcloud/CalDAV API calls).

Same shape as the abandoned gcal/mcp_server.py: one persistent
`NextcloudBrowser` shared across every tool call for the life of this
process (lazily started on first use), because a browser session can't be
recreated per call the way a stateless DB session can (see
`lms/mcp_server.py` for that contrasting case).

Auth note: an MCP tool call is a synchronous request/response a client may
time out on, so this never blocks for minutes waiting for a human to sign
in. Instead, any tool that needs auth checks once; if not signed in, it
returns immediately and asks the caller to retry after signing in in the
visible browser window.

Run it:
    .venv/bin/python -m ncal.mcp_server
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer

from ncal.browser import NextcloudBrowser, ToolError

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
    start_time: str,
    end_time: str,
    description: Optional[str] = None,
) -> dict:
    """Create a calendar event. Dates are YYYY-MM-DD, times are HH:MM (24h).

    Confirm the exact title, date and time with the user before calling
    this - it creates a real event on their calendar.
    """
    browser = await _get_browser()
    auth_error = await _require_signed_in(browser)
    if auth_error:
        return auth_error
    try:
        return await browser.create_event(title, date, start_time, end_time, description)
    except ToolError as exc:
        return {"ok": False, "error": str(exc)}


if __name__ == "__main__":
    mcp.run()
