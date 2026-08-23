"""FastAPI orchestrator: serves the console UI and drives one browser-agent
session per WebSocket connection.

Protocol (JSON frames over /ws):
  client -> server: {"type": "task", "text": "...", "force_reauth": bool}
  client -> server: {"type": "reply", "text": "..."}   (answers an ask_user prompt)
  server -> client: trace events, shaped like agent.events.TraceEvent
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import Browser, async_playwright

load_dotenv()

from lms.mcp_browser_server import build_server as build_lms_server  # noqa: E402
from ncal.browser import NextcloudBrowser  # noqa: E402
from ncal.mcp_server import build_server as build_calendar_server  # noqa: E402

from .browser import AgentBrowser, AuthTimeoutError  # noqa: E402
from .events import ERROR, USER_MESSAGE, EventEmitter  # noqa: E402
from .loop import AgentLoop  # noqa: E402
from .mcp_client import McpToolClient  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TRACES_DIR = ROOT / "traces"
STORAGE_STATE_PATH = ROOT / "agent" / ".storage" / "storage_state.json"
CONSOLE_HTML = Path(__file__).resolve().parent / "console" / "index.html"
# The newer console lives outside agent/ on purpose: it is an alternative
# front end for the same WebSocket protocol, not a replacement, and both are
# served at once so either can be used without a rebuild or a config change.
FEATURE_DIR = ROOT / "feature"

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
AUTH_TIMEOUT = int(os.getenv("AUTH_TIMEOUT_SECONDS", "180"))
NEXTCLOUD_URL = os.getenv("NEXTCLOUD_URL", "http://localhost:8080")

app = FastAPI(title="Browser Agent Console")
TRACES_DIR.mkdir(exist_ok=True)
app.mount("/traces", StaticFiles(directory=str(TRACES_DIR)), name="traces")
FEATURE_DIR.mkdir(exist_ok=True)
app.mount("/static/v2", StaticFiles(directory=str(FEATURE_DIR)), name="feature")


@app.get("/")
def index():
    return FileResponse(str(CONSOLE_HTML))


@app.get("/v2")
def index_v2():
    return FileResponse(str(FEATURE_DIR / "index.html"))


@app.get("/api/health")
def health():
    return {"ok": True}


# --- session history -------------------------------------------------------
#
# Each run already writes traces/{run_id}.jsonl. These endpoints read that
# directory back so a past run can be listed and reopened, rather than the
# console only ever knowing about the conversation in front of it.


def _summarize_trace(path: Path) -> Optional[dict]:
    """Reduce one trace file to the row the session list needs.

    Reads the whole file rather than the first line or two: the title comes
    from the head and the outcome and cost from the tail, and a run is only
    worth listing if it got far enough to have either.
    """
    title = outcome = None
    started = ended = None
    usage: dict = {}
    steps = 0
    failed = False

    try:
        with path.open() as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a run killed mid-write leaves a partial line
                kind, payload = event.get("type"), event.get("payload") or {}
                ts = event.get("ts")
                if started is None:
                    started = ts
                ended = ts or ended
                if kind == USER_MESSAGE and not title:
                    title = (payload.get("text") or "").strip()
                elif kind == "tool_call":
                    steps += 1
                elif kind == "final":
                    outcome = (payload.get("text") or payload.get("summary") or "").strip()
                    usage = payload.get("usage") or {}
                elif kind == "error":
                    failed = True
    except OSError:
        return None

    if started is None:
        return None
    return {
        "id": path.stem,
        # Traces written before user_message existed have no request to show;
        # the outcome is a better fallback than a bare id.
        "title": title or (outcome[:80] if outcome else "Untitled run"),
        "started_at": started,
        "ended_at": ended,
        "steps": steps,
        "tokens": usage.get("total") or 0,
        "status": "error" if failed else ("done" if outcome else "incomplete"),
    }


@app.get("/api/sessions")
def list_sessions(limit: int = 50):
    rows = []
    for path in TRACES_DIR.glob("*.jsonl"):
        row = _summarize_trace(path)
        if row:
            rows.append(row)
    rows.sort(key=lambda r: r["started_at"], reverse=True)
    return {"sessions": rows[:limit]}


def _trace_path(run_id: str) -> Path:
    """Resolve a run id to its trace file, refusing anything that escapes.

    The id arrives from a URL, so a stem carrying path separators must not be
    able to reach outside the traces directory - especially now that one of
    these endpoints deletes.
    """
    path = (TRACES_DIR / f"{Path(run_id).name}.jsonl").resolve()
    if not str(path).startswith(str(TRACES_DIR.resolve())) or not path.exists():
        raise HTTPException(status_code=404, detail=f"No such session: {run_id}")
    return path


@app.get("/api/systems")
async def systems():
    """Check each target by loading its normal web UI in Playwright.

    This deliberately does not ping an API/status endpoint. A login page is a
    healthy result: this is reachability, not authentication, and the agent's
    real headed session performs the human sign-in when a task starts.
    """
    checks = [
        ("lms", "Leave Management", f"{WEB_URL}/login"),
        ("calendar", "Calendar", f"{NEXTCLOUD_URL}/apps/calendar"),
    ]

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except Exception as exc:
            return {
                "systems": [
                    {
                        "key": key,
                        "label": label,
                        "ok": False,
                        "detail": f"Browser check failed: {type(exc).__name__}",
                    }
                    for key, label, _ in checks
                ]
            }
        try:
            out = await asyncio.gather(
                *(_check_visible_ui(browser, key, label, url) for key, label, url in checks)
            )
        finally:
            await browser.close()
    return {"systems": out}


async def _check_visible_ui(browser: Browser, key: str, label: str, url: str) -> dict:
    """Load one ordinary browser page and require visible body content."""
    page = await browser.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=8_000)
        body = page.locator("body")
        await body.wait_for(state="visible", timeout=3_000)
        text = (await body.inner_text()).strip()
        if not text:
            raise RuntimeError("page rendered no visible text")
        return {"key": key, "label": label, "ok": True, "detail": "Web UI loaded"}
    except Exception as exc:
        return {
            "key": key,
            "label": label,
            "ok": False,
            "detail": f"{type(exc).__name__}: UI did not load",
        }
    finally:
        await page.close()


@app.delete("/api/sessions/{run_id}")
def delete_session(run_id: str):
    """Remove one stored run: its trace and any screenshots it captured."""
    path = _trace_path(run_id)
    path.unlink()
    shots = TRACES_DIR / Path(run_id).name
    if shots.is_dir():
        shutil.rmtree(shots, ignore_errors=True)
    return {"deleted": run_id}


@app.get("/api/sessions/{run_id}")
def get_session(run_id: str):
    path = _trace_path(run_id)
    events = []
    with path.open() as fh:
        for line in fh:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {"id": run_id, "events": events}


class ConnectionSession:
    """One browser + one pending-question slot per WebSocket connection.

    This is a single-user prototype - each browser tab that opens the
    console gets its own Chromium window and its own conversation.
    """

    def __init__(self, websocket: WebSocket):
        self.websocket = websocket
        self.browser: AgentBrowser | None = None
        self._pending_reply: asyncio.Future | None = None
        self._task_lock = asyncio.Lock()

    async def send(self, event) -> None:
        await self.websocket.send_text(event.to_json())

    async def ask_user(self, question: str) -> str:
        self._pending_reply = asyncio.get_event_loop().create_future()
        try:
            return await self._pending_reply
        finally:
            self._pending_reply = None

    def resolve_reply(self, text: str) -> bool:
        if self._pending_reply and not self._pending_reply.done():
            self._pending_reply.set_result(text)
            return True
        return False

    async def run_task(self, text: str, force_reauth: bool) -> None:
        async with self._task_lock:
            run_id = uuid.uuid4().hex[:12]
            emitter = EventEmitter(run_id, TRACES_DIR, sink=self.send)
            # First event in every trace, so a stored run carries what was
            # asked and not merely what was done - that is what gives the
            # session list a title.
            await emitter.emit(USER_MESSAGE, {"text": text})
            try:
                if self.browser is None:
                    self.browser = AgentBrowser(WEB_URL, STORAGE_STATE_PATH)
                    await self.browser.start()

                me = await self.browser.ensure_authenticated(
                    emitter, force=force_reauth, timeout_seconds=AUTH_TIMEOUT
                )

                # Bring up the MCP layer for this run, bound to the browser
                # session the human just authenticated. Both servers run in
                # this process and share that one page - see
                # agent/mcp_client.py for why the transport is in-process
                # rather than stdio.
                ncal = NextcloudBrowser.from_existing_page(self.browser.page, NEXTCLOUD_URL)
                mcp_client = McpToolClient()
                try:
                    await mcp_client.connect_in_process(
                        "leave-management",
                        build_lms_server(self.browser.page),
                    )
                    await mcp_client.connect_in_process(
                        "nextcloud-calendar",
                        build_calendar_server(
                            ncal, artifact_dir=TRACES_DIR / run_id / "diagnostics"
                        ),
                    )

                    loop = AgentLoop(
                        page=self.browser.page,
                        emitter=emitter,
                        ask_user=self.ask_user,
                        user_name=me["full_name"],
                        user_role=me["role"],
                        screenshots_dir=TRACES_DIR / run_id / "screenshots",
                        ncal_base_url=NEXTCLOUD_URL,
                        mcp_client=mcp_client,
                    )
                    await loop.run(text)
                finally:
                    await mcp_client.aclose()
            except AuthTimeoutError as e:
                await emitter.emit(ERROR, {"message": str(e)})
            except Exception as e:  # keep the socket alive even if a run blows up
                await emitter.emit(ERROR, {"message": f"Unexpected error: {e}"})

    async def close(self) -> None:
        if self.browser:
            await self.browser.stop()


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    session = ConnectionSession(websocket)
    try:
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")
            if msg_type == "task":
                asyncio.create_task(session.run_task(msg.get("text", ""), bool(msg.get("force_reauth"))))
            elif msg_type == "reply":
                session.resolve_reply(msg.get("text", ""))
    except WebSocketDisconnect:
        pass
    finally:
        await session.close()
