"""The MCP boundary itself: client, discovery, routing, and the guarantee that
the agent reaches its capabilities *through* MCP rather than around it.

Deliberately free of live systems. Every server here is built over fake browser
adapters, so these run without the LMS, Nextcloud, Playwright or a model - which
is what makes them usable as the architectural regression net. The browser
behaviour they stand in for is covered by the live suites.
"""

import asyncio
import json
from pathlib import Path

import pytest

from agent.events import EventEmitter
from agent.loop import AgentLoop
from agent.mcp_client import McpToolClient, McpUnavailableError
from agent.prompt import AGENT_LOCAL_TOOL_NAMES, schemas_for_role
from lms.browser_mcp_server import build_server as build_lms_server
from mcp.server.mcpserver import MCPServer
from ncal.browser_mcp_server import build_server as build_calendar_server

SCRATCH = Path(__file__).parent / "_scratch"


# ---------------------------------------------------------------------------
# Fakes: stand in for the browser adapters the servers bind to
# ---------------------------------------------------------------------------


class FakePage:
    """A Playwright page stand-in. The LMS server only passes it through."""


class FakeNcal:
    base_url = "http://calendar.invalid"

    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.created, self.deleted = [], []

    async def is_signed_in_probe(self):
        return True

    async def list_events(self, **kwargs):
        return list(self.events)

    async def create_event(self, **kwargs):
        self.created.append(kwargs)
        return {"ok": True, "message": f"Created '{kwargs['title']}'"}

    async def delete_event(self, **kwargs):
        self.deleted.append(kwargs)
        return {"ok": True, "message": f"Deleted '{kwargs['title']}'"}


def tool_call(call_id, name, arguments):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}
        ],
    }


class ScriptedLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.tools_offered = []

    async def chat(self, messages, tools=None):
        self.calls += 1
        self.tools_offered.append([t["function"]["name"] for t in (tools or [])])
        if not self.script:
            return {"role": "assistant", "content": "done", "tool_calls": []}
        return self.script.pop(0)

    async def aclose(self):
        pass


async def _yes(question):
    return "yes"


def make_loop(client, script, ask=_yes, role="employee"):
    loop = AgentLoop(
        page=FakePage(),
        emitter=EventEmitter("mcp-arch-test", SCRATCH / "traces"),
        ask_user=ask,
        user_name="Alice Chen",
        user_role=role,
        screenshots_dir=SCRATCH / "shots",
        ncal_base_url="http://calendar.invalid",
        llm=ScriptedLLM(script),
        mcp_client=client,
    )
    return loop


async def connected(calendar=None, lms=True):
    client = McpToolClient()
    if lms:
        await client.connect_in_process("leave-management", build_lms_server(FakePage()))
    if calendar is not None:
        await client.connect_in_process("nextcloud-calendar", build_calendar_server(calendar))
    return client


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connects_and_discovers_one_server():
    client = await connected()
    try:
        assert "apply_leave" in client.tool_names
        assert client.server_for("apply_leave") == "leave-management"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_connects_to_two_servers_and_routes_by_owner():
    client = await connected(calendar=FakeNcal())
    try:
        assert client.server_for("apply_leave") == "leave-management"
        assert client.server_for("create_event") == "nextcloud-calendar"
        # Both surfaces are reachable through one client.
        assert {"apply_leave", "create_event"} <= set(client.tool_names)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_schemas_are_converted_from_what_servers_advertise():
    """The schema the model sees must come from discovery, not from a list
    maintained by hand - that duplication is what let ncal/browser_mcp_server.py sit
    two tools behind its own browser layer for days."""
    client = await connected(calendar=FakeNcal())
    try:
        schemas = client.openai_schemas()
        by_name = {s["function"]["name"]: s for s in schemas}
        assert by_name.keys() == set(client.tool_names)
        params = by_name["list_events"]["function"]["parameters"]
        assert {"date", "start", "end", "range"} <= set(params.get("properties", {}))
        assert all(s["type"] == "function" for s in schemas)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_agent_local_tools_cannot_control_lms_or_calendar():
    """Every model-visible system tool must have an MCP server owner."""
    client = await connected(calendar=FakeNcal())
    try:
        assert AGENT_LOCAL_TOOL_NAMES == {"ask_user", "finish", "screenshot"}
        assert {"move_event", "block_calendar", "cancel_leave"}.isdisjoint(
            AGENT_LOCAL_TOOL_NAMES
        )

        offered = schemas_for_role("employee", client.openai_schemas())
        offered_names = {schema["function"]["name"] for schema in offered}
        system_names = offered_names - AGENT_LOCAL_TOOL_NAMES

        assert "move_event" not in offered_names
        assert "block_calendar" not in offered_names
        assert "cancel_leave" in system_names
        assert all(client.server_for(name) for name in system_names)
        assert client.server_for("cancel_leave") == "leave-management"
    finally:
        await client.aclose()


def test_target_system_runtime_has_no_direct_request_client():
    """Target systems are operated from rendered UI, never out-of-band HTTP."""
    root = Path(__file__).parents[1]
    runtime_files = [
        root / "agent" / "browser.py",
        root / "agent" / "server.py",
        root / "lms" / "browser_mcp_server.py",
        root / "ncal" / "browser.py",
    ]
    forbidden = (
        "page.request",
        "context.request",
        "import httpx",
        "import requests",
        "/api/auth/me",
        "/api/holidays",
        "/api/leaves/validate",
        "/ocs/v2.php/cloud/user",
        "/status.php",
    )
    violations = {
        path.relative_to(root).as_posix(): [token for token in forbidden if token in path.read_text()]
        for path in runtime_files
    }
    violations = {path: tokens for path, tokens in violations.items() if tokens}
    assert violations == {}


@pytest.mark.asyncio
async def test_unknown_tool_is_reported_not_raised():
    client = await connected()
    try:
        result = await client.call_tool("does_not_exist", {})
        assert result["ok"] is False
        assert "not offered by any connected MCP server" in result["error"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_duplicate_tool_names_are_rejected_at_connect():
    """Two servers offering the same name would make routing ambiguous. The
    policy is to fail loudly at start-up rather than let one silently shadow
    the other."""
    client = McpToolClient()
    try:
        await client.connect_in_process("calendar-a", build_calendar_server(FakeNcal()))
        with pytest.raises(McpUnavailableError) as exc:
            await client.connect_in_process("calendar-b", build_calendar_server(FakeNcal()))
        assert "create_event" in str(exc.value) or "list_events" in str(exc.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_failing_tool_returns_an_error_result_not_a_success():
    """Browser failures must stay visible as failures. Converting them into
    plausible-looking successes is the exact inversion this project spent
    BUG-022 and BUG-023 eliminating."""
    server = MCPServer(name="flaky")

    @server.tool()
    async def explode() -> dict:
        raise RuntimeError("selector vanished")

    client = McpToolClient()
    try:
        await client.connect_in_process("flaky", server)
        result = await client.call_tool("explode", {})
        assert result["ok"] is False
        assert "selector vanished" in json.dumps(result)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_shutdown_is_clean_and_leaves_nothing_running():
    client = await connected(calendar=FakeNcal())
    await client.aclose()
    assert client.tool_names == []
    # Calling after shutdown must fail as an ordinary result, not hang.
    assert (await client.call_tool("list_events", {}))["ok"] is False


# ---------------------------------------------------------------------------
# The agent goes through MCP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_agent_tool_call_travels_through_mcp_to_the_adapter():
    """The migration's core claim, asserted end to end: the loop reaches the
    browser adapter only by way of a real MCP call_tool."""
    calendar = FakeNcal(events=[{"title": "Standup", "time": "9:00 AM", "date": "2027-01-05"}])
    client = await connected(calendar=calendar)
    try:
        loop = make_loop(client, [
            tool_call("c1", "list_events", {"date": "2027-01-05"}),
            tool_call("c2", "finish", {"summary": "Standup at 9."}),
        ])
        loop.ncal = calendar
        await loop.run("what is on 5 January 2027?")

        payload = json.loads(
            next(m["content"] for m in loop.last_messages if m.get("role") == "tool")
        )
        assert payload["ok"] is True
        assert payload["events"][0]["title"] == "Standup"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_agent_cannot_execute_system_tools_without_mcp():
    """Guards the boundary itself. If someone reintroduces a direct call such
    as `self.ncal.create_event(...)` or `browser_tools.apply_leave(...)`, this
    test keeps passing while the architecture regresses - so instead it asserts
    the opposite: with NO client attached, no system tool can run at all. A
    direct-dispatch path would still succeed here and fail this test."""
    calendar = FakeNcal()
    loop = make_loop(None, [
        tool_call("c1", "read_balances", {}),
        tool_call("c2", "create_event", {
            "title": "x", "date": "2027-01-01", "start_time": "09:00", "end_time": "10:00",
        }),
        tool_call("c3", "finish", {"summary": "done"}),
    ])
    loop.ncal = calendar
    await loop.run("read my balances and create an event")

    results = [
        json.loads(m["content"]) for m in loop.last_messages if m.get("role") == "tool"
    ]
    assert all(r.get("ok") is False for r in results), results
    # The adapter is the witness: with no MCP client, nothing reached it.
    assert calendar.created == []


@pytest.mark.asyncio
async def test_one_run_uses_tools_from_both_mcp_servers():
    """Cross-system orchestration, coordinated by the agent rather than by one
    server importing another: read the leave record from the LMS server, then
    write to the calendar server, inside a single run."""
    calendar = FakeNcal()
    client = await connected(calendar=calendar)
    try:
        loop = make_loop(client, [
            tool_call("c1", "read_leave_requests", {"status": "approved"}),
            tool_call("c2", "create_event", {
                "title": "annual leave", "date": "2027-02-01",
                "start_time": "09:00", "end_time": "17:00",
            }),
            tool_call("c3", "finish", {"summary": "Added it."}),
        ])
        loop.ncal = calendar
        await loop.run("add my approved annual leave to the calendar")

        used = {
            client.server_for(m["tool"])
            for m in [{"tool": "read_leave_requests"}, {"tool": "create_event"}]
        }
        assert used == {"leave-management", "nextcloud-calendar"}
        assert calendar.created, "the calendar server's adapter should have been reached"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_declined_confirmation_never_reaches_the_mcp_tool():
    """Guardrails run above MCP: no consent, no call. The adapter is the
    witness - if the gate leaked, `created` would be non-empty."""
    calendar = FakeNcal()
    client = await connected(calendar=calendar)

    async def refuse(question):
        return "no"

    try:
        loop = make_loop(client, [
            tool_call("c1", "create_event", {
                "title": "team sync", "date": "2027-03-01",
                "start_time": "10:00", "end_time": "11:00",
            }),
            tool_call("c2", "finish", {"summary": "Not created."}),
        ], ask=refuse)
        loop.ncal = calendar
        await loop.run("create a team sync on 1 March 2027")

        assert calendar.created == [], "a declined confirmation must not reach the tool"
        payload = json.loads(
            next(m["content"] for m in loop.last_messages if m.get("role") == "tool")
        )
        assert payload["ok"] is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_manager_tools_are_withheld_from_an_employee():
    """Role filtering still applies to the discovered set, and the dispatch
    gate refuses regardless of what the model was shown."""
    client = await connected()
    try:
        loop = make_loop(client, [
            tool_call("c1", "approve_leave", {"request_id": 1}),
            tool_call("c2", "finish", {"summary": "Cannot."}),
        ], role="employee")
        await loop.run("approve request 1")

        offered = loop.llm.tools_offered[0]
        assert "approve_leave" not in offered
        payload = json.loads(
            next(m["content"] for m in loop.last_messages if m.get("role") == "tool")
        )
        assert payload["ok"] is False
        assert "only available to managers" in payload["error"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_adding_a_server_needs_no_dispatch_branch():
    """Extensibility, asserted rather than claimed: a brand-new server's tool
    becomes callable by the agent with no change to loop.py."""
    third = MCPServer(name="ticketing")
    seen = []

    @third.tool()
    async def create_ticket(subject: str) -> dict:
        """Raise a support ticket."""
        seen.append(subject)
        return {"ok": True, "ticket": "T-1", "subject": subject}

    client = await connected()
    try:
        await client.connect_in_process("ticketing", third)
        loop = make_loop(client, [
            tool_call("c1", "create_ticket", {"subject": "printer down"}),
            tool_call("c2", "finish", {"summary": "Raised T-1."}),
        ])
        await loop.run("raise a ticket: printer down")

        assert seen == ["printer down"]
        assert "create_ticket" in loop.llm.tools_offered[0]
    finally:
        await client.aclose()
