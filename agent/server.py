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
import time
import uuid
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from playwright.async_api import Browser, async_playwright

load_dotenv()

from lms.browser_mcp_server import build_server as build_lms_server  # noqa: E402
from ncal.browser import NextcloudBrowser  # noqa: E402
from ncal.browser_mcp_server import build_server as build_calendar_server  # noqa: E402

from .browser import AgentBrowser, AuthTimeoutError  # noqa: E402
from .events import AUTH_OK, AWAITING_AUTH, ERROR, USER_MESSAGE, EventEmitter  # noqa: E402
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
# A window is shown only while a human is signing in; the task itself runs with
# nothing drawn. Set BROWSER_HEADLESS=0 to watch the agent work - which is most
# of the demo, so that is a real reason and not merely a debug switch.
HEADLESS = os.getenv("BROWSER_HEADLESS", "1").strip().lower() not in ("0", "false", "no")
NEXTCLOUD_URL = os.getenv("NEXTCLOUD_URL", "http://localhost:8080")

app = FastAPI(title="Browser Agent Console")
TRACES_DIR.mkdir(exist_ok=True)
app.mount("/traces", StaticFiles(directory=str(TRACES_DIR)), name="traces")
FEATURE_DIR.mkdir(exist_ok=True)
app.mount("/static/v2", StaticFiles(directory=str(FEATURE_DIR)), name="feature")


@app.middleware("http")
async def _no_stale_console(request, call_next):
    """Make the console revalidate instead of trusting its cache.

    StaticFiles sends an ETag and Last-Modified but no Cache-Control, so a
    browser is free to reuse app.js heuristically without asking. That is how a
    fixed console keeps looking broken: the server was grouping conversations
    correctly and the page was still running the previous build, rendering one
    chat per prompt. Revalidation is nearly free here - the ETag turns it into
    a 304 - and this is a development console whose assets change constantly.
    """
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/v2") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.get("/")
def index():
    return FileResponse(str(CONSOLE_HTML))


@app.get("/v2")
def index_v2():
    """Serve the console with its assets versioned by their modification time.

    A no-cache header only helps a browser that asks. One that has already
    cached app.js under a heuristic freshness lifetime will not ask, and keeps
    running an old console against a fixed server - which is exactly how the
    conversation grouping kept looking broken after it worked. Stamping the
    mtime into the URL sidesteps caching entirely: a changed file is a
    different URL, so there is nothing to revalidate and nothing to get wrong.

    Only the HTML has to be fetched fresh for this to work, and browsers
    revalidate the top-level document on an ordinary reload.
    """
    html = (FEATURE_DIR / "index.html").read_text()
    for asset in ("app.js", "styles.css"):
        try:
            version = int((FEATURE_DIR / asset).stat().st_mtime)
        except OSError:
            continue
        html = html.replace(f"/static/v2/{asset}", f"/static/v2/{asset}?v={version}")
    return HTMLResponse(html)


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
    title = outcome = conversation_id = None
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
                    conversation_id = payload.get("conversation_id")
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
        # None for runs recorded before conversations had an identity; the
        # console falls back to showing those on their own, which is what they
        # were.
        "conversation_id": conversation_id,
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


# How long a pause ends a sitting, for runs from before conversations had an
# identity. Long enough to cover reading an answer and typing the next prompt,
# short enough that this evening is not joined to this morning.
LEGACY_CONVERSATION_GAP = int(os.getenv("LEGACY_CONVERSATION_GAP_SECONDS", "1800"))


def _conversations(limit: int = 50) -> list:
    """The session list as conversations, each holding the runs it contains.

    A run is still the unit of execution - its own trace, its own replay, its
    own cost. A conversation is the unit the human recognises: several prompts
    they typed in one sitting, which the model itself now treats as one thread.
    Listing runs was listing the machine's unit rather than theirs.

    Runs recorded before conversations had an identity carry no
    `conversation_id`. Each becomes a conversation of one, which is exactly
    what it was - nothing is invented and no old run is stitched to another.
    """
    rows = []
    for path in TRACES_DIR.glob("*.jsonl"):
        row = _summarize_trace(path)
        if row:
            rows.append(row)
    rows.sort(key=lambda r: r["started_at"])

    # Runs recorded before conversations had an identity are grouped by when
    # they happened instead. A conversation is a sitting, and a sitting shows
    # up in the timestamps: prompts minutes apart, then a long gap. This is
    # inferred, not recorded - so it is done here, at read time, and nothing is
    # written back into a trace. A trace says what happened; it must not be
    # edited later to say what we now wish it had said.
    legacy_keys: dict = {}
    previous_end = None
    current_key = None
    for row in rows:
        if row.get("conversation_id"):
            previous_end = None       # a real conversation breaks the run of legacy ones
            current_key = None
            continue
        start = row["started_at"] or 0
        same_sitting = (
            previous_end is not None
            and start - previous_end <= LEGACY_CONVERSATION_GAP
        )
        if not same_sitting:
            current_key = f"run:{row['id']}"
        legacy_keys[row["id"]] = current_key
        previous_end = row["ended_at"] or start

    grouped: dict = {}
    for row in rows:
        key = row.get("conversation_id") or legacy_keys.get(row["id"]) or f"run:{row['id']}"
        conv = grouped.setdefault(
            key,
            {
                "id": key,
                "conversation_id": row.get("conversation_id"),
                # The first thing asked names the thread, the way it does in
                # every chat application - not the most recent, which would
                # rename a conversation under the user as they used it.
                "title": row["title"],
                "started_at": row["started_at"],
                "ended_at": row["ended_at"],
                "runs": [],
                "steps": 0,
                "tokens": 0,
                "status": "ok",
            },
        )
        conv["runs"].append(row)
        conv["ended_at"] = max(conv["ended_at"] or 0, row["ended_at"] or 0)
        conv["steps"] += row.get("steps") or 0
        conv["tokens"] += row.get("tokens") or 0
        if row.get("status") == "failed":
            conv["status"] = "failed"

    out = sorted(grouped.values(), key=lambda c: c["ended_at"] or 0, reverse=True)
    return out[:limit]


@app.get("/api/conversations")
def list_conversations(limit: int = 50):
    return {"conversations": _conversations(limit)}


def _runs_in_conversation(conversation_id: str) -> list:
    for conv in _conversations(limit=10_000):
        if conv["id"] == conversation_id:
            return conv["runs"]
    return []


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str):
    """Every event in the conversation, oldest run first.

    Concatenated rather than merged: each run's events stay in their own order
    and keep their own sequence numbers, so a replayed conversation shows the
    same turns, in the same shape, as when they were live.
    """
    runs = _runs_in_conversation(conversation_id)
    if not runs:
        raise HTTPException(status_code=404, detail="No such conversation")
    events = []
    for run in runs:
        events.extend(get_session(run["id"])["events"])
    return {"id": conversation_id, "runs": [r["id"] for r in runs], "events": events}


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str):
    """Remove a whole conversation - every run in it."""
    runs = _runs_in_conversation(conversation_id)
    if not runs:
        raise HTTPException(status_code=404, detail="No such conversation")
    for run in runs:
        delete_session(run["id"])
    return {"deleted": conversation_id, "runs": [r["id"] for r in runs]}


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


CONVERSATION_PATH = ROOT / "agent" / ".storage" / "conversation.json"
# A conversation older than this is not the one the user is still having. Four
# hours by default: long enough to survive lunch and a server restart, short
# enough that yesterday's leave requests do not silently become the referent of
# "cancel that one".
CONVERSATION_MAX_AGE = int(os.getenv("AGENT_CONVERSATION_MAX_AGE_SECONDS", "14400"))


class Conversation:
    """What has been said, kept across WebSocket connections and restarts.

    It used to live on ConnectionSession, which meant it died whenever the
    socket did - a page reload, a dropped connection, or a server restart. The
    user hit exactly that: a leave was applied, the server was restarted to ship
    a fix, and the next message ("cancel this leave") arrived in a run that had
    never heard of it, so the agent asked for a request id (trace
    56fa11a732e5). From the chat window nothing had happened in between, which
    is what made it look like the memory simply did not work.

    Module-level rather than per-connection because this is a single-user
    prototype: one person, one conversation, however many times they reload the
    page. Persisted because a restart is invisible from the chat window and
    should not quietly change what the agent knows.
    """

    HISTORY_TASKS = int(os.getenv("AGENT_HISTORY_TASKS", "6"))

    def __init__(self) -> None:
        self.history: list[dict] = []
        self.user_texts: list[str] = []
        # Every task still gets its own run_id and its own trace - that is what
        # the replay, the ledger and the cost meter are built on. This is the
        # thread they hang from, so the console can show one conversation
        # instead of N unrelated chats. Before conversation memory existed the
        # two were the same thing; they are not any more.
        self.id: str = uuid.uuid4().hex[:12]
        self._load()

    def _load(self) -> None:
        if not CONVERSATION_PATH.exists():
            return
        try:
            data = json.loads(CONVERSATION_PATH.read_text())
            if time.time() - float(data.get("saved_at", 0)) > CONVERSATION_MAX_AGE:
                return  # too old to still be "this conversation"
            self.history = list(data.get("history") or [])
            self.user_texts = list(data.get("user_texts") or [])
            self.id = data.get("id") or self.id
        except Exception:
            # A corrupt file is not worth failing to start over.
            self.history, self.user_texts = [], []

    def _save(self) -> None:
        try:
            CONVERSATION_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONVERSATION_PATH.write_text(
                json.dumps(
                    {
                        "saved_at": time.time(),
                        "id": self.id,
                        "history": self.history,
                        "user_texts": self.user_texts,
                    }
                )
            )
        except Exception:
            pass  # losing continuity is bad; failing the task over it is worse

    def remember(self, task: str, answer: Optional[str], loop_user_texts: list) -> None:
        """Fold one finished task into the conversation.

        Two messages per task, oldest dropped past HISTORY_TASKS. Whole (task,
        answer) couples, never a partial one: the alternative - replaying the
        transcript - would have to trim mid-run to fit a budget, and cutting
        between an assistant message holding tool_calls and the tool messages
        answering it produces a request the provider rejects.

        `loop_user_texts` is everything the human typed during the run, which
        starts with what was already passed in; only the tail is new.
        """
        self.history.append({"role": "user", "content": task})
        self.history.append({"role": "assistant", "content": answer or "(no answer)"})
        del self.history[: max(0, len(self.history) - 2 * self.HISTORY_TASKS)]
        # Every word the human typed, including their replies to ask_user - the
        # grounding gate needs the literal wording, and a reason given during a
        # confirmation is still theirs.
        self.user_texts.extend(loop_user_texts[len(self.user_texts):])
        self._save()

    def clear(self) -> None:
        """Start a new conversation - a new thread in the console, too."""
        self.history.clear()
        self.user_texts.clear()
        self.id = uuid.uuid4().hex[:12]
        self._save()


CONVERSATION = Conversation()


class ConnectionSession:
    """One browser + one pending-question slot per WebSocket connection.

    This is a single-user prototype - each browser tab that opens the
    console gets its own Chromium window. The conversation, by contrast, is
    shared and persisted (see Conversation): reloading the page must not
    erase what was said.
    """

    def __init__(self, websocket: WebSocket):
        self.websocket = websocket
        self.browser: AgentBrowser | None = None
        self._pending_reply: asyncio.Future | None = None
        self._task_lock = asyncio.Lock()
        # The conversation outlives not just a task but this connection - a
        # page reload must not erase what was said. See Conversation.
        self.conversation = CONVERSATION

    async def send(self, event) -> None:
        await self.websocket.send_text(event.to_json())

    async def ask_user(self, question: str) -> str:
        self._pending_reply = asyncio.get_event_loop().create_future()
        try:
            return await self._pending_reply
        finally:
            self._pending_reply = None

    async def _resolve_sign_in(self, emitter: EventEmitter, force: bool) -> dict:
        """Get both systems signed in, showing a window only if a human is needed.

        A visible browser is for one thing: a person typing their own password.
        Everything after that is cookies, so the work itself neither needs to be
        watched nor to occupy the screen. This checks both sessions with nothing
        drawn; if both are live the whole task runs headless, and if either is
        not, a window appears for as long as the sign-in takes and is then
        closed. Verified live: a Nextcloud session established in a headed
        browser still reports OC.currentUser and opens the event editor in a
        fresh headless one.

        Both are resolved HERE, before the MCP servers bind to `page`. They
        capture it, so the browser cannot be swapped afterwards - and a mid-run
        calendar login prompt in a headless browser would be a request nobody
        could answer.
        """
        if not HEADLESS:
            return await self.browser.ensure_authenticated(
                emitter, force=force, timeout_seconds=AUTH_TIMEOUT
            )

        ncal = NextcloudBrowser.from_existing_page(self.browser.page, NEXTCLOUD_URL)
        me = None if force else await self.browser.probe_signed_in()
        calendar_ok = False if force else await ncal.is_signed_in()
        if me is not None and calendar_ok:
            return me

        # Someone has to type. Show them where.
        await self.browser.relaunch(headless=False)
        ncal = NextcloudBrowser.from_existing_page(self.browser.page, NEXTCLOUD_URL)
        try:
            me = await self.browser.ensure_authenticated(
                emitter, force=force, timeout_seconds=AUTH_TIMEOUT
            )
            if not await ncal.is_signed_in():
                await ncal.open_login()
                await emitter.emit(
                    AWAITING_AUTH,
                    {
                        "message": (
                            "Waiting for you to sign in to Nextcloud in the browser "
                            "window that just opened…"
                        ),
                        "timeout_seconds": AUTH_TIMEOUT,
                    },
                )
                if await ncal.wait_until_signed_in(AUTH_TIMEOUT):
                    await emitter.emit(AUTH_OK, {"system": "Nextcloud Calendar"})
                # A calendar sign-in the human skips is not fatal: the leave
                # gate asks again later and reports honestly if it never
                # arrives. The LMS one above is fatal, and raises.
            await self.browser.save_state()
        finally:
            # Back to invisible for the work itself, whatever happened above -
            # including a failed login, so a retried task starts from the same
            # place rather than inheriting a stray window.
            await self.browser.relaunch(headless=True)
        return me

    def new_conversation(self) -> None:
        """Forget what was said, keep the browser session.

        The console's "New task" clears the thread on screen; without this the
        model would still be carrying a conversation the user can no longer
        see, which is worse than having no memory at all.
        """
        self.conversation.clear()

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
            await emitter.emit(
                USER_MESSAGE,
                {"text": text, "conversation_id": self.conversation.id},
            )
            try:
                if self.browser is None:
                    self.browser = AgentBrowser(
                        WEB_URL, STORAGE_STATE_PATH, headless=HEADLESS
                    )
                    await self.browser.start()

                me = await self._resolve_sign_in(emitter, force_reauth)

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
                    answer = await loop.run(
                        text,
                        history=list(self.conversation.history),
                        prior_user_texts=list(self.conversation.user_texts),
                    )

                    # Recorded only after the run, so a task that crashed
                    # cannot leave a half-finished exchange in the history for
                    # the next one to reason from.
                    self.conversation.remember(text, answer, loop.user_texts)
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
            elif msg_type == "new_conversation":
                session.new_conversation()
    except WebSocketDisconnect:
        pass
    finally:
        await session.close()
