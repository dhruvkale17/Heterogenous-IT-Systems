"""FastAPI orchestrator: serves the console UI and drives one browser-agent
session per WebSocket connection.

Protocol (JSON frames over /ws):
  client -> server: {"type": "task", "text": "...", "force_reauth": bool}
  client -> server: {"type": "reply", "text": "..."}   (answers an ask_user prompt)
  server -> client: trace events, shaped like agent.events.TraceEvent
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

load_dotenv()

from .browser import AgentBrowser, AuthTimeoutError  # noqa: E402
from .events import ERROR, EventEmitter  # noqa: E402
from .loop import AgentLoop  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TRACES_DIR = ROOT / "traces"
STORAGE_STATE_PATH = ROOT / "agent" / ".storage" / "storage_state.json"
CONSOLE_HTML = Path(__file__).resolve().parent / "console" / "index.html"

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = f"http://localhost:{os.getenv('LMS_API_PORT', '8010')}"
AUTH_TIMEOUT = int(os.getenv("AUTH_TIMEOUT_SECONDS", "180"))
NEXTCLOUD_URL = os.getenv("NEXTCLOUD_URL", "http://localhost:8080")

app = FastAPI(title="Browser Agent Console")
TRACES_DIR.mkdir(exist_ok=True)
app.mount("/traces", StaticFiles(directory=str(TRACES_DIR)), name="traces")


@app.get("/")
def index():
    return FileResponse(str(CONSOLE_HTML))


@app.get("/api/health")
def health():
    return {"ok": True}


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
            try:
                if self.browser is None:
                    self.browser = AgentBrowser(WEB_URL, STORAGE_STATE_PATH)
                    await self.browser.start()

                me = await self.browser.ensure_authenticated(
                    emitter, API_URL, force=force_reauth, timeout_seconds=AUTH_TIMEOUT
                )

                loop = AgentLoop(
                    page=self.browser.page,
                    emitter=emitter,
                    ask_user=self.ask_user,
                    user_name=me["full_name"],
                    user_role=me["role"],
                    screenshots_dir=TRACES_DIR / run_id / "screenshots",
                    ncal_base_url=NEXTCLOUD_URL,
                )
                await loop.run(text)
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
