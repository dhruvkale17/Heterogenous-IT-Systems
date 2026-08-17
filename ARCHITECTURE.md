# Browser Agent for a Leave Management System — Technical Overview

**Status:** Working prototype · **Codebase:** ~4,650 lines across 15 source modules · **Tests:** ~153–155 passing; a handful intermittent (see [BUGS.md](BUGS.md) BUG-017) · **Bugs found & fixed:** 17 (see [BUGS.md](BUGS.md))

---

## 1. What this is

A conversational agent that operates a Leave Management System (LMS) **through a real web browser**, the way a human would — not by calling its backend API.

The user types a request in plain language. A real Chromium window opens, the user signs in themselves, and the agent then clicks and types in the live application to carry out the task. Every step streams into a Claude-Code-style trace panel.

Three properties distinguish it from a chatbot wired to an API:

- **Real browser automation** — the agent fills the actual React form and reads the actual rendered page. It exercises the same UI, validation and code paths a human does.
- **Human-in-the-loop authentication** — the agent has no credential-handling tools at all. It navigates to the login page and blocks until a human signs in.
- **Verified execution** — what the agent *claims* it did is independently checked against what it *actually* did, in code.

---

## 2. System architecture

```mermaid
flowchart TB
    subgraph user[" "]
        Console["<b>Agent Console</b><br/>static HTML + JS<br/>chat + live trace"]
    end

    subgraph orch["Agent Orchestrator · FastAPI :8100"]
        Server["server.py<br/>WebSocket /ws"]
        Loop["loop.py<br/>plan → act → observe<br/>+ guardrails"]
        Tools["browser.py<br/>semantic verbs<br/>9 shared + 3 manager-only"]
    end

    LLM["<b>LM Studio</b> :1234<br/>Qwen2.5-7B-Instruct<br/>OpenAI-compatible API"]
    Chrome["<b>Chromium</b> (headed)<br/>driven by Playwright<br/>↕ human signs in here"]

    subgraph lms["Leave Management System"]
        Web["React SPA :5173"]
        API["FastAPI + SQLite :8010"]
    end

    Console <-->|"trace events"| Server
    Server --> Loop
    Loop <-->|"chat completions<br/>+ tool schemas"| LLM
    Loop --> Tools
    Tools -->|"CDP"| Chrome
    Chrome -->|"HTTP"| Web
    Web --> API
```

**Four processes**, started by `run.sh`:

| Process | Port | Role |
|---|---|---|
| LMS API | 8010 | FastAPI + SQLite — data, business rules, auth |
| LMS Web | 5173 | React SPA — the UI the agent operates |
| Agent Orchestrator | 8100 | Agent loop, tools, WebSocket, serves the console |
| LM Studio | 1234 | Local model, OpenAI-compatible endpoint |

---

## 3. The load-bearing design decision

> **The model never sees the DOM.** It chooses from a handful of high-level verbs — 9 for an employee, 12 for a manager. Playwright does all DOM work behind stable `data-testid` selectors. Every tool returns compact JSON — never markup.

This exists because the target is a **7B 4-bit local model**. Such a model fails immediately if asked to plan over raw HTML or accessibility trees. Narrowing its job to "pick one of 9 verbs" is what makes it viable at all.

A second principle emerged from repeated failures during development:

> **Code enforces facts. The model supplies conversation.**

Every time correctness was left to the prompt ("never invent a reason", "always quote the error"), the model violated it. Every guardrail that held was implemented as deterministic code the model cannot skip.

---

## 4. Component breakdown

### 4.1 Leave Management System (`lms/`, 6 modules, ~1,200 lines)

| File | Lines | Purpose |
|---|---|---|
| `leave_service.py` | 412 | **Single source of truth** for all business rules |
| `api.py` | 398 | All endpoints + request/response shapes |
| `seed.py` | 177 | Demo users, leave types, balances, holidays |
| `models.py` | 106 | SQLModel tables + engine/session |
| `auth.py` | 74 | bcrypt + signed session cookie (8h) |
| `main.py` | 37 | App factory, CORS, router mounting |

**Business rules** (all in `leave_service.py`, all independently tested):
- Working-day calculation excluding weekends **and** public holidays
- Overlap detection against pending/approved requests
- Balance tracking with three buckets: `allocated` / `used` / `pending`
- Leave types: `ANNUAL` (24d), `SICK` (12d), `CASUAL` (8d), `UNPAID` (uncapped), `WFH` (36d)
- Sick leave may be backdated ≤ 7 days; everything else must be future-dated
- Cancellation permitted while pending, or approved-and-not-yet-started; balance refunded to the correct bucket
- Half-days only on single-day requests, and only for types that allow them

**API surface** — 12 endpoints:
```
POST /api/auth/login · logout · GET /api/auth/me
GET  /api/leaves · POST /api/leaves · POST /api/leaves/{id}/cancel
POST /api/leaves/validate          ← dry run, writes nothing
GET  /api/balances · holidays · leave-types
GET  /api/approvals · POST /api/approvals/{id}/decide
```

### 4.2 Frontend (`web/`, ~600 lines)

React + TypeScript + Vite. Five pages: Login, Dashboard, Apply Leave, My Leaves, Approvals.

Two conventions exist specifically to serve the agent:
- **`testids.ts` is a shared contract** — every element the agent touches carries a `data-testid`, referenced by the same string in `browser_tools.py`. The two sides cannot silently drift.
- **Display and machine-reading are decoupled** — rows carry `data-start`/`data-end` ISO attributes. The page shows `"23 – 24 December 2026"` to humans; the agent reads the ISO attributes. Changing date formatting can never break a tool.

### 4.3 Agent (`agent/`, 7 modules, ~1,850 lines)

| File | Lines | Purpose |
|---|---|---|
| `loop.py` | 1005 | Agent loop + **all guardrails** |
| `browser.py` | 520 | Everything browser-facing: session, auth handshake, the `data-testid` contract, and the verbs |
| `prompt.py` | 430 | Everything the model is told: system prompt, date anchors, role-gated tool schemas |
| `server.py` | 128 | FastAPI, WebSocket, session management |
| `llm.py` | 76 | OpenAI-compatible chat-completions client |
| `events.py` | 71 | Trace event schema + emitter |
| `dates.py` | 47 | Human-readable date formatting |

**The 9 shared tools:**

| Tool | Type | Notes |
|---|---|---|
| `goto_page` | navigation | `dashboard \| apply_leave \| my_leaves \| approvals` |
| `read_balances` | read | Scrapes balance cards |
| `read_leave_requests` | read | Returns ISO dates **and** display text |
| `read_holidays` | read | Via API (not surfaced in the SPA) |
| `apply_leave` | **mutation** | Fills and submits the real form |
| `cancel_leave` | **mutation** | By id **or by date** — the date is resolved against the live list, never asked of the user (BUG-027) |
| `screenshot` | debug | Real PNG — for humans only |
| `ask_user` | control | Pauses run, awaits human reply |
| `finish` | control | Ends run with summary |

**Plus 3 calendar tools** (a separate Nextcloud instance, unrelated to leave):

| Tool | Type | Notes |
|---|---|---|
| `list_events` | read | `today \| tomorrow \| this_week` |
| `create_event` | **mutation** | One event; title grounded in the user's words, and read back before Save (BUG-022) |
| `delete_event` | **mutation** | Exact title only; re-reads the day and refuses to claim success while the event is still there (BUG-023) |
| `block_calendar` | **mutation** | A date range as one multi-day event. Refuses unless leave already covers the range, and **cannot apply for leave itself** (BUG-019) |

**Plus 3 shown only to a manager:**

| Tool | Type | Notes |
|---|---|---|
| `read_pending_approvals` | read | The manager's queue; the only trustworthy source of request ids |
| `approve_leave` | **mutation** | Clicks Approve on the real page; note optional |
| `reject_leave` | **mutation** | Clicks Reject; note **required** and grounded in the manager's words |

### Role gating, in two layers

`prompt.schemas_for_role()` decides which schemas are sent to the model, so an
employee is never told the manager tools exist — a small model handed a tool it
cannot use will try it, burn steps on the failure, and often relay the failure
to the user as if it were their problem.

That is a hint, not a guarantee, so `_dispatch` **also** refuses the three verbs
in code for a non-manager. Schema filtering is a prompt rule; a prompt rule is
not enforcement. Without the second layer a non-manager reaches a page whose nav
link does not render and fails with an opaque navigation timeout rather than a
legible refusal.

### Why `approve_leave` and `reject_leave`, not `decide_leave(approve: bool)`

The tool name carries the intent. A flipped boolean is the worst single mistake
this system can make — it lands on a third party's record and balance — and a
boolean argument is exactly the kind of thing a 7B model inverts. Both verbs
route into one gated handler, so nothing is duplicated but the choice the model
makes is unambiguous.

The same reasoning drives the argument list: **the model supplies a request id
and nothing else.** The employee's name, the leave type, the dates and the
working-day count in the confirmation are all read from the live queue, so the
model cannot misdescribe what it is about to approve even if it wants to.

---

## 5. The agent loop, turn by turn

1. **Build context** — system prompt + precomputed date anchors + 9 tool schemas (~2,000 tokens fixed overhead per turn)
2. **Call LM Studio** — full `messages` array re-sent every turn (stateless HTTP)
3. **Emit `thought`** — the model's free-text commentary
4. **Extract tool call** — extras beyond the first are politely refused
5. **Validate arguments** — schema check before anything touches the browser
6. **Dispatch through guardrails** — completeness → grounding → weekday cross-check → pre-flight validation → confirmation gate
7. **Execute via Playwright** — real clicks and typing
8. **Record the outcome** — from the actual tool result, not the model's account
9. **Append result to `messages`** and loop

Budgets: **12 steps** per task, **3 retries** per tool.

### How context actually reaches the model

```
Live DOM  →  CDP scalar reads (.inner_text on data-testid nodes)
          →  Python dict
          →  JSON string in a role:"tool" message
          →  re-sent in full every turn (stateless)
          →  flattened to tokens by the chat template
```

The model only ever operates on **plain tokens derived from JSON we chose to extract**. No HTML, no accessibility tree, no pixels.

---

## 6. Guardrails — and why each exists

Every one traces to an observed failure, not speculation.

| Guardrail | Prevents | Origin |
|---|---|---|
| One tool call per turn | Small models composing calls badly | design |
| Schema validation | Malformed args reaching the browser | design |
| Step / retry budgets | Infinite loops | design |
| **Confirmation gate — cancel** | Destructive action without consent | design |
| **Confirmation gate — apply** | 5-day booking user never approved | BUG-005 |
| Verified-outcome ledger | Model narrating success that never happened | BUG-001 |
| `finish` blocked as first action | Fabricated success with zero tool calls | BUG-002 |
| Bare-text nudge (budgeted) | Run dying on a prose reply mid-correction | BUG-003, 012 |
| Three-way confirmation parsing | Treating "it's a doctor appointment" as "no" | BUG-006 |
| Complete-before-confirm | Asking to approve a half-filled request | BUG-011 |
| Weekday cross-check | "next friday" resolving to a Tuesday | BUG-012 |
| Pre-flight validation | Confirming a request that then fails | BUG-013 |
| Code-generated explanations | Model paraphrasing away "which request?" | BUG-014 |
| Reason grounding | Model inventing "Family gathering" | BUG-015 |
| **Confirmation ledger** | Re-asking the human after a browser flake | BUG-018 |
| **Post-write failures never auto-retried** | Duplicate event from a retried Save | BUG-018 |
| **Leave precondition on `block_calendar`** | Applying for leave the user never asked for | BUG-019 |
| **Pre-save field read-back** | Saving a title the human never confirmed | BUG-022 |
| **Delete verified against the page** | Reporting a deletion that never happened | BUG-023 |
| **Forced re-fetch before reads** | Acting on a list missing rows written since render | BUG-025 |
| **Filter values normalised or refused** | An unusable filter reading as "you have nothing" | BUG-026 |
| **Date→id resolved in code** | Demanding an internal id the user never sees | BUG-027 |
| **Manager role check in `_dispatch`** | An employee reaching an approval verb | design |
| **Approval existence check** | Confirming a decision on a request not in the queue | design (BUG-013 pattern) |
| **Decision-note grounding** | Model inventing why someone's leave was refused | design (BUG-015 pattern) |
| **Confirmation gate — approve/reject** | Deciding a third party's leave without consent | design (BUG-005 pattern) |

---

## 7. What works ✅

**Verified live, end to end:**
- Human-in-the-loop auth handshake — headed Chromium, human signs in, session captured, agent proceeds
- Session reuse across tasks (8h) via `storage_state`, with forced re-auth toggle
- Real leave application — natural language → real form → real DB row, confirmed by direct SQLite inspection
- Cancellation with unconditional human confirmation
- Pre-flight validation — impossible requests rejected *before* any confirmation is shown
- Full-detail failure explanations naming every conflicting request, its type, dates and status
- Verified-outcome ledger correcting a model's false success claim
- Live trace streaming (WebSocket) + JSONL persistence per run
- Screenshot capture — verified as genuine PNG

- Manager approve/reject **through the agent**, with the decision confirmed by a human and the note traceable to the manager's own words

**Verified by test suite (~153–155 passing; see BUG-017 for known-intermittent fixtures):**
- 28 business-rule tests — working days, holidays, overlap, balance refunds, cancellation windows
- 31 agent-loop control-flow tests — every guardrail above
- 16 approval tests — the two manager verbs against the live app, every gate around them, and role-gated schema exposure (3 consecutive runs, no DB reset)
- Date handling — anchors, formatting, year boundaries, weekday cross-check
- All 12 tools against a live LMS

---

## 8. What does not work yet ⚠️

### Model capability — the dominant limitation

- **Tool chaining fails.** Asked *"show me my leaves"* three times, the model navigated to the page but never called `read_leave_requests` — it kept demanding a request ID the user could only get from the list it refused to read.
- **Root cause is partly design:** `goto_page` returns `{ok: true, page: "my_leaves"}` — it says *navigated*, not *what is on the page*. Navigating and seeing are two tools; the 7B keeps dropping the second.
- **Proposed fix (not implemented):** have `goto_page` return the page's data in the same result, collapsing the two-step chain.

### Functional gaps

- **No cross-run memory.** Each chat message starts a fresh `loop.run()` with `messages` rebuilt from scratch. The agent cannot remember a previous exchange.
- **No leave editing** — apply and cancel only; no modify-in-place.
- **Half-day support** exists in the API, model and schema but is rarely exercised by the agent.

### Known design limitations

- **Screenshots are human-only.** `llm.py` sends text only — no image content blocks. Purely visual content (a chart, a colour-coded status) is unreachable by the model. Fixing this needs a vision model and a real architectural change.
- **Weekday check ignores negation.** *"not Tuesday, make it Friday"* names both weekdays, so a Tuesday still passes. Deliberate — reliable negation handling is NLP out of scope here.
- **Reason grounding can reject valid paraphrase.** Say *"I'm sick"*, and a reason of *"illness"* is rejected. Strict by design, but it is the tightest constraint in the system.
- **The model's own voice is hidden.** `thought` events render only in the trace panel, never as chat bubbles — the model talks every turn, but the user does not see it.
- **`storage_state` reuse restores cookies only**, ignoring `localStorage`. Works because auth is cookie-based; latent if that ever changes.
- **Single-session.** One browser, one connection — not multi-user.
- **Headless-after-auth not implemented.** The browser window stays visible for the whole run.

### Hardware ceiling

- Target machine: **M3 MacBook, 16 GB**. Measured non-model overhead (macOS + headed Chromium + 3 servers) is **~8.8 GB**, leaving ~6 GB.
- **Practical model ceiling: 8B at 4-bit.** 12B/14B do not fit while the app runs; 27B (~15.7 GB) is off by more than 2×.
- Recommended next step: **Qwen3-8B MLX 4-bit** — same footprint, newer generation, Apple-optimised.

---

## 9. An emergent property worth noting

Because every guardrail lives in code and emits a `retry` or rejection event when it fires, **the trace log has become a measurement of model quality.**

Swap the model, run a fixed set of tasks, and count the rejections — invented reasons, weekday mismatches, bare-text nudges. That gives an empirical answer to which guardrails are still load-bearing and which can be safely relaxed, rather than a guess.

**Traces now carry cost as well as behaviour.** Every turn emits a `usage` event (prompt / completion / reasoning tokens), and each run's total lands on `final`, so the same fixed task set compares models on price and quality together rather than one at a time.

What that immediately exposes is where the bill actually comes from, which is not the user's data:

| | measured |
|---|---|
| Fixed prefix — system prompt + tool schemas | **4,875 tokens** (employee), **5,517** (manager) |
| Tool results in a median run | **~124 tokens** |
| Reasoning tokens per turn, `nvidia/nemotron` | **~900**, even for a trivial call |
| Median run (3 turns) | **~18,000 tokens** |

Two structural facts follow. The loop is **stateless**, so a three-turn task re-sends that prefix three times — most of the input cost is instructions, not information. And on a reasoning model the majority of output tokens are thinking the user never sees, which is why request-capped free tiers (50/day ≈ 16 runs) run out long before anything else does.

---

## 10. Development methodology

Every bug found in live testing was logged in [BUGS.md](BUGS.md) with:
- Found timestamp + how it was discovered (with trace file references)
- Severity and concrete evidence
- Root cause analysis
- The fix, with file references and rationale
- A regression test reproducing the exact failure
- Fixed timestamp and verification method

**15 bugs** documented this way. The recurring lesson, learned repeatedly:

> A prompt rule is not enforcement. If correctness matters, put it in code.
