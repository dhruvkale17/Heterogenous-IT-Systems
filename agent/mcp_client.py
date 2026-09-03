"""MCP client: the agent's only route to its tools.

Every tool the agent calls now travels the Model Context Protocol - initialize
handshake, `list_tools` discovery, `call_tool` invocation - rather than being a
Python function the loop happens to import. That matters for three reasons:

1. **Tools are discovered, not hand-registered.** The dispatch table that used
   to live in `loop.py` was written three times over (JSON schema, if/elif
   branch, gate method) and drifted: `ncal/browser_mcp_server.py` was missing
   `delete_event` for two days because nobody updated the third copy.
2. **Adding a system stops meaning "edit the core".** A new system is a new
   server registered here; the loop does not change.
3. **The same servers serve external clients.** What the agent calls and what
   Claude Desktop calls are now provably the same tools, not two code paths
   that resemble each other.

**Transport: in-memory streams, in one process.** This is the real protocol
over `mcp.shared.memory.create_client_server_memory_streams`, not a mock - the
same `ClientSession` and JSON-RPC message flow a stdio client uses. It is not a
process boundary, and that is deliberate: the servers must share the single
headed browser window the human signs into. Subprocess transport would give
each server its own browser, so the user would sign in once per system and the
SSO session that covers both would be lost (ADR-004). `connect_stdio` can be
added alongside `connect_in_process` when a system genuinely warrants isolation
- nothing above this class would change.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

from mcp.client.session import ClientSession
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams


class McpUnavailableError(RuntimeError):
    """The agent could not reach a server it depends on."""


class McpToolClient:
    """Owns connections to every MCP server the agent uses.

    One instance per agent session. `connect_in_process` may be called several
    times, once per system; `call_tool` then routes by tool name using what the
    servers reported at discovery.
    """

    def __init__(self) -> None:
        self._sessions: Dict[str, ClientSession] = {}       # server name -> session
        self._routes: Dict[str, str] = {}                   # tool name -> server name
        self._catalogue: Dict[str, Dict[str, Any]] = {}     # tool name -> descriptor
        self._tasks: List[asyncio.Task] = []
        self._stack: List[Any] = []                          # open async contexts, closed in reverse

    # -- lifecycle ---------------------------------------------------------

    async def connect_in_process(self, name: str, server: MCPServer) -> List[str]:
        """Serve `server` in this process and connect a client to it.

        Returns the tool names discovered, so a caller can log or assert on the
        surface it actually got rather than the one it expected.
        """
        streams_ctx = create_client_server_memory_streams()
        (client_read, client_write), (server_read, server_write) = await streams_ctx.__aenter__()
        self._stack.append(streams_ctx)

        low = server._lowlevel_server
        # raise_exceptions=False: a failing tool must come back to the agent as
        # a result it can reason about, exactly as a remote server would answer,
        # not kill the server task.
        self._tasks.append(
            asyncio.create_task(
                low.run(server_read, server_write, low.create_initialization_options()),
                name=f"mcp-server:{name}",
            )
        )

        session_ctx = ClientSession(client_read, client_write)
        session = await session_ctx.__aenter__()
        self._stack.append(session_ctx)
        await session.initialize()

        discovered = await session.list_tools()
        self._sessions[name] = session
        for tool in discovered.tools:
            if tool.name in self._routes:
                raise McpUnavailableError(
                    f"Tool '{tool.name}' is exposed by both '{self._routes[tool.name]}' and "
                    f"'{name}'. Tool names are the agent's routing key and must be unique."
                )
            self._routes[tool.name] = name
            self._catalogue[tool.name] = {
                "name": tool.name,
                "description": tool.description or "",
                # This SDK exposes snake_case fields; getattr keeps the client
                # working against either naming without a version pin.
                "input_schema": (
                    getattr(tool, "input_schema", None)
                    or getattr(tool, "inputSchema", None)
                    or {"type": "object", "properties": {}}
                ),
            }
        return [t.name for t in discovered.tools]

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for ctx in reversed(self._stack):
            try:
                await ctx.__aexit__(None, None, None)
            except Exception:
                pass
        self._tasks.clear()
        self._stack.clear()
        self._sessions.clear()
        # Routing and catalogue go too. Left behind, they would still advertise
        # tools whose session is gone, and call_tool would raise a KeyError
        # reaching for it instead of returning the ordinary "not offered"
        # result the agent knows how to handle.
        self._routes.clear()
        self._catalogue.clear()

    # -- discovery ---------------------------------------------------------

    @property
    def tool_names(self) -> List[str]:
        return sorted(self._routes)

    def server_for(self, tool: str) -> Optional[str]:
        return self._routes.get(tool)

    def descriptor(self, tool: str) -> Optional[Dict[str, Any]]:
        return self._catalogue.get(tool)

    def openai_schemas(self, allow: Optional[set] = None) -> List[Dict[str, Any]]:
        """The discovered tools, shaped for an OpenAI-compatible `tools` array.

        Built from what the servers actually advertise, so the model can never
        be offered a tool that no server implements - the failure mode a
        hand-maintained schema list invites.
        """
        out = []
        for name in sorted(self._catalogue):
            if allow is not None and name not in allow:
                continue
            spec = self._catalogue[name]
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec["name"],
                        "description": spec["description"],
                        "parameters": spec["input_schema"],
                    },
                }
            )
        return out

    # -- invocation --------------------------------------------------------

    async def call_tool(self, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke `tool` over MCP and return its result as a plain dict.

        Never raises for a tool-level failure: the agent's whole error strategy
        is to feed a readable `{"ok": false, "error": ...}` back to the model so
        it can correct itself, and a raised exception would bypass that.
        """
        server = self._routes.get(tool)
        if server is None:
            return {
                "ok": False,
                "error": (
                    f"'{tool}' is not offered by any connected MCP server. "
                    f"Available: {', '.join(self.tool_names) or 'none'}."
                ),
            }

        try:
            result = await self._sessions[server].call_tool(tool, arguments)
        except Exception as exc:  # transport or protocol failure, not a tool failure
            return {"ok": False, "error": f"MCP call to '{tool}' failed: {type(exc).__name__}: {exc}"}

        return _unwrap(result, tool)


def _unwrap(result: Any, tool: str) -> Dict[str, Any]:
    """Turn a CallToolResult into the dict shape the agent's gates expect.

    Servers may answer with structured content or with text; both are
    normalised here so no caller has to care which.
    """
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        text = _first_text(result) or "unknown error"
        return {"ok": False, "error": text}

    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        # MCPServer wraps a non-dict return (a list, say) under "result".
        if set(structured.keys()) == {"result"}:
            inner = structured["result"]
            return inner if isinstance(inner, dict) else {"ok": True, "result": inner}
        return structured

    text = _first_text(result)
    if text:
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {"ok": True, "result": parsed}
        except json.JSONDecodeError:
            return {"ok": True, "result": text}
    return {"ok": True}


def _first_text(result: Any) -> Optional[str]:
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            return text
    return None
