"""MCP server exposing the Leave Management System to agents over MCP.

Deliberately separate from `lms/direct_mcp_server.py`, which reaches the same
operations by talking to the database directly. Both exist on purpose:

| module              | route to the system      | represents                  |
|---------------------|--------------------------|-----------------------------|
| `mcp_server.py`     | SQLModel session → SQLite| the conventional integration|
| `browser_mcp_server.py` | Playwright → rendered React UI | agent runtime |

Keeping them side by side is the comparison the project is about, and it is
why this file was added rather than the other one rewritten.

Every tool delegates to UI automation in `agent/browser.py`: navigation,
locators, visible form actions, and rendered results. The web application may
make its own backend requests as a consequence of those UI actions, just as it
does for a human; neither this server nor the browser adapter calls an LMS API
directly. Nothing in this file contains a selector—an MCP server is a protocol
adapter, not a place for browser logic.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from playwright.async_api import Page

from agent import browser as browser_tools


def build_server(page: Page, name: str = "leave-management-browser") -> MCPServer:
    """An MCP server whose tools use an already-authenticated LMS session.

    The page is injected rather than created here: the agent owns one headed
    window that the human signed into, and the session must be shared, not
    duplicated (see agent/mcp_client.py for why the transport is in-process).
    """
    server = MCPServer(
        name=name,
        instructions=(
            "Tools for a Leave Management System, using its real signed-in "
            "application session. Dates are YYYY-MM-DD. Leave types are ANNUAL, SICK, "
            "CASUAL, UNPAID or WFH."
        ),
    )

    def _fail(exc: Exception) -> Dict[str, Any]:
        # A tool-level failure must reach the agent as a readable result it can
        # reason about, never as an exception that ends the run.
        return {"ok": False, "error": str(exc)}

    # -- reads -------------------------------------------------------------

    @server.tool()
    async def goto_page(target: str) -> dict:
        """Navigate to a page: dashboard, apply_leave, my_leaves or approvals."""
        try:
            return await browser_tools.goto_page(page, target)
        except browser_tools.ToolError as exc:
            return _fail(exc)

    @server.tool()
    async def read_balances() -> dict:
        """Read the signed-in user's leave balances per leave type."""
        try:
            return {"ok": True, "balances": await browser_tools.read_balances(page)}
        except browser_tools.ToolError as exc:
            return _fail(exc)

    @server.tool()
    async def read_leave_requests(status: Optional[str] = None) -> dict:
        """Read the signed-in user's leave requests. Optional status filter:
        active, pending, approved, rejected or cancelled. "active" means the
        requests that still stand (pending or approved) - use it when the user
        asks about their leaves without asking for history. Omit the filter
        entirely to list every one, cancelled and rejected included."""
        try:
            rows = await browser_tools.read_leave_requests(page, status)
        except browser_tools.ToolError as exc:
            return _fail(exc)
        return {"ok": True, "requests": rows}

    @server.tool()
    async def read_holidays() -> dict:
        """Read the public holiday calendar for the current year."""
        try:
            return {"ok": True, "holidays": await browser_tools.read_holidays(page)}
        except browser_tools.ToolError as exc:
            return _fail(exc)

    @server.tool()
    async def validate_leave(
        leave_type: str, start: str, end: str,
        half_day: Optional[bool] = None, reason: Optional[str] = None,
    ) -> dict:
        """Dry-run a leave request. Writes nothing; reports what would fail."""
        try:
            return await browser_tools.validate_leave(
                page, leave_type, start, end, bool(half_day), reason
            )
        except browser_tools.ToolError as exc:
            return _fail(exc)

    # -- mutations ---------------------------------------------------------
    #
    # These write. The human confirmation that guards them lives in the agent
    # (agent/loop.py), not here: consent is a property of a conversation with a
    # person, and this server has no person to ask. A different MCP client
    # calling these takes on that responsibility itself - exactly as it already
    # does for lms/direct_mcp_server.py.

    @server.tool()
    async def apply_leave(
        leave_type: str, start: str, end: str,
        half_day: Optional[bool] = None, reason: Optional[str] = None,
    ) -> dict:
        """Submit a leave request through the real application form."""
        try:
            return await browser_tools.apply_leave(
                page, leave_type, start, end, bool(half_day), reason
            )
        except browser_tools.ToolError as exc:
            return _fail(exc)

    @server.tool()
    async def cancel_leave(request_id: int) -> dict:
        """Cancel an existing leave request by its id."""
        try:
            return await browser_tools.cancel_leave(page, request_id)
        except browser_tools.ToolError as exc:
            return _fail(exc)

    # -- manager-only ------------------------------------------------------
    #
    # Exposed unconditionally here; the agent decides who may call them. The
    # application enforces it too - a non-manager gets no Approvals nav link
    # and the API answers 403.

    @server.tool()
    async def read_team_leave_requests(status: Optional[str] = None) -> dict:
        """Manager only. Read your reports' leave requests.

        Defaults to status="pending", which is the queue awaiting your
        decision. Use "approved", "rejected", "cancelled", "active" (pending
        or approved) or "all" to look at what your team has submitted more
        broadly. Every row carries the employee it belongs to."""
        try:
            return {
                "ok": True,
                "approvals": await browser_tools.read_team_leave_requests(page, status),
            }
        except browser_tools.ToolError as exc:
            return _fail(exc)

    # Two verbs rather than decide_leave(approve: bool), deliberately. The
    # tool name carries the intent, and a flipped boolean is the worst single
    # mistake this system can make - it lands on a third party's record and
    # balance. Both route into the same browser helper, so nothing is
    # duplicated while the caller's choice stays unambiguous.

    @server.tool()
    async def approve_leave(request_id: int, note: Optional[str] = None) -> dict:
        """Manager only. Approve one of your reports' pending leave requests."""
        try:
            return await browser_tools.decide_leave(page, request_id, True, note)
        except browser_tools.ToolError as exc:
            return _fail(exc)

    @server.tool()
    async def reject_leave(request_id: int, note: str) -> dict:
        """Manager only. Reject one of your reports' pending leave requests.
        The note goes onto the employee's record and is required."""
        try:
            return await browser_tools.decide_leave(page, request_id, False, note)
        except browser_tools.ToolError as exc:
            return _fail(exc)

    return server
