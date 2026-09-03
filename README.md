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

Applying for leave writes to both systems: once the request goes through, an all-day
event titled `Leave: <your reason>` is added to your calendar for the same days. The
confirmation names the event before anything happens, so one yes covers both. If the
calendar cannot be reached the leave still stands, and you are told plainly that the
event was not added.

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

Roughly 240 tests: business rules, every agent guardrail, date handling, the manager
approval verbs, the calendar gates, and approved leave reaching the calendar.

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
.venv/bin/python -m lms.mcp_server     # 10 tools: balances, apply, cancel, approve …
.venv/bin/python -m ncal.mcp_server    # 2 tools: list_events, create_event
```

These are **not** part of `./run.sh` and the agent never calls them — an MCP client
launches them itself. They exist as the deliberate counterpart to the browser agent:

| | how it reaches the system | |
|---|---|---|
| `lms/mcp_server.py` | **directly against the database** | the conventional integration |
| `agent/` | **through the real browser UI** | this project's approach |

Comparing the two is much of the point: the MCP route is faster and simpler but needs
a purpose-built integration for every system, while the browser route works against
any application a human can use, including ones with no API at all.

## Documentation

- **[ARCHITECTURE.md](ARCHITECTURE.md)** — how the system works and why it is built
  this way; start here to understand the design.
- **[BUGS.md](BUGS.md)** — every bug found in live testing, with root cause, fix and
  regression test. The guardrails in `loop.py` each trace back to an entry here.
