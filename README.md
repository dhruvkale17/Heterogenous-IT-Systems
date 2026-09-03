# Browser Agent for Heterogeneous IT Systems

A conversational agent that operates two unrelated enterprise systems — a **Leave
Management System** and a **Nextcloud Calendar** — through a **real web browser**,
the way a person would, rather than by calling their APIs.

You type a request in plain language. A Chromium window opens, **you sign in
yourself**, and the agent then clicks and types in the live applications to carry
out the task. Every step streams into a console as it happens.

Three properties distinguish it from a chatbot wired to an API:

- **Real browser automation** — the agent fills the actual React form and reads the
  actual rendered page, exercising the same UI, validation and code paths a human does.
- **Human-in-the-loop authentication** — the agent has no credential-handling code at
  all. It navigates to the login page and waits for a human.
- **Verified execution** — what the agent *claims* it did is independently checked
  against what it *actually* did, in code.

---

## Prerequisites

| | Version used | Notes |
|---|---|---|
| Python | 3.12 | |
| Node.js | 20+ | for the React frontend |
| Docker | any recent | only for the Nextcloud Calendar half |
| An LLM endpoint | — | any OpenAI-compatible API (see [Configuration](#configuration)) |

---

## Setup

```bash
git clone <this-repo> && cd <this-repo>

python3 -m venv .venv
.venv/bin/pip install -r agent/requirements.txt -r lms/requirements.txt
.venv/bin/playwright install chromium      # downloads the browser Playwright drives

(cd web && npm install)

cp .env.example .env                       # then edit it, see below
```

### Configuration

Everything is configured in `.env`. Copy `.env.example` and set at minimum:

```ini
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=<your key>
LLM_MODEL=<a model that supports tool calling>
```

The LLM client is provider-agnostic — OpenRouter, OpenAI, Groq or a local LM Studio
server all work, since all expose the same chat-completions API. Switching provider
is a `.env` change, not a code change. **The model must support tool/function
calling**; the agent chooses from a fixed set of verbs and cannot work without it.

### Nextcloud (optional — needed only for calendar features)

```bash
docker run -d -p 8080:80 --name nextcloud-calendar nextcloud
```

Complete the Nextcloud setup wizard in a browser, then install the **Calendar** app
from its app store. Leave-management features work without this.

---

## Running

```bash
./run.sh
```

That starts three processes and prints their URLs:

| Service | Port | Purpose |
|---|---|---|
| LMS API | 8010 | FastAPI + SQLite — data and business rules |
| LMS Web | 5173 | React SPA — the UI the agent operates |
| Agent + console | 8100 | the agent loop, and the console you talk to |

Then open **http://localhost:8100**.

Two consoles are served from the same backend:

- **`/`** — the original two-pane console (chat + live trace side by side)
- **`/v2`** — a newer one with past sessions, inline collapsible tool steps and live
  token usage

Demo logins are `alice@corp.com`, `bob@corp.com`, or `maya@corp.com` (a manager),
all with password `demo1234`. The database is created and seeded automatically on
first run.

### Try it

```
Show me my leave balances
Apply for 2 days annual leave next Monday
What's on my calendar this week?
Move my client lunch to next Wednesday
```

Applying for leave writes to both systems: once the request goes through, you are
offered an all-day event titled `Leave: <your reason>` on your calendar for the same
days. That is a second, separate question, asked only after the leave is really filed
- so nothing is promised before it can be delivered. Answering no leaves the leave
exactly as filed. If the calendar cannot be reached the leave still stands, and you
are told plainly that the event was not added. Cancelling a leave likewise offers to
take the day back off the calendar.

When a task needs a system you are not signed in to, a browser window opens at that
system's login page and the run pauses until you authenticate. This is deliberate —
see [ARCHITECTURE.md](ARCHITECTURE.md) §1. Signing in to the LMS with **Sign in with
Nextcloud** covers the calendar too; signing in with a password does not, so the
calendar half of a leave application will report that it could not be added.

---

### A note before you expose this anywhere

This is a local prototype. It ships with a **known, deliberate security gap**: the
session signing key falls back to a value committed in the repository, so session
cookies can be forged. It is left that way on purpose, so a fresh clone runs
without any setup — the defect, its CWE classification and the three-line fix are
written up in [ARCHITECTURE.md](ARCHITECTURE.md) §9.3. Run it on your own machine;
do not put it on a network you share.

Session lifetimes themselves follow NIST SP 800-63B AAL2 (12 h absolute, 30 min
idle) and are enforced server-side — see §9.2.

---

## Tests

```bash
.venv/bin/python3 -m pytest -q
```

> **The LMS must already be running** (`./run.sh`) — most tests drive a real browser
> against the live application rather than mocking it. That is the point of them: if
> they pass, the tools genuinely work.

304 tests: business rules, every agent guardrail, date handling, the manager
approval verbs, the calendar gates, and approved leave reaching the calendar.

A full run drives a real browser and takes about five minutes, opening Chromium
windows as it goes. To check the logic without that, run the suites that need no
browser - they finish in about a second:

```bash
.venv/bin/python3 -m pytest tests/test_dates.py tests/test_date_anchors.py \
  tests/test_weekday_check.py tests/test_reason_grounding.py \
  tests/test_error_explanations.py tests/test_arg_coercion.py \
  tests/test_conversation_memory.py tests/test_leave_calendar_sync.py \
  tests/test_mcp_architecture.py lms/tests -q
```

---

## Repository layout

```
agent/        The agent itself — loop, guardrails, browser verbs, prompt, console
  loop.py       plan → act → observe, and every guardrail
  browser.py    the data-testid contract and the LMS verbs
  prompt.py     system prompt, date anchors, tool schemas
  console/      the original console (single static HTML file)
feature/      The newer console — session history, inline traces, token usage
lms/          The Leave Management System being operated (FastAPI + SQLite)
ncal/         Nextcloud Calendar automation
web/          The LMS React frontend
tests/        Agent and browser-tool tests
```

## MCP servers — the same systems, reached a different way

Both `lms/` and `ncal/` also ship an **MCP server**, exposing their operations as
tools any [Model Context Protocol](https://modelcontextprotocol.io) client can call:

```bash
.venv/bin/python -m lms.direct_mcp_server     # 10 tools: balances, apply, cancel, approve …
.venv/bin/python -m ncal.browser_mcp_server    # 2 tools: list_events, create_event
```

Neither is started by `./run.sh`; an MCP client launches them itself. The agent never
connects to `lms/direct_mcp_server.py` — that one exists as the deliberate counterpart to the
browser approach. It does, however, use the calendar tools, by importing
`ncal.browser_mcp_server`'s `build_server()` and running it in-process rather than as a
separate process.

| | how it reaches the system | |
|---|---|---|
| `lms/direct_mcp_server.py` | **directly against the database** | the conventional integration |
| `agent/` | **through the real browser UI** | this project's approach |

Comparing the two is much of the point: the MCP route is faster and simpler but needs
a purpose-built integration for every system, while the browser route works against
any application a human can use, including ones with no API at all.

### Running them yourself

Neither server needs to be launched by hand to run this project — `./run.sh` starts
nothing here. Skip this section unless you want to drive these systems from your own
MCP client.

The two files differ in an important way. `ncal/browser_mcp_server.py` is dual-purpose: the
agent imports its `build_server()` and runs the calendar tools **in-process**
(`agent/server.py`), and `python -m ncal.browser_mcp_server` is a second, standalone way into
the same tools. `lms/direct_mcp_server.py` has only the standalone mode — the agent must never
connect to it, since reaching leave management without a browser would contradict the
whole design (see ARCHITECTURE.md, ADR-001).

They speak MCP over stdio, so there is nothing to visit in a browser: a client launches
the process and talks to it over stdin/stdout. Running one by hand just confirms it
starts (Ctrl-C to stop):

```bash
.venv/bin/python -m lms.direct_mcp_server      # leave management, straight to SQLite
.venv/bin/python -m ncal.browser_mcp_server     # Nextcloud Calendar, via Playwright
```

To use them for real, register them with an MCP client. The configuration is the same
shape for every client — a command, its arguments, and the environment it needs:

```json
{
  "mcpServers": {
    "leave-management": {
      "command": "/absolute/path/to/repo/.venv/bin/python",
      "args": ["-m", "lms.direct_mcp_server"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/repo",
        "LMS_DB_URL": "sqlite:////absolute/path/to/repo/lms.db"
      }
    },
    "nextcloud-calendar": {
      "command": "/absolute/path/to/repo/.venv/bin/python",
      "args": ["-m", "ncal.browser_mcp_server"],
      "env": {
        "PYTHONPATH": "/absolute/path/to/repo",
        "NEXTCLOUD_URL": "http://localhost:8080"
      }
    }
  }
}
```

Use absolute paths throughout — the client launches the process itself, from a working
directory you do not control, so relative paths and a plain `python` will both fail.
`PYTHONPATH` must point at the repository root for `lms.` and `ncal.` to import. Note the
four slashes in `sqlite:////...`: three belong to the URL scheme and the fourth begins the
absolute path. Seed the database first (`./run.sh` does this) or the tools will return
empty results against an empty schema.

The calendar server drives a real Chromium profile at `NCAL_CHROME_PROFILE_DIR` and
expects you to have signed in to Nextcloud there yourself, exactly as the agent does.

Two caveats worth stating plainly. The LMS tools take an explicit `user_id` argument
because MCP has no browser and therefore no session cookie — any client can pass any id
and act as that user, which is fine for a local prototype and wrong for anything real.
And these tools reach the database directly, bypassing the browser, so a client using
them is *not* exercising the property this project is about.

## Documentation

- **[ARCHITECTURE.md](ARCHITECTURE.md)** — how the system works and why it is built
  this way; start here to understand the design.
- **[BUGS.md](BUGS.md)** — every bug found in live testing, with root cause, fix and
  regression test. The guardrails in `loop.py` each trace back to an entry here.
