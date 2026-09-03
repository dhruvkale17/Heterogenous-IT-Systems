# Browser Agent for Heterogeneous IT Systems
## Technical Architecture

| | |
|---|---|
| **Document status** | Current |
| **Last updated** | 2026-08-18 |
| **Scope** | Design, interfaces, safety model and operation of the browser agent |
| **Audience** | Engineers, reviewers, and automated readers |
| **Related** | [README.md](README.md) — setup and operation · [BUGS.md](BUGS.md) — defect log and design rationale |

---

## Table of contents

1. [Executive summary](#1-executive-summary)
2. [Scope](#2-scope)
3. [Architecture decisions](#3-architecture-decisions)
4. [System context](#4-system-context)
5. [Components](#5-components)
6. [Interface contract: the tool catalogue](#6-interface-contract-the-tool-catalogue)
7. [Control flow](#7-control-flow)
8. [Safety model](#8-safety-model)
9. [Security model](#9-security-model)
10. [Observability](#10-observability)
11. [Verification strategy](#11-verification-strategy)
12. [Operations](#12-operations)
13. [Known limitations](#13-known-limitations)
14. [Glossary](#14-glossary)

---

## 1. Executive summary

This system is a conversational agent that operates **two unrelated enterprise
applications** — a Leave Management System (LMS) and a Nextcloud Calendar —
through a **real web browser**, driving their user interfaces rather than calling
their APIs.

A user states an intent in natural language. The agent selects from a fixed
catalogue of high-level verbs; deterministic code translates each verb into real
clicks and keystrokes in a live browser, validates the outcome, and reports what
demonstrably happened rather than what the language model claims happened.

**The governing principle, stated once and applied throughout:**

> **Code enforces facts. The model supplies conversation.**

Every correctness property in this system is implemented as code the model cannot
bypass. Where correctness was left to prompt instructions, the model violated it —
repeatedly, and in ways recorded in [BUGS.md](BUGS.md).

| Metric | Value |
|---|---|
| Source | ~6,900 lines across 23 Python modules |
| Tests | 213 passing, 1 skipped |
| Tool catalogue | 18 verbs — 13 discovered from MCP servers, 5 agent-local |
| Systems operated | 2 (LMS, Nextcloud Calendar) |
| Defects documented | 35, each with root cause, fix and regression test |

---

## 2. Scope

### 2.1 In scope

- Natural-language operation of the LMS: leave balances, applications,
  cancellations, and manager approvals.
- Natural-language operation of a Nextcloud Calendar: reading, creating, moving
  and deleting events, and blocking date ranges.
- Human-in-the-loop authentication against both systems.
- Full execution tracing, including per-run token accounting.

### 2.2 Out of scope

- Multi-user or concurrent operation. One browser, one conversation.
- Credential storage or automated sign-in of any kind (see [§9](#9-security-model)).
- Cross-run memory. Each task begins with an empty message history.
- Visual reasoning. The model receives text only (see [ADR-002](#adr-002)).

---

## 3. Architecture decisions

Each decision below is numbered so it can be cited from code, tests and reviews.
Where a decision was forced by an observed failure, the defect is referenced.

### ADR-001
**The agent operates user interfaces, not APIs.**

*Context.* Both target systems expose perfectly good APIs.

*Decision.* Drive the rendered UI through Playwright regardless.

The automation may navigate, click, type, and read rendered DOM state. It must
not use Playwright's `APIRequestContext`, an HTTP library, backend imports, or a
database connection to reach either target system. Network requests initiated
by the web page after a UI action are part of normal browser behavior and are
allowed; the automation never calls or parses those endpoints itself.

*Rationale.* An API integration must be built per system and cannot exist for
software that has no API. Operating the interface a human uses generalises to any
application, and exercises the same validation and code paths a real user hits.

*Consequence.* Slower and more brittle than an API call. Selector fragility becomes
a first-class engineering concern, addressed by [ADR-005](#adr-005).

> `lms/direct_mcp_server.py` deliberately implements the opposite approach — direct
> database access exposed over MCP — so the two integration styles can be compared
> within one codebase.

### ADR-002
**The model never sees the DOM.**

*Context.* The original target was a 7-billion-parameter model running locally.

*Decision.* The model chooses among high-level verbs. All DOM work happens in
Python behind stable `data-testid` selectors. Every tool returns compact JSON,
never markup or pixels.

*Rationale.* A small model asked to plan over raw HTML or an accessibility tree
fails immediately. Narrowing the decision to "pick one of 14 verbs" is what makes
the system viable at all.

*Consequence.* Any capability must be expressed as a verb before the model can use
it. Purely visual information is unreachable.

### ADR-003
**Correctness lives in code, never in the prompt.**

*Context.* Early guardrails were written as prompt instructions ("never invent a
reason", "always quote the error").

*Decision.* Every safety property is implemented as a deterministic gate in
`agent/loop.py`.

*Rationale.* Every prompt-only rule was eventually violated. See
[BUGS.md](BUGS.md) BUG-001, BUG-005, BUG-014, BUG-015.

*Consequence.* The prompt is advisory; the gates are binding. A schema is
documentation for the model, not a runtime guarantee — enforcing it is separate
work (BUG-026).

### ADR-004
**Humans authenticate. The agent has no credential path.**

See [§9](#9-security-model).

### ADR-005
**Outcomes are verified against the system, not inferred from the tool call.**

*Context.* A tool returning without raising is not evidence that anything happened.

*Decision.* Mutations are confirmed by reading the application back:
`delete_event` re-reads the day, `create_event` re-reads the form before saving,
and a verified-outcome ledger records what actually occurred.

*Rationale.* Both failure directions were observed live: a model claiming success
that never happened (BUG-001), and a tool reporting success while writing the wrong
data (BUG-022).

*Consequence.* Verification is only as good as its own freshness — a page read
before it finished rendering reports an empty list, which is why reads settle
before they are trusted (BUG-025, BUG-034).

### ADR-006
**Every system capability is reached over MCP; nothing is called directly.**

*Context.* The agent originally imported `agent.browser` and `ncal.browser` and
called them as Python functions. Each tool then existed three times — a JSON
schema, a dispatch branch, and a gate — and the copies drifted: `delete_event`
was missing from the calendar's MCP surface for two days because only two of the
three were updated.

*Decision.* `McpToolClient` connects to one MCP server per system, discovers
their tools with `list_tools`, and every system tool is invoked with `call_tool`.
Schemas sent to the model are generated from what the servers advertise.

*Rationale.* Tool definitions cannot drift from implementations when there is one
copy. Adding a system becomes registering a server rather than editing the loop.
And the agent provably calls the same tools an external MCP client would.

*Consequence.* Semantics that used to travel as Python exception types must now
travel in the payload — `create_event` reports `may_have_been_created` rather than
raising `EventMayExistError`, because a protocol boundary erases types. A failed
read must also be distinguished from an empty one, or an error reads as "there is
nothing there" (`_mcp_list`).

---

## 4. System context

### 4.1 Context diagram

```text
                        ┌──────────────┐
                        │     User     │
                        └──────┬───────┘
                               ↓  WebSocket
                        ┌──────────────┐        ┌──────────────────┐
                        │  AgentLoop   │◀──────▶│  LLM provider    │
                        │ LLM + gates  │ tools  │ OpenAI-compatible│
                        └──────┬───────┘        └──────────────────┘
                               ↓  guardrails pass
                        ┌──────────────┐
                        │McpToolClient │
                        └──────┬───────┘
                               │  MCP: initialize · list_tools · call_tool
                  ┌────────────┴────────────┐
                  ↓                         ↓
          ┌──────────────┐          ┌──────────────┐
          │ LMS Browser  │          │  Nextcloud   │
          │  MCP Server  │          │  MCP Server  │
          └──────┬───────┘          └──────┬───────┘
                 ↓                         ↓
        agent/browser.py            NextcloudBrowser
                 └──────────┬──────────────┘
                            ↓
                   Shared Playwright
                  browser / context / page
                            ↓
                 ┌──────────┴──────────┐
                 ↓                     ↓
              LMS website          Nextcloud
                 ▲
                 └── User signs in here directly (credentials never touch the agent)
```

The responsibility split, stated once:

```text
Agent decides WHAT should happen.
Guardrails decide WHETHER it may happen.
MCP selects and transports the capability.
Browser adapters decide HOW it happens.
Playwright performs and verifies the UI interaction.
```

### MCP is a protocol boundary, not a process boundary

**This distinction is deliberate and the two are not the same thing.**

| | |
|---|---|
| MCP protocol boundary | **Yes** — real `ClientSession`, `initialize`, `list_tools`, `call_tool`, JSON-RPC messages over in-memory streams |
| OS process boundary | **No** — both servers run inside the agent's process |

Why in-process rather than stdio subprocesses: the agent owns **one headed browser
window**, and the human authenticates in it themselves. Because the LMS
authenticates through Nextcloud over OAuth2, that single sign-in covers both
systems. Subprocess transport would give each server its own Chromium, so the user
would sign in once per system and the shared session would be lost — trading a
genuine security property (ADR-004) for the appearance of isolation.

What is gained is what actually matters architecturally: tools are **discovered**
rather than hand-registered, both servers are independent of one another, and the
same servers serve external MCP clients. `McpToolClient.connect_in_process` has no
callers above it that know the transport, so `connect_stdio` can be added beside it
for a system that genuinely warrants process isolation, with nothing above changing.

### 4.2 Runtime processes

| Process | Port | Responsibility |
|---|---|---|
| LMS API | 8010 | Business rules, persistence, authentication |
| LMS Web | 5173 | React SPA — the interface the agent operates |
| Agent orchestrator | 8100 | Agent loop, tools, WebSocket, serves both consoles |
| Nextcloud | 8080 | Calendar application (Docker) |
| LLM provider | — | External, OpenAI-compatible HTTP API |

---

## 5. Components

| Package | Files | Lines | Responsibility |
|---|---:|---:|---|
| `agent/` | 11 | ~4,500 | The agent: loop, guardrails, **MCP client**, browser adapter, prompt, server, consoles |
| `lms/` | 13 | 1,989 | Leave Management System, plus its MCP server |
| `ncal/` | 4 | 873 | Nextcloud Calendar automation, plus its MCP server |
| `web/src/` | 14 | 1,170 | LMS React frontend |
| `feature/` | 3 | 905 | Second console: session history, inline traces, token meter |
| `tests/` | 12 | 3,879 | Agent, browser-tool and gate tests |

### 5.1 Agent internals

| Module | Responsibility |
|---|---|
| `loop.py` | The agent loop and **every guardrail** |
| `browser.py` | LMS session, auth handshake, the `data-testid` contract, LMS verbs |
| `prompt.py` | System prompt, precomputed date anchors, role-gated tool schemas |
| `server.py` | FastAPI, WebSocket, session history endpoints |
| `mcp_client.py` | **`McpToolClient`** — connects servers, discovers tools, routes calls, converts schemas |
| `llm.py` | OpenAI-compatible client and token accounting |
| `events.py` | Trace event schema and emitter |
| `dates.py` | Human-readable date formatting |

### 5.2 MCP servers

| Module | Reaches its system via | Used by the agent? |
|---|---|---|
| `lms/browser_mcp_server.py` | **Playwright → rendered LMS web UI** | **Yes** — this is the runtime path |
| `ncal/browser_mcp_server.py` (`build_server`) | **Playwright → Nextcloud** | **Yes** |
| `lms/direct_mcp_server.py` | SQLModel → SQLite, no browser | **No** — kept deliberately as the conventional-integration counterpart, and as an interface for external MCP clients. The agent must never connect to it, or leave management would stop being browser-driven and contradict ADR-001. |

Servers are independent of one another. The agent exposes no locally defined LMS,
calendar, or cross-system orchestration tool: every system capability offered to
the model must be discovered from exactly one connected MCP server.

**Duplicate tool names are rejected at connect time** with a startup error rather
than silently shadowed, since the tool name is the client's routing key.

### 5.3 The `data-testid` contract

`web/src/testids.ts` and `agent/browser.py` reference the same identifier strings.
Display formatting and machine reading are deliberately decoupled: table rows carry
`data-start` / `data-end` ISO attributes, so a row can read
`"23 – 24 December 2026"` to a human while the agent reads unambiguous dates.
Changing the display format cannot break a tool.

### 5.4 Date handling

Small models fail at date arithmetic. `prompt.py` precomputes every nearby date —
each day of this week and next, explicit `"next <weekday>"` phrases, and a
month-to-year lookup table — so the model only ever performs a lookup, never a
calculation. Introduced after a model resolved "next week Thursday" to a Monday
(BUG-007).

---

## 6. Interface contract: the tool catalogue

16 verbs. An employee is shown 13; the three manager verbs are withheld from the
schema *and* refused in `_dispatch`, because schema filtering is a hint to the
model and not enforcement.

### 6.1 Leave management

| Verb | Type | Notes |
|---|---|---|
| `goto_page` | navigation | `dashboard \| apply_leave \| my_leaves \| approvals` |
| `read_balances` | read | Allocated / used / pending / available per type |
| `read_leave_requests` | read | ISO dates plus display text; status filter normalised (BUG-026) |
| `read_holidays` | read | Reads the visible holiday table on the dashboard |
| `validate_leave` | read | Fills the form, clicks **Check request**, and reads its visible result; writes nothing |
| `apply_leave` | **mutation** | Five sequential gates; see [§8](#8-safety-model). On success it offers the mirroring calendar entry ([§6.5](#65-keeping-leave-and-the-calendar-in-step)) |
| `cancel_leave` | **mutation** | MCP-defined `request_id`; the model first reads the matching request through MCP. On success it offers to remove that leave's calendar entry ([§6.5](#65-keeping-leave-and-the-calendar-in-step)) |

### 6.2 Calendar

| Verb | Type | Notes |
|---|---|---|
| `list_events` | read | Preset range, a single `date`, or a `start`/`end` span at any distance (BUG-029) |
| `create_event` | **mutation** | Title grounded in the user's words; fields read back before saving (BUG-022). `all_day` occupies whole days and rejects times sent with it; `end_date` spans several |
| `delete_event` | **mutation** | Exact title only; verified by re-reading the day (BUG-023) |

### 6.5 Keeping leave and the calendar in step

A leave request and the day blocked out on a calendar are two facts about the
same absence, in two systems that know nothing about each other. The agent keeps
them in step, and **asks every time**:

| LMS change | Offer | On yes |
|---|---|---|
| `apply_leave` succeeds | "Shall I also block *dates* out on your calendar as `Leave: <reason>`?" | all-day event across those days |
| `cancel_leave` succeeds | "Shall I also remove `Leave: <reason>` from your calendar?" | that event deleted (to the calendar's trash) |

**Two decisions, asked in order — not one.** The offer comes *after* the LMS
write has really happened, so it can be declined for free: a "no" leaves the
leave exactly as filed, and the entry can be asked for later. An earlier version
folded the calendar into the leave's own confirmation, one yes for both. That
read well and was wrong twice over: it bound writes to two different systems to a
single answer, and it let the question promise something that could then fail
(BUG-037).

**The cancel half is not optional.** Without it the calendar goes on saying the
person is away on a day they are working, and nothing in the chat says otherwise
— the silent-wrong-state failure this codebase treats as worst (BUG-038).

Three properties, in order of how badly getting them wrong would hurt:

| Property | Why | How |
|---|---|---|
| It cannot undo the LMS change | The leave is filed, or cancelled, and irreversible before this runs | Every failure returns as a report beside it, never as an exception, and never as a failed leave |
| It cannot guess which event | Deleting the wrong entry cannot be undone | The day is read first, matched against the exact title this feature would have written, and the user is shown that title. No match, no question |
| It cannot invent | The title goes onto a real calendar | It is the user's own reason, already grounded by the gate above it (BUG-015) |

Each offer is answered three ways, not two. A plain no declines; a plain yes
acts; **anything else is treated as information, not refusal** — the reply goes
back to the model verbatim so it can act on what was actually asked for. "yes but
from 9 am to 1 pm" is a yes with a correction attached, and reading it as a no
threw away both halves (BUG-039). It is also how a request the offer itself
cannot express is served: the offer only writes all-day events, so a part-day
request is routed to `create_event`, which is already gated and grounded.

A declined or unclear offer is not a failure and leaves no ledger line — a record
of verified actions should not carry an entry for something nobody did. A
*failed* one gets its own line, because then the two systems really do disagree.

### 6.3 Manager-only

| Verb | Type | Notes |
|---|---|---|
| `read_pending_approvals` | read | The only trustworthy source of request ids |
| `approve_leave` | **mutation** | Confirmation built from the live queue, not the model's claim |
| `reject_leave` | **mutation** | Note required, and grounded in the manager's own words |

### 6.4 Control

| Verb | Type | Notes |
|---|---|---|
| `ask_user` | control | Pauses the run and awaits a human reply |
| `finish` | control | Ends the run; blocked as a first action (BUG-002) |
| `screenshot` | debug | Real PNG, for humans only — the model receives text |

**Two verbs, not one boolean.** `approve_leave` and `reject_leave` exist separately
rather than as `decide_leave(approve: bool)` because a flipped boolean is the worst
single mistake this system can make — it lands on a third party's record — and a
boolean argument is exactly what a small model inverts. Both route into one gated
handler, so nothing is duplicated while the model's choice stays unambiguous.

---

## 7. Control flow

### 7.1 The loop

```
1. Build context     system prompt + date anchors + role-filtered schemas
2. Call the model    full message array re-sent every turn (stateless)
3. Emit thought      the model's commentary, streamed to the console
4. Extract call      exactly one tool per turn; extras politely refused
5. Validate          argument shape and enum values checked in code
6. Gate              completeness → grounding → weekday → pre-flight → confirmation
7. Execute           real clicks and keystrokes via Playwright
8. Record            outcome taken from the tool result, never the model's account
9. Append and loop
```

Budgets: **12 steps** per task, **3 retries** per tool. A bare-text nudge does not
consume a step — it is a correction, not progress (BUG-024).

### 7.2 How context reaches the model

```
Live DOM  →  CDP scalar reads (.inner_text on data-testid nodes)
          →  Python dict
          →  JSON string in a role:"tool" message
          →  re-sent in full every turn (stateless)
          →  flattened to tokens by the chat template
```

The model operates only on plain tokens derived from JSON we chose to extract. No
HTML, no accessibility tree, no pixels.

---

## 8. Safety model

Every guardrail below exists because of an observed failure, not speculation. The
Origin column is the traceability link into [BUGS.md](BUGS.md).

### 8.1 Guardrail register

| ID | Guardrail | Prevents | Origin |
|---|---|---|---|
| GR-01 | One tool call per turn | Small models composing calls badly | design |
| GR-02 | Schema and enum validation | Malformed arguments reaching the browser | design, BUG-026 |
| GR-03 | Step and retry budgets | Infinite loops | design |
| GR-04 | Confirmation gate — cancel | Destructive action without consent | design |
| GR-05 | Confirmation gate — apply | A booking the user never approved | BUG-005 |
| GR-06 | Verified-outcome ledger | The model narrating success that never happened | BUG-001 |
| GR-07 | `finish` blocked as first action | Fabricated success with zero tool calls | BUG-002 |
| GR-08 | Budgeted bare-text nudge | A run dying on prose mid-correction | BUG-003, BUG-012 |
| GR-09 | Three-way confirmation parsing | Reading "it's a doctor appointment" as "no" | BUG-006 |
| GR-10 | Complete-before-confirm | Asking approval for a half-filled request | BUG-011 |
| GR-11 | Weekday cross-check | "next friday" resolving to a Tuesday | BUG-012 |
| GR-12 | Pre-flight validation | Confirming a request that then fails | BUG-013 |
| GR-13 | Code-generated explanations | The model paraphrasing away the actual reason | BUG-014 |
| GR-14 | Reason grounding | The model inventing "Family gathering" | BUG-015 |
| GR-15 | Manager role check in `_dispatch` | An employee reaching an approval verb | design |
| GR-16 | Approval existence check | Deciding on a request not in the queue | design |
| GR-17 | Decision-note grounding | Inventing why someone's leave was refused | design |
| GR-18 | Confirmation ledger | Re-asking after a browser flake | BUG-018, BUG-028 |
| GR-19 | Post-write failures never auto-retried | A duplicate event from a retried save | BUG-018 |
| GR-21 | Pre-save field read-back | Saving a title the human never confirmed | BUG-022 |
| GR-22 | Delete verified against the page | Reporting a deletion that never happened | BUG-023 |
| GR-23 | Forced re-fetch before reads | Acting on a list missing recent rows | BUG-025 |
| GR-24 | Filter values normalised or refused | An unusable filter reading as "you have nothing" | BUG-026 |
| GR-26 | Single confirmation per intent | One decision costing two or three answers | BUG-030, BUG-033 |
| GR-27 | Time-range sanity | An event ending before it starts | BUG-031 |

### 8.2 Confirmation model

A confirmation is **built from the record, never from the model's arguments**. An
approval names the employee, leave type, dates and working-day count read from the
live queue, so the model cannot misdescribe what it is about to approve even if it
tries.

One user decision costs one answer. The gate's confirmation and the model's own
`ask_user` are two channels onto the same question; a yes arriving on either settles
the pending intent, keyed on every field the human was shown (BUG-033).

---

## 9. Security model

### 9.1 Authentication (ADR-004)

The agent has **no credential-handling code whatsoever** — no password fields, no
credential storage, no automated sign-in. When a task requires a system the user is
not authenticated to, the agent navigates to that system's login page, emits an
`awaiting_auth` event, and blocks until a human completes the sign-in.

*Rationale.* Beyond the obvious safety argument, this keeps the design honest: an
agent that cannot authenticate itself cannot silently act as someone else, and the
code stays safe to point at a real production instance.

### 9.2 Session handling

**Session lifetimes follow NIST SP 800-63B AAL2.** That is the assurance level an
internal HR system belongs at: a leave record carries personal data, and a reason
such as "doctor appointment" is health information by implication. AAL2 requires
reauthentication *at least every 12 hours regardless of activity*, and *after 30
minutes of inactivity*. OWASP ASVS v4.0 §3.3 (Session Termination) requires the
same pair — an idle timeout and an absolute one — and its guidance for
applications of this sensitivity lands in the same range.

| Setting | Value | Where | Standard |
|---|---|---|---|
| Absolute session lifetime | **12 h** (43 200 s) | `LMS_SESSION_ABSOLUTE_SECONDS` | NIST 800-63B §7.2 (AAL2) |
| Idle timeout | **30 min** (1 800 s) | `LMS_SESSION_IDLE_SECONDS` | NIST 800-63B §7.2 (AAL2) |
| Nextcloud idle timeout | **30 min** (1 800 s) | `session_lifetime` | aligned to the above |
| Nextcloud "stay logged in" | **12 h** (43 200 s) | `remember_login_cookie_lifetime` | capped to the absolute limit |
| Nextcloud session heartbeat | **off** | `session_keepalive` | an open tab must not defeat the idle timeout |
| OAuth2 `state` cookie | **10 min**, single use | `sso.py` | OAuth 2.0 Security BCP (short-lived, single-use) |

Both LMS limits are **enforced server-side**, which they previously were not.
`auth.py` used `URLSafeSerializer`, which embeds no timestamp, so `loads()` could
not expire anything: the "8 hour" limit was only the cookie's `max-age`, a hint to
the browser and no obstacle to replaying the value. Sessions were in effect
eternal. It now uses `URLSafeTimedSerializer` — the signer's own timestamp is the
idle clock, and a `started_at` in the payload is the absolute one.

**The idle window slides; the session's birthday does not.** Every authenticated
request re-issues the cookie with the original `started_at`, so a session touched
every 29 minutes still expires at 12 hours. Extending the absolute lifetime by
staying busy is the failure mode idle timeouts are known for.

Two consequences of the two systems being separate, both deliberate:

- The LMS session is captured via Playwright `storage_state` and reused across
  runs; a forced re-authentication toggle is available in both consoles.
- The LMS authenticates through Nextcloud via OAuth2, so one sign-in covers both
  systems *at that moment* — but the sessions then expire independently and either
  may prompt on its own. Nextcloud's defaults (24 h idle, 15-day "stay logged in")
  used to make this asymmetric enough that a live LMS session routinely outlived
  the calendar one, and vice versa; aligning both to AAL2 removes most of that
  drift, though not the principle (see BUG-037, BUG-038).
- Session validity is checked against each system's own identity endpoint. Inferring
  it from a redirect URL produced a false "signed in" for every request (BUG-021).

### 9.3 Known gap: the session signing key is a committed default

**Deliberately not fixed yet, so that a fresh clone runs without setup.** Recorded
here because it is a real defect, understood, and deferred on purpose rather than
missed.

`lms/app/auth.py` falls back to `LMS_SECRET_KEY="dev-secret-change-me"`, a value
also present in `run.sh` and `.env.example` and therefore public to anyone with
the repository. It is the HMAC key signing session cookies, so it can be used to
mint a valid session for any `user_id` with no password and no Nextcloud —
demonstrated during review by forging a manager session that the API accepted.
The AAL2 lifetimes in [§9.2](#92-session-handling) are correct limits on a
forgeable token; they do not make it unforgeable.

Classification: **CWE-321** (Use of a Hard-coded Cryptographic Key), **CWE-798**.
Violates **OWASP ASVS v4.0 §2.10 / §6.4** (secrets must not be hard-coded in
source).

The fix, when it is wanted, is three small changes:

1. Drop the fallback. If `LMS_SECRET_KEY` is unset, mint `secrets.token_urlsafe(32)`
   — 256 bits, meeting **NIST SP 800-57 Part 1 Rev.5** for symmetric keys — and
   persist it to a gitignored file with mode `0600`. Every clone then has its own
   key and none is in the repository.
2. Refuse to start on the literal `dev-secret-change-me` or an empty value. A
   silent fallback is how this survived; `.env.example` should carry a comment,
   not a value.
3. Accept that rotating the key invalidates every existing session. That is
   correct here — the existing ones are forgeable and should die. Graceful
   rotation via itsdangerous `fallback_signers` is the production answer and
   unnecessary at this stage.

**Why it is deferred:** step 2 would stop the project starting for anyone whose
`.env` still carries the default, which is the wrong trade while the priority is
that a reviewer can clone and run it. This is a local, single-user prototype with
no production deployment planned. In a real deployment the key would be injected
from a secrets manager and never written to a filesystem at all.

Also outstanding from the same review, and lower severity: the OAuth2 flow has no
PKCE (acceptable for a confidential client under OAuth 2.0, required by OAuth
2.1); any Nextcloud account self-provisions an LMS `employee`; and identity is
joined on email, so an address change orphans a leave history.

### 9.4 Input handling

Session ids arriving over HTTP are resolved against the traces directory and
rejected if they escape it. Model output rendered in the consoles is HTML-escaped
before any markdown conversion.

---

## 10. Observability

Every step emits a structured event, streamed to the console over WebSocket and
persisted to `traces/{run_id}.jsonl`.

| Event | Carries |
|---|---|
| `user_message` | The task as requested — gives a stored run its title |
| `thought` | The model's commentary for that turn |
| `tool_call` / `tool_result` | The verb, its arguments, and its actual result |
| `retry` | Which guardrail fired and why |
| `awaiting_auth` / `auth_ok` | Authentication handshake, per system |
| `usage` | Prompt / completion / reasoning tokens for the turn |
| `final` | Summary, verified actions, and the run's token total |

### 10.1 Traces as measurement

Because every guardrail emits an event when it fires, **the trace log is a
measurement instrument**. Swap the model, run a fixed task set, and count the
rejections — invented reasons, weekday mismatches, bare-text nudges — for an
empirical answer to which guardrails remain load-bearing.

Traces carry cost alongside behaviour, so models can be compared on price and
quality together:

| Measured | Value |
|---|---|
| Fixed prefix (system prompt + schemas) | **4,875** tokens employee / **5,517** manager |
| Tool results in a median run | **~124** tokens |
| Reasoning tokens per turn (`nvidia/nemotron`) | **~900**, even for a trivial call |
| Median run (3 turns) | **~18,000** tokens |

Two structural consequences. The loop is stateless, so a three-turn task re-sends
that prefix three times — **most input cost is instructions, not information**. And
on a reasoning model most output tokens are thinking the user never sees, which is
why request-capped free tiers (50/day ≈ 16 runs) exhaust long before anything else.

---

## 11. Verification strategy

**200 tests passing, 1 skipped.** Browser-driven tests run against the live
application rather than mocks: if they pass, the tools genuinely work.

| Suite | Covers |
|---|---|
| `lms/tests/` | Business rules — working days, holidays, overlap, balance refunds, cancellation windows |
| `tests/test_agent_loop.py` | Loop control flow and every guardrail in [§8.1](#81-guardrail-register) |
| `tests/test_browser_tools.py` | Each verb against a live LMS |
| `tests/test_approvals.py` | Manager verbs, their gates, and role-gated schema exposure |
| `tests/test_calendar_gates.py` | Calendar gates: ledger, precondition, move, delete, auth probe |
| `tests/test_leave_calendar_sync.py` | Approved leave reaching the calendar ([§6.5](#65-approved-leave-on-the-calendar)) — one confirmation, all-day span, and a calendar failure never reported as a failed application |
| `tests/test_dates.py`, `test_date_anchors.py`, `test_weekday_check.py` | Date handling and year boundaries |

The single skip is `test_cancel_already_started_leave_is_rejected`, which requires a
past-dated *approved* request. The application cannot create one — backdating is
refused except for sick leave — so it depends on seeded history and reports a skip
rather than failing as though the product were broken.

---

## 12. Operations

Setup and run instructions live in [README.md](README.md). Summary:

| Concern | Value |
|---|---|
| Entry point | `./run.sh` — starts the LMS API, LMS web, and the agent |
| Configuration | `.env` (see `.env.example`); LLM provider is a config change, not a code change |
| Consoles | `/` classic two-pane · `/v2` session history, inline traces, token meter |
| Requirement | The LLM must support tool calling |
| Tests | Require the LMS to be running |

---

## 13. Known limitations

### 13.1 Functional

| Limitation | Detail |
|---|---|
| No leave editing | Apply and cancel only; no modify-in-place |
| Half-day support | Present in API, schema and model, but rarely exercised |
| Single-session | One browser, one connection; not multi-user |
| Session key is a committed default | Sessions can be forged. Understood and deliberately deferred so a fresh clone runs without setup — see [§9.3](#93-known-gap-the-session-signing-key-is-a-committed-default) |
| Conversation memory is a digest | Prior tasks carry as one (task, answer) pair each, not their full transcripts; tool results from earlier tasks are not replayed |

### 13.2 By design

| Limitation | Rationale |
|---|---|
| Screenshots are human-only | `llm.py` sends text only. Visual content is unreachable without a vision model and a real architectural change (ADR-002) |
| Weekday check ignores negation | "not Tuesday, make it Friday" names both weekdays. Reliable negation handling is NLP beyond this scope |
| Reason grounding rejects paraphrase | Say "I'm sick" and a reason of "illness" is refused. Strict deliberately; the tightest constraint in the system |
| Legacy conversation grouping is inferred | Runs recorded before conversations had an identity are grouped by a 30-minute gap in their timestamps, at read time. Traces are never rewritten |

### 13.3 Model-dependent

Behaviour varies substantially by model, and the trace log quantifies it
([§10.1](#101-traces-as-measurement)). Observed with the current hosted model:
prose instead of a tool call on the opening turn of most runs — caught by GR-08 —
and roughly 900 reasoning tokens per call regardless of task complexity.

---

## 14. Glossary

| Term | Meaning |
|---|---|
| **ADR** | Architecture Decision Record — a numbered, citable design decision ([§3](#3-architecture-decisions)) |
| **Gate** | Deterministic check in `loop.py` that a tool call must pass before execution |
| **Grounding** | Requiring user-supplied text (a reason, a title) to trace to the user's own words |
| **Guardrail (GR-nn)** | A safety property enforced in code ([§8.1](#81-guardrail-register)) |
| **Ledger** | Record of what actually happened, built from tool results rather than model claims |
| **MCP** | Model Context Protocol — the interface `lms/direct_mcp_server.py` and `ncal/browser_mcp_server.py` expose |
| **Run** | One task, from user request to `finish`; one trace file |
| **Verb** | A high-level tool the model may call ([§6](#6-interface-contract-the-tool-catalogue)) |
