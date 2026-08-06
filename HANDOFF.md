# Handoff — pick up here

Last updated: **2026-08-06**

Read this first, then [ARCHITECTURE.md](ARCHITECTURE.md) for how the system works
and [BUGS.md](BUGS.md) for why the guardrails exist.

---

## 1. What this project is, in one paragraph

A conversational agent that operates a leave management system **through a real
browser** — a Chromium window opens, the human signs in themselves, and the
agent then clicks and types in the live React app to apply for or cancel leave.
It runs on a **local 7B model** via LM Studio. Everything the agent does streams
into a Claude-Code-style trace panel. There is now also an **MCP server** exposing
the same business logic directly, as a second integration path.

---

## 2. Start everything

```bash
cd "/Users/dhruvkale/Downloads/RPTU /BrowserAgentDSA"
./run.sh
```

Or individually (what was actually used this session):

```bash
# LMS API :8010
LMS_SECRET_KEY=dev-secret LMS_DB_URL=sqlite:///./lms.db LMS_WEB_URL=http://localhost:5173 \
  .venv/bin/uvicorn lms.app.main:app --port 8010 --app-dir .

# LMS web :5173
cd web && npm run dev -- --port 5173

# Agent console :8100
LMS_WEB_URL=http://localhost:5173 LMS_API_PORT=8010 \
  .venv/bin/uvicorn agent.server:app --port 8100 --app-dir .
```

**Prerequisites:** LM Studio serving on `:1234` with `qwen2.5-7b-instruct-1m`
loaded, and `playwright install chromium` already run.

Console: **http://localhost:8100** · Demo logins: `alice@corp.com` /
`bob@corp.com` / `maya@corp.com` (manager), all password `demo1234`.
User ids for MCP tools: **Alice = 2, Bob = 3, Maya = 1**.

---

## 3. Run the tests

```bash
LMS_WEB_URL=http://localhost:5173 LMS_API_URL=http://localhost:8010 \
  .venv/bin/python -m pytest lms/tests tests/ -q
```

**Expect 142 passing.** The LMS API must be running — the browser tests drive
the real app.

> ⚠️ **If tests fail oddly, reset the database first.** Runtime state
> accumulates across many runs and eventually collides with test fixtures:
> ```bash
> rm -f lms.db   # then restart the LMS API
> ```
> This wasted a debugging cycle this session. Verified clean: 3 consecutive
> full-suite runs from a fresh DB, no reset in between.

---

## 4. What happened in the last session

### 4a. Refactor — files 20 → 14 source modules

Consolidated for readability. All 142 tests were run **after every step**;
nothing was left broken at any point.

| Now | Absorbed |
|---|---|
| `agent/browser.py` (425) | `browser.py` + `browser_tools.py` + `testids.py` |
| `agent/prompt.py` (304) | `prompt.py` + `tool_schemas.py` |
| `lms/app/api.py` (398) | 3 routers + `schemas.py` |
| `lms/app/models.py` (106) | `models.py` + `db.py` |

Deleted directories: `agent/tools/`, `lms/app/services/`, `lms/app/routers/`.

Dead code removed: `StepBudgetExceeded`, `USER_MESSAGE`, `format_iso_string`,
and `AgentBrowser.goto_app_page` (a duplicate of `browser_tools.goto_page`).

`_dispatch()` went from 210 lines to a thin router; the apply path is now
`_apply_leave_with_gates()`, explicitly documented as a five-stage pipeline.
Five hand-copied "ask → record → classify" blocks became `_ask()` / `_confirm()`.
`last_user_text` is now a property over `user_texts[-1]` instead of a second
variable maintained in lockstep at five sites.

### 4b. MCP server — new, working

`lms/mcp_server.py` (~250 lines) exposes **10 tools** over the Model Context
Protocol, calling straight into `leave_service` — the same functions the REST
API and the browser agent use, so the rules cannot drift between the three.

Read: `whoami` · `list_leave_types` · `get_balances` · `list_leave_requests` ·
`list_holidays` · `check_leave_request` (dry run) · `list_pending_approvals`
Write: `apply_for_leave` · `cancel_leave_request` · `decide_leave_request`

Verified over the real stdio protocol: listed tools, read live balances, wrote
a real request, approved one as manager, and confirmed the overlap rule still
rejects clashes.

**Registered in Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`,
key `mcpServers.leave-management`; the previous config was backed up alongside it).

> The config's `env` block sets an **absolute** `LMS_DB_URL`. This is essential:
> Claude Desktop spawns the server from its own working directory, and the
> default `sqlite:///./lms.db` is relative, so it silently opened an empty
> database and failed with `no such table: user`.

### 4c. Also fixed

- `test_browser_tools.py` was not rerun-safe (hardcoded dates, no cleanup) — the
  earlier BUG-009 fix only ever covered `test_agent_loop.py`. Leaked pending
  requests across three runs dropped from 10 to 1.
- `_distinct_weekday` test helper could drift into next January, where no
  balances exist, producing `No allocation exists for 2027` — a fixture bug that
  looks exactly like a product bug. Now bounded by 31 December.
- `requirements.txt` was missing `playwright`, `pytest-asyncio`, `websockets`
  and `mcp` — the project would not have rebuilt from scratch. All now pinned.

---

## 5. State of play

### Works ✅

- Human-in-the-loop auth handshake; session reuse for 8h via `storage_state`
- Apply / cancel leave end to end through the real UI, verified against SQLite
- Pre-flight validation — impossible requests rejected *before* any confirmation
- Failure explanations naming every conflicting request, its type, dates, status
- Verified-outcome ledger that corrects the model's false success claims
- Manager approve/reject **in the web UI** and **via MCP**
- MCP server, live and connected to Claude Desktop
- 142 tests, stable across consecutive runs

### Does not work ⚠️

- **The browser agent cannot do manager approvals.** It has 9 tools and none of
  them approve or reject. MCP can; the browser agent can't. Highest-value gap.
- **Tool chaining fails on the 7B.** Asked "show me my leaves" three times, the
  model navigated to the page but never called `read_leave_requests` — it kept
  demanding a request id the user could only get from the list it wouldn't read.
  Partly our design: `goto_page` returns `{ok, page}`, i.e. *navigated*, not
  *what is on the page*.
- **No cross-run memory.** Each chat message starts a fresh `loop.run()` with
  `messages` rebuilt from scratch.
- **Screenshots are human-only** — `llm.py` sends text only, no image blocks.
- **MCP auth is `user_id` passed per call.** Fine for a prototype, wrong for
  production — anyone can pass any id.
- **The model's own voice is hidden** — `thought` events render only in the
  trace panel, never as chat bubbles.

---

## 6. Next steps, roughly in order of value

1. **Add `approve_leave` / `reject_leave` to the browser agent.** Closes the
   biggest functional gap; the API and UI already exist.
2. **Make `goto_page` return the page's data.** Likely fixes the "show me my
   leaves" failure by collapsing a two-step chain the 7B keeps dropping.
   *Try a better model first* — this may not be needed.
3. **Try Qwen3-8B (MLX, 4-bit).** Measured ceiling on this 16GB M3 is ~8B: the
   non-model overhead (macOS + headed Chromium + 3 servers) is **~8.8GB**,
   leaving ~6GB. 12B/14B do not fit while the app runs; 27B (~15.7GB) is off by
   more than 2×. `prism-ml/bonsai-27b` was tried and took **80 seconds to emit
   4 tokens** — unusable, and it is a reasoning model whose `reasoning_content`
   field the loop does not handle.
4. **Observability** — `duration_ms` is in the event schema and rendered by the
   console but never set; `llm.py` discards the `usage` block (token counts);
   there is no run-level manifest. All cheap wins.
5. **Evaluation harness** — `make_loop()` already takes an injectable `llm`, so
   swapping `FakeLLM` for the real client turns the test suite into an eval
   harness. Ground truth is checkable in SQLite, which most agent evals lack.
6. **Second agent backend** (`AGENT_BACKEND=browser|mcp`) — same loop, same local
   model, MCP-backed tools. Lets you run identical tasks down both paths and
   compare. Keeps the browser thesis intact rather than replacing it.

---

## 7. The one thing to understand before changing anything

Every guardrail in `agent/loop.py` exists because of an observed failure, logged
in `BUGS.md` with the trace that caused it and a regression test. The lesson,
learned repeatedly and the hard way:

> **A prompt rule is not enforcement. If correctness matters, put it in code.**

Guardrails that pin down *facts* (which date, which request, did it actually
succeed) are load-bearing — leave them. Guardrails that reached into the model's
*voice* are over-reach and are fair game to relax; the inline `BUG-xxx` comments
mark which is which.

---

## 8. Backups

- `/Users/dhruvkale/Downloads/RPTU /BrowserAgentDSA_BACKUP_20260806_151949` —
  full project snapshot taken before the MCP work
- `/tmp/refactor_backup/` — tarball taken before the file consolidation
  (may not survive a reboot)
