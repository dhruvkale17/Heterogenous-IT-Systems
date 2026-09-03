# Defect log

**38 historical defects, each with a recorded root cause and fix.** Regression
tests remain for capabilities still present in the current architecture. The
guardrail register in [ARCHITECTURE.md §8.1](ARCHITECTURE.md#81-guardrail-register)
links retained protections back to the failures that motivated them.

> Architecture note (2026-08-18): the agent-level `move_event`,
> `block_calendar`, and date-based `cancel_leave` wrapper described in historical
> entries below were subsequently removed. The current agent exposes system tools
> only when they are discovered from an LMS or Calendar MCP server.

---

## Summary for reviewers

### How these were found

Almost none came from the test suite. They came from **reading execution traces of
real runs**: every step the agent takes is recorded to `traces/{run_id}.jsonl`, and
working through those logs is what exposed behaviour that looked fine from the
outside. Each entry cites the trace it was found in.

The order matters: observe a real failure → find the root cause → fix it in code →
write a regression test that reproduces the original failure → record it here.

### The finding this log supports

> **A prompt rule is not enforcement. If correctness matters, put it in code.**

This is the project's central claim about building LLM agents, and it is supported
by roughly a dozen independent instances rather than opinion. Every time a
correctness property was expressed as an instruction to the model, the model
eventually violated it. Every guardrail that held was deterministic code the model
could not bypass — BUG-001, BUG-005, BUG-014 and BUG-015 are the clearest cases.

A corollary appears later, in BUG-026: **a schema is documentation, not a runtime
guarantee.** The tool schema declared an enum; nothing enforced it, and an
out-of-range value silently produced an empty result the agent then reported as
fact.

### The four most instructive defects

| | Why it matters |
|---|---|
| **BUG-001** — the model narrated a success that never happened | Established that tool results, not model claims, are the only admissible evidence. The verified-outcome ledger exists because of this. |
| **BUG-022** — an event was saved with a title the user never confirmed | The tool reported success *while writing the wrong data*. Verifying that a call did not raise is not verifying that it did the right thing. |
| **BUG-025** — pages never re-fetched, so reads silently missed rows | Errors described the wrong problem entirely ("already resolved, or wrong id" about a request created seconds earlier). It also turned out to be the cause of a long-standing intermittent test failure. |
| **BUG-021** — an authentication check reported "signed in" unconditionally | Self-inflicted: introduced by the fix for an earlier bug. Two wrong assumptions cancelled each other out and produced a confident false positive. |

### Patterns worth carrying forward

1. **Silence is a failure mode.** An empty list from a broken filter, an unrendered
   page read as "no events", a delete that quietly did nothing — each was reported
   to the user as fact. Absence of an error is not evidence of success.
2. **Confirmations must be built from the record.** Anything the model supplies can
   be misdescribed; anything read from the live system cannot.
3. **A fix is not done until it is verified against reality.** Several fixes here
   introduced or masked further defects, caught only by reading the system back.

---

## Conventions

Every bug gets an entry: when it was found, what it was, how it was fixed, and when
the fix landed. This file is append-only — new bugs get a new entry with the same
structure, never edited into an existing one.

Template for new entries:

```
## BUG-XXX: <title>

- **Found:** <timestamp> — <how it was discovered>
- **Severity:** <low|medium|high>

### Description
<what's actually wrong, with concrete evidence - trace file names/paths,
exact quotes, reproduction steps>

### Fix
- **Fixed:** <timestamp>
- **Change:** <what changed, file:line references>
- **Regression test:** <test name/path>
- **Verified:** <how - e.g. "48/48 suite passing on a fresh seeded DB">
```

---

## BUG-001: `finish` can narrate success for a mutation that was never retried

- **Found:** 2026-08-02, ~12:05–12:08 CEST — during manual testing via the console
- **Severity:** High (silently misleads the user about real leave-request state)

### Description
User asked the agent to cancel several leave requests in one task. The
model cancelled request #2 successfully, had cancellation of request #3
denied by the human confirmation gate, asked its own follow-up confirmation
question, got "yes" — but never actually retried `cancel_leave` on #3. It
then called `finish` claiming: *"Leave Request #3 has been cancelled after
confirmation."* The real database still showed #3 as `pending`. The model's
own narration was the only place this "success" existed.

### Fix
- **Fixed:** 2026-08-02, ~12:10 CEST (implemented and verified before the
  "restart agent orchestrator with the ledger fix" step)
- **Change:** [`agent/loop.py`](agent/loop.py) — every `apply_leave` /
  `cancel_leave` attempt is now recorded from its *actual tool result*
  (`_record_mutation`, never from what the model claims) into
  `self.mutation_log`. `_finish()` appends this as a deterministic
  "Verified outcome" ledger to whatever the model writes, so a false claim
  is still shown but can no longer be the last word.
- **Regression test:**
  [`tests/test_agent_loop.py::test_ledger_corrects_a_false_finish_summary`](tests/test_agent_loop.py)
  — reproduces the exact scenario (cancel one, deny the second, model asks
  again and gets "yes" but never retries, then lies in `finish`) and asserts
  both the ledger correction and the real database state.
- **Verified:** Full suite passing (43/43 at the time); test rerun 4x
  back-to-back against the live dev DB with no reset in between to rule out
  flakiness.

---

## BUG-002: `finish` could be called as a run's very first action, with nothing checked and nothing done

- **Found:** 2026-08-02, ~17:35–17:37 CEST — during a second round of manual
  testing via the console (traces
  [`f0683f6ab638.jsonl`](traces/f0683f6ab638.jsonl) and
  [`3df66306b5dd.jsonl`](traces/3df66306b5dd.jsonl), discovered by
  systematically re-reading every trace file from that session)
- **Severity:** High — a strictly worse variant of BUG-001

### Description
Two runs consisted of exactly one event: the model calling `finish`
immediately, with zero prior tool calls of any kind.
`f0683f6ab638.jsonl` claimed *"Your leave request has been cancelled
successfully"* without ever calling `read_leave_requests` or `cancel_leave`.
`3df66306b5dd.jsonl` claimed *"Task completed."* the same way. The BUG-001
ledger fix could not catch this: the ledger only corrects a claim against a
tool result that was actually *attempted* — with zero tool calls,
`mutation_log` stays empty and there is nothing to contradict the
fabrication, so it passed straight through untouched.

### Fix
- **Fixed:** 2026-08-02, 17:45 CEST
- **Change:** [`agent/loop.py`](agent/loop.py) (`run()`, around the
  `if name == "finish":` branch) — `finish` is now rejected with a tool
  error ("check real state first ... or ask_user, then finish") unless at
  least one other tool (a read, `ask_user`, or a mutation) has already
  executed in this run, tracked via a new `any_tool_executed` flag. The
  rejection reuses the existing `retry_counts` / `max_retries` machinery, so
  a model that keeps trying to shortcut still terminates cleanly via the
  existing give-up path rather than looping forever.
- **Regression tests:**
  [`tests/test_agent_loop.py::test_finish_rejected_as_first_action_with_no_prior_tool_call`](tests/test_agent_loop.py) —
  scripts a first-move `finish` with a fabricated claim, asserts it's
  rejected and the fabricated text never becomes the run's actual output,
  and that a real tool call afterward unblocks a legitimate `finish`.
  [`tests/test_agent_loop.py::test_repeated_first_move_finish_gives_up_cleanly`](tests/test_agent_loop.py) —
  a model that never stops trying still ends via the retry budget.
- **Verified:** Full suite (48/48, including the 4 new tests for BUG-002/003)
  passing on a freshly reseeded database.

---

## BUG-003: a plain-text reply with no tool call silently ends the task, dropping the model's own question

- **Found:** 2026-08-02, ~17:33–17:36 CEST — same testing round as BUG-002
  (traces [`264936f501f0.jsonl`](traces/264936f501f0.jsonl),
  [`192483a852aa.jsonl`](traces/192483a852aa.jsonl),
  [`4ad9528420f5.jsonl`](traces/4ad9528420f5.jsonl))
- **Severity:** Medium — a conversational-continuity gap, not a data-safety issue

### Description
Three runs show the model asking a clarifying or confirming question in
plain prose (e.g. *"Do you want to cancel the approved Annual Leave request
from June 18 to June 22, 2026?"*) instead of calling the `ask_user` tool.
`agent/loop.py`'s `run()` treated any assistant turn with no `tool_calls` as
a final answer, ending the run immediately. Confirmed architecturally: each
incoming task message starts a brand-new `loop.run()`
([`agent/server.py:122`](agent/server.py)) with `messages` rebuilt from
scratch ([`agent/loop.py`](agent/loop.py), top of `run()`) — so a human's
reply to one of these "questions" started an entirely new run with no
memory of having asked it, rather than continuing the same exchange.

### Fix
- **Fixed:** 2026-08-02, 17:45 CEST
- **Change:** [`agent/loop.py`](agent/loop.py) (`run()`, the
  `if not tool_calls:` branch) — the first time a turn produces no tool
  call, the loop now appends a one-time nudge ("you must respond with a
  tool call... call ask_user... or call finish...") and continues the same
  run instead of ending it, tracked via `nudged_for_tool_choice`. Only if
  the model *still* doesn't call a tool after that one nudge does the run
  end as before — this bounds the fix to at most one extra LLM turn and
  never affects a model that already calls tools correctly.
- **Regression tests:**
  [`tests/test_agent_loop.py::test_bare_text_reply_is_nudged_before_ending_the_run`](tests/test_agent_loop.py) —
  scripts a bare-text question, asserts the run continues, the nudge appears
  in the transcript, and a proper `ask_user` call afterward reaches a real
  `finish`.
  [`tests/test_agent_loop.py::test_bare_text_still_ends_run_if_model_ignores_the_nudge`](tests/test_agent_loop.py) —
  a model that ignores the nudge twice still terminates on the second bare
  reply, matching the pre-fix fallback behavior.
- **Verified:** Full suite (48/48) passing on a freshly reseeded database.

### BUG-004 (follow-up, found live-testing the BUG-003 fix): the nudge fired but was invisible in the trace

- **Found:** 2026-08-02, 20:48–20:50 CEST — live end-to-end verification of
  BUG-002/003 against the real LM Studio model, run in the console
  (traces [`86c8fe5864ad.jsonl`](traces/86c8fe5864ad.jsonl) and
  [`8b8308a24454.jsonl`](traces/8b8308a24454.jsonl))
- **Severity:** Low (observability only — the fix itself worked correctly)

#### Description
Asked the live agent "Cancel my leave" (deliberately ambiguous). It properly
called `ask_user`, then `read_leave_requests`, then hit a bare-text turn —
exactly the case the nudge exists for. Reconstructing the trace event
sequence turn-by-turn showed the run correctly *did not* end there (the
nudge's step is invisible by design — it only appends a message and
`continue`s, with no `emitter.emit` call), and the very next model turn was
a real tool call, proving the nudge worked. But because nothing about the
nudge is logged, confirming this required manually counting LLM turns
against `any_tool_executed`/`nudged_for_tool_choice` state instead of just
reading the trace — a real, avoidable gap. (Separately, the model *did*
eventually hit its one-nudge limit on a later bare-text repeat, and the run
correctly ended per the bounded fallback in
[`8b8308a24454.jsonl`](traces/8b8308a24454.jsonl); the human's next reply
then started a fresh run with no memory of the prior exchange — a real, but
separately-scoped, cross-run continuity limitation, not something BUG-003
was meant to solve.)

#### Fix
- **Fixed:** 2026-08-02, 20:57 CEST
- **Change:** [`agent/loop.py`](agent/loop.py) — the nudge branch now emits
  a `RETRY` event (`tool: "(no tool call)"`) before appending the nudge
  message, so it shows up in the trace exactly like every other correction
  event instead of only being inferable from turn-counting.
- **Verified:** Full suite (48/48) re-passing after the change, on a freshly
  reseeded database.

---

## BUG-005: `apply_leave` had no confirmation gate — a vague request submitted a full 5-day booking with no leave type or reason ever confirmed

- **Found:** 2026-08-04, ~14:42 CEST — manual testing via the console
  (trace [`b0e2608a6915.jsonl`](traces/b0e2608a6915.jsonl))
- **Severity:** High — a real, binding leave request submitted with zero
  human confirmation

### Description
Asked the live agent *"I need to apply leaves next week."* Trace:
```
[5] read_holidays()
[7] apply_leave({"leave_type": "ANNUAL", "start": "2026-08-10", "end": "2026-08-14"})
[8] → ok, request #8, 5 days, pending
[9] finish("...5-day Annual Leave...")
```
No `ask_user` call anywhere. Two compounding causes, both confirmed against
the code:
1. [`prompt.py`](agent/prompt.py)'s precomputed `next week=` date anchor
   handed the model a fully-resolved 7-day range as if it were an
   unambiguous fact, so "next week" (which doesn't say how many days) was
   silently resolved to the whole work week.
2. Unlike `cancel_leave`, `apply_leave` had **no confirmation gate at all**
   in [`loop.py`](agent/loop.py)'s `_dispatch` — it was dispatched straight
   through. The only thing telling the model to check first was system
   prompt rule #4 ("ask if ambiguous"), a request the model didn't follow,
   with nothing in code to back it up. Leave type and reason were never
   asked about either — the model defaulted to `ANNUAL` with no reason.

### Fix
- **Fixed:** 2026-08-04, 15:09 CEST
- **Change:**
  - [`loop.py`](agent/loop.py) `_dispatch` — `apply_leave` now has a hard,
    unconditional confirmation gate mirroring `cancel_leave`'s exactly. The
    confirmation states the leave type, an accurate **working-day count**
    computed with the real `calculate_working_days` function imported
    directly from [`lms/app/services/leave_service.py`](lms/app/services/leave_service.py)
    (holidays fetched live via `read_holidays`, so it can never drift from
    what the server will actually compute), the dates, half-day flag if
    set, and the reason (or "no reason given"). Only an explicit yes
    proceeds to the real submission.
  - [`loop.py`](agent/loop.py) `_record_mutation` — fixed the `apply_leave`
    failure branch to check `result["message"]` (what a denied confirmation
    returns) before falling back to `"unknown error"`, matching the same
    fix already applied to `cancel_leave`'s branch.
  - [`prompt.py`](agent/prompt.py) — new rule #8: ask via `ask_user` for any
    of {dates, leave type, reason} the user's request left unspecified,
    rather than guessing.
  - [`tool_schemas.py`](agent/tool_schemas.py) — `apply_leave`'s description
    now states the orchestrator always confirms before submitting, so the
    model doesn't need to (redundantly) ask for that confirmation itself.
- **Regression tests:**
  [`tests/test_agent_loop.py::test_apply_leave_confirmation_shows_accurate_working_day_preview`](tests/test_agent_loop.py) —
  asserts the gate fires, the confirmation's day count matches an
  independently-computed expectation across a real holiday, and an
  affirmative reply submits for real.
  [`tests/test_agent_loop.py::test_apply_leave_denied_confirmation_blocks_submission`](tests/test_agent_loop.py) —
  asserts a denial leaves no pending request behind and is reported
  accurately in the ledger, not as "unknown error".
- **Verified:** Full suite (50/50) passing on a freshly reseeded database;
  both new tests rerun 3x back-to-back with no reset to confirm they don't
  collide with their own leftover data.

---

## BUG-006: a confirmation reply that wasn't a plain yes/no was silently treated as "no" — the user's actual words were discarded, never reaching the model

- **Found:** 2026-08-04, ~15:20 CEST — manual testing via the console. User
  applied for casual leave, the BUG-005 confirmation gate correctly asked
  and showed "no reason given," the user then replied with the reason
  ("it's a doctor appointment") instead of a plain yes/no, and the request
  was simply aborted without the reason ever being incorporated.
- **Severity:** High — real user input silently discarded, defeats the
  purpose of having an LLM reason over the conversation at all

### Description
Both confirmation gates (`apply_leave` from BUG-005, `cancel_leave` from
the original design) used a strictly binary check:
```python
reply = await self.ask_user(question)
if reply.strip().lower() not in AFFIRMATIVE:
    return {"ok": False, "message": "...user did not confirm."}
```
Any reply that wasn't an exact match for a word in `AFFIRMATIVE` was
treated as a flat decline - there was no negative-word detection at all,
just "not affirmative therefore no." Worse, the literal reply text was
never included in the returned result, so even a model willing to react to
it had no way to: the information was discarded before it ever reached the
`messages` transcript the model reads on its next turn.

### Fix
- **Fixed:** 2026-08-04, 15:53 CEST
- **Change:**
  - [`loop.py`](agent/loop.py) — new `_classify_confirmation_reply()`
    classifies a reply as `"yes"`, `"no"` (against real `AFFIRMATIVE` and
    `NEGATIVE` word sets), or `"unclear"`. Both `cancel_leave` and
    `apply_leave`'s gates now use this: `"unclear"` returns a result with
    `confirmed: false` and the user's **exact words** embedded in the
    message, explicitly instructing the model to incorporate the
    information and retry (or ask again) rather than assuming a decline.
    Nothing is cancelled or submitted on an unclear reply.
  - [`prompt.py`](agent/prompt.py) — new rule #9 telling the model
    explicitly to read an unclear confirmation reply for missing
    information and retry the same tool call with it included, and to never
    treat an unclear reply as a "no".
- **Regression tests:**
  [`tests/test_agent_loop.py::test_apply_leave_unclear_reply_surfaces_verbatim_text_not_a_false_no`](tests/test_agent_loop.py),
  [`tests/test_agent_loop.py::test_apply_leave_negative_reply_still_aborts_cleanly`](tests/test_agent_loop.py)
  (regression guard for genuine declines),
  [`tests/test_agent_loop.py::test_cancel_leave_unclear_reply_does_not_cancel`](tests/test_agent_loop.py) —
  the last one deliberately creates and cleans up its own request rather
  than depending on seeded request #2, after discovering mid-implementation
  that another pre-existing test in the same file legitimately cancels #2
  for real, making shared-seed-state assumptions unsafe regardless of test
  order.
- **Verified:** Full suite (53/53) passing on a freshly reseeded database.

---

## BUG-007: "next week Thursday" resolved to a Monday — the date anchors were incomplete and self-contradictory

- **Found:** 2026-08-04, ~16:07 CEST — manual testing via the console
  (trace [`82532d2884b3.jsonl`](traces/82532d2884b3.jsonl)); user asked for
  "next week thursday, casual leave" and had to correct the agent twice
- **Severity:** Medium — wrong dates proposed to the user; caught only
  because the BUG-006 fix let the correction reach the model

### Description
On Tuesday 2026-08-04, "next week thursday" was resolved to **2026-08-10**,
which is a Monday. The correct answer was 2026-08-13.

[`prompt.py`](agent/prompt.py)'s anchor block listed only two weekdays, and
the two disagreed with each other:
```
next Monday=2026-08-10     <- Monday of NEXT week
next Friday=2026-08-07     <- Friday of THIS week (not inside "next week" at all)
next week=2026-08-10..2026-08-16
```
`upcoming()` computed "the next occurrence of weekday N", while the
`next week` range was computed as a calendar week — so "next Friday" fell
outside the advertised "next week" range entirely. Worse, no anchor existed
for Tuesday, Wednesday, Thursday, Saturday or Sunday, so any request naming
one of those forced the model to compute an offset itself. That is exactly
the arithmetic the anchor block exists to eliminate, and the model got it
wrong: with only `next week=2026-08-10..2026-08-16` available it returned
the range's start date.

Considered and rejected: dropping the anchors and giving the model just
today's date to compute from. The evidence in this very trace argues
against it — the model failed at `range start + 3 days`, a single addition,
so moving *more* arithmetic onto a 7B-Q4 model is the wrong direction. The
anchors weren't wrong for being deterministic; they were wrong for being
incomplete and inconsistent.

### Fix
- **Fixed:** 2026-08-04, 16:34 CEST
- **Change:** [`prompt.py`](agent/prompt.py) — `build_date_anchors` now
  emits every day of this week and next week explicitly, each labelled with
  its weekday name and ISO date, with `today`, `in the past` and
  `weekend, not a working day` annotations. Both weeks are anchored to
  calendar Mondays, so the two blocks can no longer disagree about what
  "next" means. A closing instruction states that `"next <weekday>"` and
  `"next week <weekday>"` both refer to the Next week block, `"this
  <weekday>"` to the This week block, and that genuinely ambiguous wording
  should go to `ask_user` rather than being guessed.
- **Regression tests:** [`tests/test_date_anchors.py`](tests/test_date_anchors.py)
  — 20 pure-function assertions across six `today` values (Monday, midweek,
  Friday, both weekend days, and a late-December date spanning the year
  boundary): every weekday of both weeks present and correct, no
  current-week date ever appearing under "Next week", correct `today`/
  weekend marking, and an explicit assertion of the exact BUG-007 case
  (`Thursday = 2026-08-13`, and `Thursday = 2026-08-10` absent).
- **Verified:** Full suite (74/74) passing.

---

## BUG-008: the "Verified outcome" footer turned a normal confirmation conversation into a list of failures

- **Found:** 2026-08-04, ~16:07 CEST — same trace as BUG-007; user asked
  why a successful application ended with a long footer re-listing things
  that had already been resolved in the chat
- **Severity:** Low (presentation), but it actively undermined trust in the
  ledger by crying wolf on a clean run

### Description
A single successful leave application produced this final message:
```
Your casual leave request for August 13th has been successfully submitted. It is currently pending approval.

Verified outcome (from system records, not the model's account):
- Apply leave for CASUAL (2026-08-10 to 2026-08-10) did NOT succeed: The user did not give a plain yes/no...
- Apply leave for CASUAL (2026-08-13 to 2026-08-13) did NOT succeed: The user did not give a plain yes/no...
- Applied leave: request #10 (CASUAL, 2026-08-13 to 2026-08-13) - succeeded.
```
Two problems compounded:
1. `_record_mutation` logged **unclear-confirmation results** (the BUG-006
   path) as mutation attempts. They are not attempts — nothing is submitted
   or cancelled — they are steps in the confirmation handshake that the user
   just lived through in the chat.
2. `_finish` appended the footer whenever the log was non-empty, including
   for a single plain success where the model's own one-line summary
   already said the same thing.

### Fix
- **Fixed:** 2026-08-04, 16:34 CEST
- **Change:** [`loop.py`](agent/loop.py) —
  - `_record_mutation` returns early on `result["confirmed"] is False`, so
    unclear-confirmation handshake steps never enter the ledger. The model
    still receives the full result verbatim (BUG-006 is untouched); only the
    user-facing footer skips it.
  - New `_ledger_is_worth_showing()` suppresses the footer for a single
    mutation that succeeded, and shows it whenever there is something it
    could actually catch: any failure or denial, or two or more mutations in
    one run — multi-step runs being precisely the BUG-001 case.
  - The `FINAL` trace event still carries the complete `verified_actions`
    list regardless, so the trace keeps full fidelity while the chat text is
    trimmed.
- **Regression tests:**
  [`tests/test_agent_loop.py::test_ledger_still_shown_when_several_mutations_happen`](tests/test_agent_loop.py)
  — new test proving the BUG-008 cleanup cannot silently undo BUG-001's
  protection: two successful cancellations in one run must still both be
  listed. The existing BUG-005/006 tests were updated to assert the split
  explicitly — the user's verbatim words must reach the model via the tool
  result, while `"Verified outcome"` must be absent from the user-facing
  text for a handshake step. Coverage is not weakened: the assertion that
  moved was on presentation, and the assertion that matters (the model
  receives the words) is now asserted directly rather than inferred from
  the footer.
- **Verified:** Full suite (74/74) passing on a freshly reseeded database,
  **and twice consecutively with no reset in between** — see below.

---

## BUG-009 (test infrastructure): the suite could not be run twice without wiping the database

- **Found:** recurring throughout 2026-08-02 → 2026-08-04; repeatedly cost
  time by producing failures that looked like product regressions but were
  stale fixture data. Previously logged here as a "known non-bug"
  workaround (`rm lms.db` before every run) rather than being fixed.
- **Severity:** Low (tests only) — but it masked real signal, which is worse
  than it sounds: every suite failure had to be manually triaged as
  "real bug or just stale data?" before it could be trusted.

### Description
Several tests hardcoded seeded request ids (`request_id: 2`) or fixed dates,
and mutated shared state without cleaning up. Two concrete clashes:
`test_cancel_confirmed_actually_cancels` genuinely cancels request #2, so
`test_cancel_requires_confirmation_and_honours_no` (asserting #2 is still
`approved`) failed on any rerun. Separately, four newer tests all shared the
same `_next_christmas_range()` dates, so they tripped the server's real
OVERLAP rule against each other within a single run.

### Fix
- **Fixed:** 2026-08-04, 16:34 CEST
- **Change:** [`tests/test_agent_loop.py`](tests/test_agent_loop.py) — new
  `_distinct_weekday(slot)` helper returns a future working day unique per
  caller, skipping weekends and seeded holidays (imported from
  [`lms/app/seed.py`](lms/app/seed.py) so it cannot drift from the real
  holiday set). Every test that mutates data now creates its own request and
  cleans it up in a `finally` block instead of depending on seed ids.
  `_next_christmas_range()` is retained only for the one test that genuinely
  needs a holiday inside the range.
- **Verified:** Full suite run **twice consecutively with no database reset
  in between — 74/74 both times.** The `rm lms.db` workaround is no longer
  required.

---

## BUG-010: dates shown as raw ISO, and no anchor coverage beyond next week

- **Found:** 2026-08-04, ~18:00 CEST — raised directly by the user after the
  BUG-007 fix: dates should read as day/month/year, and the anchor table
  only covered two weeks, leaving "Christmas" and similar far-future dates
  unaddressed.
- **Severity:** Medium — a readability problem that directly weakened the
  confirmation gate, plus a real coverage gap for distant dates

### Description
Two related gaps:
1. Every user-facing date was raw ISO (`2026-08-10`). That is exactly the
   format in which a wrong date is hardest to notice — BUG-007's wrong date
   was only caught because the user happened to know 10 August was a Monday.
2. `build_date_anchors` covered this week and next week day-by-day, and
   nothing else. Anything further out ("Christmas", "next March", "15
   December") had no anchor, so the model was back to computing — including
   the year, which rolls over.

### Fix
- **Fixed:** 2026-08-04, 18:26 CEST
- **Change:**
  - New [`agent/dates.py`](agent/dates.py) — `format_human` /
    `format_range` render `2026-08-13` as **"Thursday, 13 August 2026"**.
    The weekday is deliberate: it makes every proposed date self-checking,
    which is the only defence that scales to dates no anchor table can
    cover. Malformed input is returned unchanged rather than raising, so a
    formatting helper can never break a run.
  - [`loop.py`](agent/loop.py) — the confirmation gate and the ledger both
    use the human format. ISO remains the machine format for tool
    arguments and the date inputs; only display changed.
  - [`prompt.py`](agent/prompt.py) — anchors now also carry a 13-month table
    (`August 2026 = 2026-08 · … · August 2027 = 2027-08`), which removes the
    one piece of arithmetic that actually bites at that range: the year
    rollover. A full day-by-day year would have buried the near-term dates
    that matter most. Named holidays are explicitly delegated to
    `read_holidays` rather than recalled from memory, and anything that
    still cannot be pinned down goes to `ask_user`.
  - New [`web/src/dates.ts`](web/src/dates.ts) + [`MyLeaves.tsx`](web/src/pages/MyLeaves.tsx)
    / [`Dashboard.tsx`](web/src/pages/Dashboard.tsx) — tables render
    "23 – 24 December 2026", collapsing a repeated month/year.
  - **Display and machine-reading are now decoupled:** leave rows carry
    `data-start` / `data-end` ISO attributes, and
    [`read_leave_requests`](agent/tools/browser_tools.py) reads those instead
    of parsing the displayed text. It returns `start_date`/`end_date` (ISO,
    for the model to reason with) *and* `dates` (the human string). Changing
    how a date looks can no longer break how a tool reads it — the failure
    mode this refactor was specifically meant to prevent.
- **Regression tests:** new [`tests/test_dates.py`](tests/test_dates.py)
  (formatting, range collapsing, year-boundary ranges, malformed input,
  weekday correctness for all seven days) and additions to
  [`tests/test_date_anchors.py`](tests/test_date_anchors.py) (month table
  covers a year ahead with explicit years; named holidays delegated to
  `read_holidays`). The BUG-005 confirmation test now asserts the human
  format is present *and* that no raw ISO leaks into user-facing text.
- **Verified:** Full suite (94/94) passing, twice consecutively with no
  database reset. Frontend typechecks clean (`tsc --noEmit`). Rendered
  output confirmed visually in the real browser.

---

## BUG-011: the confirmation could be shown before the request was complete

- **Found:** 2026-08-04, ~22:30 CEST — raised by the user; the underlying
  symptom had already appeared in the BUG-006 trace, where a confirmation
  read "no reason given" and the user answered the yes/no question with the
  reason instead.
- **Severity:** Medium — put an incomplete decision in front of the user and
  created the exact ambiguity BUG-006 then had to absorb

### Description
`reason` was optional at every layer: not in the tool schema's `required`
list, not checked in `_dispatch`, and only conditionally required by the
server (SICK and UNPAID). So `apply_leave` could reach the confirmation gate
with no reason, and the user was asked to approve a request that was still
missing a field — reading literally "… — no reason given. Confirm?".

That is a bad question to ask. The natural human response is to supply the
reason, which is not a yes/no, which is precisely the case BUG-006's
three-way classifier had to be built to survive. Fixing the confirmation to
never be incomplete removes the cause rather than continuing to handle the
consequence.

### Fix
- **Fixed:** 2026-08-04, 22:45 CEST
- **Change:**
  - [`loop.py`](agent/loop.py) — new `REQUIRED_APPLY_FIELDS`
    (`leave_type`, `start`, `end`, `reason`) and `_missing_apply_fields()`.
    `_dispatch` now rejects `apply_leave` **before** the confirmation gate if
    any is absent, empty or whitespace, returning `needs: [...]` plus an
    instruction to `ask_user` for the missing detail and explicitly **not**
    to invent one. Nothing is submitted and no confirmation is shown.
  - Deliberately implemented in `_dispatch` rather than by adding `reason`
    to the schema's `required` list: a schema violation pressures a small
    model to fabricate a value to satisfy it, whereas this path names what
    is missing and tells the model where to get it.
  - [`tool_schemas.py`](agent/tool_schemas.py) — `apply_leave` description
    and the `reason` parameter now state that all four fields are mandatory
    and that the reason must come from the user.
  - [`prompt.py`](agent/prompt.py) — rule 8 rewritten to match, noting
    several missing details can be gathered in one `ask_user` question.
- **Regression tests:**
  [`test_apply_leave_without_a_reason_is_never_confirmed`](tests/test_agent_loop.py)
  (gate never runs, `needs == ["reason"]`, nothing written to the database),
  [`test_blank_reason_counts_as_missing`](tests/test_agent_loop.py)
  (whitespace is not a reason — otherwise `reason: " "` would defeat the
  check), and
  [`test_model_can_recover_by_asking_then_reapplying`](tests/test_agent_loop.py)
  (the rejection is a workable instruction, not a dead end: ask_user →
  re-apply → confirmation now carries the real reason → submits). Four
  existing tests were given reasons, since they were previously relying on
  the behaviour this fix removes.
- **Verified:** Full suite (97/97) passing, twice consecutively with no
  database reset.

---

## BUG-012: "next friday" resolved to a Tuesday, and the run then died instead of retrying

- **Found:** 2026-08-05, ~00:21 CEST — manual testing via the console
  (trace [`9e373f72f885.jsonl`](traces/9e373f72f885.jsonl))
- **Severity:** Medium-High — a wrong date reached the user as a
  plausible-looking confirmation, and the correction path then dead-ended

### Description
Today was Wednesday 2026-08-05. The user asked for *"Casual leave, next
friday, doctor appointment"*. The model called `apply_leave` with
**2026-08-11 — a Tuesday**. The correct answer, 2026-08-14, was sitting in
the anchor table it had been given:
```
Next week (Monday 2026-08-10 to Sunday 2026-08-16):
  ...
  Friday = 2026-08-14
```
So this was not a BUG-007-style gap in the data. The table was right; the
model got the correct *block* (08-11 is in next week) and read the wrong
*row*. Resolving "next friday" required two hops — phrase → which block →
which row — and one hop was too many.

The user caught it from the confirmation ("Tuesday, 11 August 2026") and
replied *"no, not tuesday.. next week friday"*. BUG-006's handling correctly
surfaced those words verbatim. But the model then answered in prose instead
of calling a tool, the one-shot nudge from BUG-003 had **already been spent
earlier in the same run**, so the run ended immediately — with the user's
correction acknowledged and never acted on.

### Fix
- **Fixed:** 2026-08-05, 00:37 CEST
- **Change:**
  - [`prompt.py`](agent/prompt.py) — the anchors now also list the whole
    phrase directly (`"next Friday" = 2026-08-14`, for all seven days),
    removing the block→row indirection that failed. The week tables stay,
    since they carry the weekend/past/today annotations.
  - [`loop.py`](agent/loop.py) — new `_weekday_mismatch()` cross-check runs
    **before** the confirmation gate: if the user named a weekday, the
    resolved date must actually fall on it, or the call is rejected with the
    correct place to look. `last_user_text` tracks the user's most recent
    words, updated on every `ask_user` reply *including the confirmation
    gate's*, so a correction is what the next attempt is judged against.
  - [`loop.py`](agent/loop.py) — the bare-text nudge is now budgeted by
    `max_retries` rather than being one-shot per run, so a model that drifts
    into prose twice gets the same tolerance every other correction path
    already has.
- **Deliberate limitation:** the cross-check is lenient — it passes if *any*
  named weekday is covered by the range, so "Monday to Wednesday" is never
  falsely rejected. The cost is that a negated phrase ("not Tuesday, make it
  Friday") names both weekdays and a Tuesday still passes. Handling negation
  reliably is NLP this prototype should not attempt; that case remains caught
  by the user reading the confirmation. This is asserted and explained in
  `test_a_correction_reply_becomes_the_text_the_check_uses` rather than left
  as a silent gap.
- **Regression tests:** new [`tests/test_weekday_check.py`](tests/test_weekday_check.py)
  (11 pure-function cases: the exact bug, correct dates passing, multi-day
  ranges, no-weekday-named, ranges over a week, case-insensitive whole-word
  matching) plus four integration tests in
  [`tests/test_agent_loop.py`](tests/test_agent_loop.py) — wrong weekday
  blocked before the gate with nothing written, correct weekday reaching the
  gate, a correction becoming the text the next attempt is checked against,
  and the widened nudge budget letting a model recover. Two of these compare
  request ids before/after rather than checking whether a date is free, since
  seeded demo data can already occupy it.
- **Verified:** Full suite (112/112) passing, twice consecutively with no
  database reset.

---

## BUG-013: the user confirmed a request that could never succeed, then was never told why

- **Found:** 2026-08-05, ~00:48 CEST — manual testing via the console
  (trace [`896297f31517.jsonl`](traces/896297f31517.jsonl))
- **Severity:** High — wasted the human's decision on an impossible request,
  then withheld the one piece of information they needed to fix it

### Description
Two failures compounding:

**1. Confirmation was taken before validation.** The model proposed 10–28
August, the gate asked *"15 working days of ANNUAL leave … Confirm?"*, the
user said yes — and only then did the server reject it for overlapping an
existing request. The user approved something that was never possible, and
the real reason arrived after their decision rather than before it.

**2. The model hid the actual error.** The server returned an exact,
actionable message:
```
These dates overlap leave request #3 (2026-08-19 to 2026-08-19, pending).
```
The model relayed only *"there's an existing leave request that overlaps
with your requested dates. Could you please choose a different time
period?"* — dropping the id and the date. The user asked **"why"**, and then
**"which leave overlaps with this leave"**, and the model *still* did not
say; it asked the user to specify which request was causing the overlap —
information the model had and the user did not. The run then looped through
the same failure a second time before giving up.

### Fix
- **Fixed:** 2026-08-05, 00:55 CEST
- **Change:**
  - New `POST /api/leaves/validate` in
    [`leaves_router.py`](lms/app/routers/leaves_router.py) — a dry run that
    calls `validate_leave_request` and `calculate_working_days` directly and
    writes nothing. Reusing the same functions means its verdict cannot
    drift from what a real submission decides, which would be worse than
    having no pre-flight at all.
  - New [`browser_tools.validate_leave`](agent/tools/browser_tools.py),
    called through the already-authenticated session.
  - [`loop.py`](agent/loop.py) — `apply_leave` now dry-runs **before** the
    confirmation gate. If validation fails, the call returns the server's
    exact error text with an explicit note that the user has *not* been
    asked to confirm, plus an instruction to relay the specific reason
    including ids and dates. Every confirmation the user now sees is for a
    request that can actually succeed.
  - [`prompt.py`](agent/prompt.py) — rule 6 extended: quote the specific
    reason from an error, never reduce it to "there is a conflict", and if
    the user asks *why* or *which request*, answer from the error already in
    hand rather than asking them.
- **UI-only follow-up (2026-08-19):** the browser adapter no longer calls the
  validation endpoint. It fills the rendered Apply Leave form, clicks its
  visible **Check request** button, and reads the visible result. The SPA itself
  performs the same dry run as a consequence of that human-accessible action.
- **Regression tests** in [`tests/test_agent_loop.py`](tests/test_agent_loop.py):
  an overlapping request is rejected with no confirmation asked and nothing
  written, while the blocking request's id reaches the model; the dry run is
  genuinely read-only; and the dry run's verdict matches a real submission's
  for the same input (guarding the divergence risk the reuse was chosen to
  avoid).
- **Verified:** Full suite (115/115) passing, twice consecutively with no
  database reset.

---

## BUG-014: the failure explanation was left to the model, so the detail kept getting lost

- **Found:** 2026-08-05, ~01:00 CEST — reported by the user after BUG-013's
  fix still produced useless messaging: *"I need to know which leaves does it
  overlap with… without giving any background is useless."*
- **Severity:** High — the user could not act on a failure they were not told
  the cause of

### Description
BUG-013 added pre-flight validation and a **prompt rule** telling the model
to quote the specific reason. That was the wrong kind of fix, and repeated a
mistake this project had already learned twice (BUG-001, BUG-005): *a prompt
rule is not enforcement*. A 7B model paraphrased the detail away anyway
("there's an existing leave request that overlaps"), and when the user asked
"why" and then "which leave overlaps with this leave", it asked *them* to
identify the conflicting request — information the model held and the user
did not.

A second, smaller flaw: only the *first* overlapping request was reported, so
a user with two conflicts would clear one and immediately hit the next.

### Fix
- **Fixed:** 2026-08-05, 01:08 CEST
- **Approach:** stop routing the explanation through the model at all. The
  text the user sees is now generated in code from structured error data and
  put in front of them directly; the model receives the same text afterwards
  purely to reason about what to do next.
- **Change:**
  - [`leave_service.py`](lms/app/services/leave_service.py) — `LeaveError`
    gained a `context` dict so callers get machine-readable facts instead of
    having to string-parse a sentence. `OVERLAP` now reports **every**
    clashing request with id, leave-type name, dates and status;
    `INSUFFICIENT_BALANCE` carries requested/available/used/pending/allocated.
  - [`loop.py`](agent/loop.py) — new `_explain_validation_errors()` builds a
    complete, human-formatted explanation from that context. On a pre-flight
    failure the loop emits it and calls `ask_user` with it **itself**, so the
    specifics reach the user regardless of what the model does. The tool
    result then tells the model the user has *already been shown* the text and
    to act on their reply rather than repeat it. The same treatment covers the
    rarer case of a real submission failing after confirmation (a race the dry
    run cannot see).
- **Example of what the user now sees:**
  ```
  I could not apply ANNUAL leave for Monday, 10 to Friday, 28 August 2026:
    • It overlaps your existing request #3 - Casual Leave on Wednesday, 19 August 2026 (pending).
    • It overlaps your existing request #7 - Annual Leave on Monday, 24 to Wednesday, 26 August 2026 (approved).

  Nothing has been submitted. What would you like to do - pick different dates,
  a different leave type, or cancel the conflicting request?
  ```
- **Regression tests:** new
  [`tests/test_error_explanations.py`](tests/test_error_explanations.py)
  (7 cases: ids/type/dates/status present, human date format with no raw ISO
  leaking, all conflicts listed, balance numbers included, unknown error codes
  still shown in full, multiple different errors all reported) plus two
  integration tests in [`tests/test_agent_loop.py`](tests/test_agent_loop.py)
  asserting the user is shown the explanation **and never a confirmation** for
  an impossible request, and that every overlapping request is named rather
  than just the first.
- **Verified:** Full suite (123/123) passing, twice consecutively with no
  database reset.

---

## BUG-015: the model invented the leave reason, and "reason is required" did not stop it

- **Found:** 2026-08-05, ~14:07 CEST — manual testing via the console
  (traces [`d9876c5268b3.jsonl`](traces/d9876c5268b3.jsonl),
  [`37eb246850d3.jsonl`](traces/37eb246850d3.jsonl)). The user's own words
  at the confirmation: *"no reason is doctor appointment. you did not ask
  for a reason"*.
- **Severity:** High — fabricated content submitted onto an official record
  under the user's name

### Description
The model called `apply_leave` with reasons the user had never said:
`"Family gathering"` in one run and `"Personal reasons"` in the other. It was
never asked, and the user objected at the confirmation.

BUG-011 was supposed to prevent exactly this, but it only checked that
`reason` was **non-empty**. Presence is not provenance: a model can satisfy a
non-empty check by making something up, and a plausible-sounding invention is
*worse* than a blank field because it looks legitimate on the record. The
prompt already said "never invent a reason" — and, as with BUG-014, a prompt
rule turned out not to be enforcement.

### Fix
- **Fixed:** 2026-08-05, 14:19 CEST
- **Change:** [`loop.py`](agent/loop.py) — new `_reason_is_grounded()`.
  `self.user_texts` accumulates everything the user actually wrote this run
  (the task plus every `ask_user` reply, including confirmation-gate
  replies). Before the confirmation, every content word in the reason must
  appear in that text; otherwise the call is rejected with
  *"You wrote the reason X, but the user never said that"* and an
  instruction to ask. Matching is deliberately forgiving about form but not
  content: case, punctuation, possessives and plurals all normalise
  ("doctor's appointment" grounds "doctor appointment"), and structural
  filler ("reason", "leave", "day") is ignored so *"personal reasons"* is
  grounded by *"it is personal"*. Adding unsaid detail is still rejected —
  "doctor appointment in Berlin" does not pass on "doctor appointment".
- Requiring the user's own words is the right outcome independent of the
  bug: the reason is stored on a leave record, so it should read as what the
  employee said, not as the agent's paraphrase.
- **Regression tests:** new
  [`tests/test_reason_grounding.py`](tests/test_reason_grounding.py)
  (16 cases, including both real invented reasons verbatim, embellishment,
  filler-only reasons, and the normalisation cases that must still pass)
  plus three integration tests in
  [`tests/test_agent_loop.py`](tests/test_agent_loop.py): an invented reason
  never reaches a confirmation and writes nothing; a reason stated in the
  user's own request passes straight through; and the full recovery path
  (rejected → `ask_user` → the user's word → confirmation → submitted, with
  the stored reason asserted to be the user's).
- **Also fixed while here:** the `_distinct_weekday` test-fixture helper
  allocated dates by fixed offsets, and slot 17 landed in January 2027 —
  balances only exist for the current year, so it failed with "No allocation
  exists for 2027", a fixture problem that looks exactly like a product bug.
  It now picks from a precomputed list of bookable days bounded by 31
  December and wraps, so it cannot drift out of the year however far into it
  "today" moves. Seven existing tests also had to have their task text
  actually mention their reason, which is what a real request looks like
  anyway.
- **Verified:** Full suite (142/142) passing, twice consecutively with no
  database reset.

---

## BUG-016: the Approvals page swallowed every API failure — a manager clicking Approve was told nothing at all

- **Found:** 2026-08-07 — code reading, while adding the manager tools to the
  browser agent. Not found by the test suite, because nothing tested the
  failure path: there was no failure path to test.
- **Severity:** Medium — silent failure in the one screen a manager uses for
  their primary task

### Description
`Approvals.tsx` decided a request like this:

```tsx
const decide = async (id: number, approve: boolean) => {
  await api.decide(id, approve);
  reload();
};
```

No `try`/`catch`, and no banner anywhere on the page. `api.decide` throws
`ApiError` on any non-2xx response, so a 422 (*the request is no longer
pending* — someone cancelled it, or another manager already decided it) or a
403 (*that request belongs to someone who does not report to you*) became an
unhandled promise rejection. `reload()` never ran, the row stayed exactly
where it was, and the manager received **no feedback of any kind**. The
natural reading of that screen is "the click didn't register", so the obvious
next move is to click Approve again — which fails again, just as silently.

Every other mutation in this app reports its outcome in a banner: Apply Leave
has `apply-success`/`apply-error`, My Leaves has `cancel-success`/`cancel-error`.
Approvals had neither. This also blocked the agent work outright: every
browser mutation verb confirms what happened by waiting for a success-or-error
banner, and on this page there was nothing to wait for.

### Fix
- **Fixed:** 2026-08-07
- **Change:** [`Approvals.tsx`](web/src/pages/Approvals.tsx) now mirrors
  [`MyLeaves.tsx`](web/src/pages/MyLeaves.tsx) exactly — `error`/`success`
  state, `try`/`catch` around `api.decide`, and two banners carrying the new
  `approval-success` / `approval-error` testids. The success text names the
  request (`Request #12 approved.`) so the agent's existing
  `_extract_request_id` works unchanged.
- **Also on this page, while here:**
  - Rows now carry `data-start`/`data-end` ISO attributes and render dates
    through `formatDateRange`. Approvals was the last table showing raw ISO
    to humans *and* the only one with no machine-readable attributes, so it
    was the one place the agent would have had to parse display text — the
    exact coupling that convention exists to avoid.
  - A per-row note input (`approval-note-{id}`). `decision_note` already
    existed in the model, in `DecisionIn`, in `LeaveRequestOut` and in the
    MCP server's `decide_leave_request`; the page was the only place it was
    missing, which meant a rejection could not carry an explanation unless
    the agent bypassed the UI and called the API directly.
- **Regression test:**
  [`tests/test_approvals.py`](tests/test_approvals.py)`::test_a_failed_decision_surfaces_in_the_error_banner`
  loads the queue while a request is pending, cancels it behind the page's
  back, then clicks Approve. The API answers 422 and the test asserts the
  error banner carries the reason — under the old code this produced an
  unhandled rejection and no visible change whatsoever.
- **Verified:** `tests/test_approvals.py` 16/16, three consecutive runs with
  no database reset.

---

## BUG-017 (test infrastructure): the suite passed or failed depending on which weekday it was run

- **Found:** 2026-08-07 — a full-suite run on a **Friday** failed 9 tests on a
  clean checkout, before any code change. The same suite had been recorded as
  142/142 passing the previous day, a **Thursday**.
- **Severity:** Medium (test-only) — a green suite that silently depends on
  the day of the week is worse than a red one, because it is trusted

### Description
`test_ledger_corrects_a_false_finish_summary` built its two dates with a
local helper instead of the shared allocator:

```python
def future_weekday(offset_days: int) -> str:
    d = date.today() + timedelta(days=offset_days)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()

start1 = future_weekday(15)
start2 = future_weekday(16)
```

When today is a Friday, `+15` lands on a Saturday and `+16` on a Sunday, and
**both advance to the same Monday**. The second `apply_leave` then hit the
server's genuine OVERLAP rule, returned no `request_id`, and the test died on
`KeyError: 'request_id'` before reaching a single assertion.

This is precisely the fixture-vs-product confusion BUG-009 and the
`_distinct_weekday` slot allocator were built to prevent — the docstring on
`_bookable_days` even claims "every other test uses `_distinct_weekday` so
they cannot collide with each other". That claim was not true: this test, and
the weekday cross-check tests, compute raw dates outside the allocator.

The failure also cascades. A test that dies part-way leaves behind the
requests it already created, so *other* tests then fail on overlaps they would
never otherwise hit — which is why the observed failure count moved between
4, 5, 6, 9 and 10 across runs, naming a different set of tests each time.

### Fix
- **Fixed:** 2026-08-07
- **Change:** [`test_agent_loop.py`](tests/test_agent_loop.py) — the local
  `future_weekday` helper is gone; the test now uses `_distinct_weekday(18)`
  and `_distinct_weekday(19)`, guaranteed distinct from each other and from
  every other slot.
- **Verified:** the two tests that failed only because of the cascade
  (`test_ledger_corrects_a_false_finish_summary`,
  `test_asking_the_user_for_a_reason_grounds_the_retry`) now pass in the full
  suite.
- **Not fixed — still open, and broader than one instance.** One test now
  colliding with itself is fixed; several others still collide with *each
  other*, because they compute raw dates the slot allocator does not know
  about and so cannot keep clear:
  - `test_a_reason_the_user_actually_gave_is_accepted` fails on a fresh
    database, in isolation, on unmodified code — genuinely broken today, not
    a cascade.
  - `test_matching_weekday_reaches_the_confirmation`,
    `test_every_overlapping_request_is_named_not_just_the_first`,
    `test_impossible_request_is_rejected_before_any_confirmation`,
    `test_apply_leave_end_to_end`, and `test_apply_and_cancel_round_trip`
    (in [`test_browser_tools.py`](tests/test_browser_tools.py)) all pass in
    isolation but fail intermittently in a full run.

  Which of these fail, and how many, **changes from run to run** even against
  identical code and a freshly reset database — one run of the full suite
  showed 3 failures, the very next showed 5, with a different set of names.
  Do not read the failure *count* as a signal; check names against this list.
  Manager-approvals tests
  ([`test_approvals.py`](tests/test_approvals.py)) are unaffected — they run
  entirely on Bob's account, which nothing else in the suite touches, and
  were independently verified stable across several consecutive full-suite
  runs.

  The durable fix is to bring the remaining raw-date tests into the
  `_distinct_weekday` allocator, or to give the suite per-test transaction
  rollback so no test can leak into another at all. Left deliberately for a
  focused pass rather than bundled into the manager-approvals work.

---

## BUG-018: a browser flake made the agent ask for the same confirmation twice

- **Found:** 2026-08-15 — reported by the user after a live run on
  `nvidia/nemotron-3.5-lightning:free`
  (trace [`d00148d11c36.jsonl`](traces/d00148d11c36.jsonl)): *"when I asked it
  to create a calendar event, it failed once. It asked me to reconfirm again.
  That should not happen."*
- **Severity:** Medium — no wrong data written, but the confirmation gate is
  the safety mechanism users are meant to read carefully, and asking twice for
  one action trains them to click through it

### Description
The human confirmed `"team meeting"` on 2026-08-17 14:00–15:00 (seq 2), and
`create_event` then failed on a Playwright timeout waiting for the
`"Create new event"` button (seq 3) — the cold-navigation flake already
documented in [`ncal/browser.py`](ncal/browser.py). The model retried with
byte-identical arguments (seq 11) and the gate asked the identical question a
second time (seq 12).

### Root cause
`_create_event_with_gate` called `_confirm()` unconditionally on every
dispatch. It held no memory of what the human had already approved, so a
failure that was purely environmental — not a rejection, not a change of plan
— cost the user a second approval for the same event.

### Fix
- **Fixed:** 2026-08-15
- **Change:** a per-run confirmation ledger in
  [`agent/loop.py`](agent/loop.py). `_event_signature` keys on every field the
  human is shown (title, both dates, both times, description); a signature they
  approved whose creation then failed *before any write* is replayed without
  re-asking. Change any field and the signature changes, so the human is asked
  afresh about the thing that actually differs.
- **The part that needed care:** suppressing a question is only safe if the
  retry cannot duplicate. `ncal/browser.py` now raises a distinct
  `EventMayExistError` for the one failure raised *after* the Save click, where
  the CalDAV PUT has likely landed and each Save issues a fresh event UUID.
  That case is explicitly **not** pre-confirmed — the model is told to call
  `list_events` and verify rather than retry.
- **Also:** `_events_created` refuses a second identical `create_event` after a
  success, which previously would have put a silent duplicate on a real
  calendar; and the flaky `"Create new event"` click now retries once
  internally (strictly pre-write), so the whole scenario mostly stops arising.
- **Regression tests:**
  [`test_calendar_gates.py`](tests/test_calendar_gates.py) — one confirmation
  survives a pre-write failure, a changed event is always re-confirmed, a
  post-write failure is never silently retried, and a duplicate create is
  refused.

---

## BUG-019: asked only to block the calendar, the agent started applying for leave

- **Found:** 2026-08-15 — reported by the user from a live run
  (trace [`3289fce5169a.jsonl`](traces/3289fce5169a.jsonl)): *"I asked it to
  just block my calendar fully from 24 August to 28 August. And I gave him the
  context that I'll be on leave for those days. But then it assumed that we
  also need to apply leaves. I don't need to apply to leaves in this context."*
- **Severity:** High — the agent was one confirmation away from submitting a
  leave request onto an official record that the user never asked for

### Description
The user asked for a calendar block and mentioned being on leave as the
*reason*. The model read the context as an instruction: it called
`read_balances` (seq 1), then spent seq 3–6 assembling an `apply_leave`,
asking the user for a leave type and a reason.

### Root cause
Two, and the second is the one that mattered:

1. **Intent.** Prompt rule 10 said the calendar "has nothing to do with leave
   management" but said nothing about leave being mentioned as *context* for a
   calendar action.
2. **Capability.** Even with perfect intent the agent could not do what was
   asked. `create_event` takes one `date` plus a mandatory `start_time` and
   `end_time`; there was no way to express a multi-day block at all. The best
   it could have managed was five calls with invented times.

### Fix
- **Fixed:** 2026-08-15
- **Change:** a new `block_calendar(start, end)` tool
  ([`agent/prompt.py`](agent/prompt.py),
  [`agent/loop.py`](agent/loop.py)) with the ordering enforced in code, not
  prompt text — the mistake this project keeps relearning. Three gates:
  completeness → **leave precondition** → confirmation. The precondition reads
  the real leave record, accumulates coverage across all pending/approved
  requests, and if any day in the range is uncovered returns a
  code-generated explanation naming those exact dates and instructing the model
  to ask the user whether to apply. **`block_calendar` cannot apply for leave
  at all**, so "it decided for me" is structurally impossible rather than
  discouraged.
- `ncal.create_event` gained `end_date`, so a range is one spanning event
  rather than one event per day. The editor always had two date fields; the old
  code just wrote the same value into both.
- The blocking event's title is fixed in code (`"On leave"`, 00:00–23:55),
  because there is no user-supplied title to ground a model-chosen one against.
- **Regression tests:**
  [`test_calendar_gates.py`](tests/test_calendar_gates.py) — an uncovered range
  refuses without creating or confirming anything and never applies, a covered
  range produces exactly one multi-day event, pending leave is enough, a
  declined confirmation creates nothing, and a backwards range is rejected
  before anyone is asked.

---

## BUG-020 (test infrastructure): every manager-approval test had been dead since the Nextcloud commit

- **Found:** 2026-08-15 — noticed while running the suite to verify BUG-018/019,
  not by the suite itself reporting anything new.
- **Severity:** Medium (test-only) — 10 tests covering the highest-risk verbs in
  the system (deciding a third party's leave) had been passing zero assertions

### Description
`cc1c711` made `ncal_base_url` a required argument of `AgentLoop.__init__` but
never updated `tests/test_approvals.py`'s `make_loop`. Every test there died at
construction with `TypeError: AgentLoop.__init__() missing 1 required
positional argument`, verified against a clean worktree at that commit.

Because they died before their `finally` blocks, they also stopped cleaning up
after themselves — Bob accumulated 10 live leave requests, which now collide
with `_bob_workday` slots and fail the fixtures on overlap. This is BUG-017's
mechanism, made worse by the tests being dead.

### Fix
- **Fixed:** 2026-08-15 (partially)
- **Change:** `make_loop` now passes `ncal_base_url`
  ([`test_approvals.py`](tests/test_approvals.py)), and
  `test_manager_tools_are_hidden_from_employees` asserts the *relationship*
  (`manager - employee == MANAGER_TOOL_NAMES`) instead of two hardcoded counts
  that had silently gone stale twice as tools were added.
- **Leaked data cleared:** the 10 requests stranded on Bob's account (all
  carrying `reason="fixture"`, the default in `_create_pending_for_bob`) were
  cancelled through the real API, and `test_approvals.py` then went from 0
  meaningful assertions to **16/16 passing**. Two further leaks blocking other
  tests were cleared the same way — #63 on 2026-11-13 (`_free_weekday(90)`,
  self-leaked by `test_apply_and_cancel_round_trip`) and #5 on 2026-12-23.
  The seeded rows were left untouched: the seeder creates exactly three
  requests for Alice, so anything beyond those is leakage.
- **Confirms the causal chain.** After the fix the approvals tests ran to
  completion, their `finally` blocks executed, and they leaked *nothing* on
  the next run. The stranded data was a symptom of the `TypeError`, not an
  independent problem.
- **Not fixed — still open.** The suite is not yet order-independent:
  `test_cancel_already_started_leave_is_rejected` passes in isolation and
  fails in a full run (it depends on seeded request #1 still being reachable
  on a My Leaves page that every other test has been adding rows to). That is
  BUG-017's outstanding item, unchanged — the durable fix is per-test rollback
  or bringing the last raw-date tests into an allocator.
- **Note for whoever picks this up:** `tests/test_calendar_gates.py` shows the
  self-healing alternative — `_free_window` reads the live list and picks a
  range nothing occupies, so it cannot collide with leftovers at all.

---

## BUG-021: the fix for the login reload loop reported "signed in" unconditionally

- **Found:** 2026-08-15, while live-testing BUG-018 — `create_event` failed six
  times looking for a button on what turned out to be Nextcloud's login page,
  and no sign-in prompt was ever shown. Nextcloud's own access log gave it
  away: every `GET /apps/calendar/...` answered `303 → /login`.
- **Severity:** High — silent, and it disabled every calendar tool
- **Self-inflicted:** introduced earlier the same day by the fix for the
  reload loop (see below).

### Description
`is_signed_in()` navigates the page and reads `page.url`, which is correct but
unusable while a human is typing into that same page — polling it every 0.5s
re-navigated the login form out from under them ("it's reloading itself
indefinitely"). The replacement, `is_signed_in_probe()`, asked out-of-band:

```python
resp = await self.page.request.get(f"{self.base_url}/apps/calendar")
return "/login" not in resp.url
```

### Root cause
Wrong twice over, and the two errors hid each other:
1. `APIResponse.url` reports the URL that was **requested**, not the redirect
   target — so it never contains `/login` regardless of what happened.
2. Nextcloud answers a non-browser request with a bare **401** and no redirect
   at all, so there was no `/login` to find in the first place.

The check therefore returned `True` unconditionally.

### Fix
- **Fixed:** 2026-08-15
- **Change:** [`ncal/browser.py`](ncal/browser.py) initially used Nextcloud's
  identity endpoint. The UI-only follow-up on 2026-08-19 removed that request:
  the non-navigating probe now requires the current URL to be Calendar and the
  visible FullCalendar grid to be rendered. It deliberately errs toward
  "signed out": a false negative costs one sign-in prompt, a false positive is
  the silent failure above.
- **Verified live:** the next run correctly emitted "Your Nextcloud session has
  expired", the human signed in, and `create_event` succeeded — the first
  successful live calendar write.
- **Regression tests:** three in
  [`test_calendar_gates.py`](tests/test_calendar_gates.py): visible login,
  visible Calendar grid, and a non-Calendar page that must not be mistaken for
  readiness.
- **2026-08-19 follow-up:** the auth wait still replaced Nextcloud's
  Calendar-preserving redirect with a bare `/login`, and `_ncal_authed`
  skipped all later location checks in the same run. A successful login that
  landed on Dashboard/Files therefore remained `awaiting_auth`, while a later
  Calendar tool could be stranded on the LMS. Calendar readiness now runs
  before every Calendar MCP call: it executes directly when the visible grid
  is already present, otherwise navigates through the UI to Calendar. The
  explicit login fallback carries `redirect_url=/apps/calendar`, and a
  post-login Dashboard/Files landing is routed to Calendar exactly once.
  Two focused regression tests cover both paths.

---

## BUG-022: an event was saved with a title the human never confirmed

- **Found:** 2026-08-16 — reading the CalDAV record after a successful live
  run. The confirmation said `"team lunch"`; the calendar holds
  `SUMMARY:team lunchAug 20\, 2026`.
- **Severity:** High — the tool reported success with the right title while
  the wrong one was written

### Description
`create_event` returned `ok: True` and the message
`Created 'team lunch' on 2026-08-20 12:00-13:00`. The datepicker's own display
string had been appended into the Title field, and nothing compared the form's
contents to what the human had approved before saving it.

### Root cause
The editor is a Vue app and text meant for one field occasionally lands in
another — the failure mode this module's docstring already described ("a stray,
wrong-field fill landed in the title box"), which scoping to `.event-popover`
was supposed to prevent and did not. The deeper cause is the missing check:
`_set_time` has verified its own result since it was written, but the title and
date fills were trusted.

**Verification gap, not just a selector bug.** Every other mutation here is
checked against reality — the verified-outcome ledger, approval confirmations
read from the live queue. `create_event` verified only that nothing threw.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `_verify_text_field` in [`ncal/browser.py`](ncal/browser.py) reads
  the title back immediately before Save, corrects it once, and raises rather
  than saving if it still disagrees. Everything happens pre-Save, so a
  correction costs nothing and a failure writes nothing.
- **Regression tests:** corrected-in-place, uncorrectable-so-refuses, and
  already-correct-so-left-alone.
- **Still open:** the corrupted event is on the calendar and needs removing —
  which is what BUG-023 makes possible.

---

## BUG-023: no way to delete a calendar event

- **Found:** 2026-08-16 — user asked the agent to delete an event
  (trace [`2597c6b82e27.jsonl`](traces/2597c6b82e27.jsonl)). It read the
  calendar three times, then correctly reported it has no such tool.
- **Severity:** Medium — an asymmetry that became urgent with BUG-022 sitting
  on the calendar

### Description
The agent could create single events and block whole ranges, but not remove
anything. Every calendar mistake was permanent as far as the agent was
concerned.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `delete_event(title, date)` in
  [`ncal/browser.py`](ncal/browser.py) plus `_delete_event_with_gate` in
  [`agent/loop.py`](agent/loop.py). The title must match exactly — no fuzzy
  matching, because deleting the wrong event cannot be undone — and the
  browser layer **re-reads the day afterwards** and refuses to report success
  while the event is still there.
- A successful delete also clears that signature from `_events_created`, so an
  event may legitimately be created again in the same run.
- **Regression tests:** confirmation required, decline deletes nothing, a
  no-op delete is reported as failure, bad arguments never reach a
  confirmation, and create→delete→create is not refused as a duplicate.

---

## BUG-024: the bare-text nudge spent the task's step budget

- **Found:** 2026-08-16 — the nudge fired in all three live runs on
  `nvidia/nemotron-3.5-lightning:free`, which opens with prose most of the time.
- **Severity:** Low — no wrong behaviour, but every affected run lost budget

### Description
Each nudge ran `step += 1`, so a model whose formatting habit costs two nudges
started every task with 10 of its 12 steps left.

### Fix
- **Fixed:** 2026-08-16
- **Change:** [`agent/loop.py`](agent/loop.py) — the nudge no longer consumes a
  step. It cannot loop: `nudges_used` is separately capped by `max_retries`.
- **Regression test:** two bare replies still complete the task with
  `max_steps=3`.

---

## BUG-025: pages never re-fetched, so tools read a stale list

- **Found:** 2026-08-16 — chasing "No cancel button for request #270 (already
  resolved, or wrong id)" on a request created seconds earlier. Then again when
  a fixture booked leave straight over request #301, which it had just failed
  to see.
- **Severity:** High — reads silently returned incomplete data, and the
  resulting errors described the wrong problem

### Description
`_ensure_on` navigates only when the SPA is not already on the target path.
When it is, nothing re-fetches, so the rendered list — and its cached query —
can be older than the database. A row written since the last render is simply
absent, and the tool then reports something that reads like a product fact
("already resolved, or wrong id") rather than a stale page.

This is the same staleness [`ncal/browser.py`](ncal/browser.py) documents for
Nextcloud's Vue router, in the LMS SPA.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `_ensure_on(page, key, fresh=True)` in
  [`agent/browser.py`](agent/browser.py) hard-reloads **and** waits for the
  rows to paint (`_settle_rows`). Reloading alone is not enough and was tried
  first: `networkidle` only says the network went quiet, and reading during
  React's render returns a short list indistinguishable from a real one — that
  attempt broke passing tests before being replaced with this.
- Applied to the read paths and `cancel_leave`. Deliberately **not** applied to
  `decide_leave`: a decision acts on the queue the manager was actually shown,
  which is what its confirmation was built from, and reloading there also
  defeats BUG-016's guarantee that an API rejection reaches them as a banner.
- **Effect on BUG-017:** with this fixed and the database reset, the full suite
  passed **179/179 twice in a row** — the first clean runs on record. The
  "intermittent date collisions" were substantially this: fixtures and tests
  choosing dates from lists that were missing rows.

---

## BUG-026: an unusable status filter reported "you have no leave requests"

- **Found:** 2026-08-16 — user testing cancellation by date
  (trace [`8acdf6c77759.jsonl`](traces/8acdf6c77759.jsonl))
- **Severity:** High — the agent stated something false about the user's own
  records, and then acted on it

### Description
The model called `read_leave_requests({"status": "None"})` — Python's `repr`
of `None` leaking out as a **string**. `read_leave_requests` filters with
`if status and row_status != status`, and `"None"` is truthy, so every row was
filtered out. The empty list was indistinguishable from an empty account, and
the agent told the user:

> "I've checked your leave requests, and there are currently no leave requests
> on file for you."

A pending casual leave (#3, 30 August) was in the database the whole time. The
run then spent two `ask_user` turns demanding a request id for a request it
had been told did not exist.

### Root cause
`_validate_call` checks only that *required* arguments are present — it does
not check enums, so the schema's `enum: [..., null]` never constrained
anything at runtime. An out-of-range filter therefore silently degraded into
"no rows" rather than an error.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `_normalize_status_filter` in [`agent/loop.py`](agent/loop.py).
  Null-ish spellings (`"None"`, `"null"`, `""`, `"all"`, …) mean *no filter*
  and list everything; anything else that is not a real status returns an
  error naming the valid options and saying explicitly **"do not treat this as
  an empty list"**. Status matching is now case-insensitive too.
- **Regression tests:** a null-ish filter lists everything; an unusable one
  fails loudly.
- **Wider lesson:** the schema said `enum`, and nothing enforced it. A schema
  is documentation for the model, not a runtime guarantee — the same lesson as
  "a prompt rule is not enforcement", one layer down.

---

## BUG-027: cancelling leave demanded a request id the user had no reason to know

- **Found:** 2026-08-16 — same session, same trace. *"I wanted to be able to
  identify a leave just from the date."*
- **Severity:** Medium — the task was achievable but only after the user
  supplied information the agent could have looked up itself

### Description
`cancel_leave` took `request_id` and nothing else, so a user who said "cancel
my leave on 30 August" got asked twice for an id:

> "To cancel a leave request, I need the specific request ID number."

The confirmation was no better — `"The agent wants to cancel leave request #3.
Confirm cancellation? (yes/no)"` names a number and nothing about what is
being lost.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `cancel_leave` now accepts `request_id` **or** `date`
  ([`agent/prompt.py`](agent/prompt.py)), and `_cancel_leave_with_gate`
  ([`agent/loop.py`](agent/loop.py)) resolves a date against the live list:
  one match proceeds, none returns a code-generated message naming every
  cancellable request the user *does* have, and several returns them for an
  `ask_user` to disambiguate.
- The id path is now checked too — a request that is not cancellable is
  refused with the real list rather than failing at the button.
- **The confirmation is built from the record**, the same principle as the
  approval confirmations: type, real dates, day count, status and the user's
  own reason, instead of an opaque `#3`.
- Prompt rule 4 now says outright: never ask the user for a request id.
- **Regression tests:** cancel by date with no id (and the confirmation
  describes the request), a date matching nothing reports what there is
  without asking for an id, and neither argument is refused.

---

## BUG-028: a retried deletion re-asked the user every time

- **Found:** 2026-08-16 — live trace: one deletion was put to the user **five
  times** in a single run.
- **Severity:** Medium — a confirmation asked repeatedly teaches people to
  click through it, which is the opposite of what the gate is for

### Description
`delete_event` had no confirmation ledger, so every retry after a browser
failure asked again from scratch.

### Fix
- **Fixed:** 2026-08-16
- **Change:** `_deletes_confirmed` in [`agent/loop.py`](agent/loop.py). Safe to
  replay in a way a *create* is not: `delete_event` re-reads the day afterwards,
  so "still there" is established fact rather than the post-Save ambiguity that
  forced `EventMayExistError` on the create side.
- **Regression tests:** a retried delete asks once; a different event is still
  confirmed on its own terms.

---

## BUG-029: the calendar could be written to at any date but only read for this week

- **Found:** 2026-08-17 — live trace
  ([`ae4abbbb9c81.jsonl`](traces/ae4abbbb9c81.jsonl)): an event one week out was
  unreachable, and the model cycled `today` / `tomorrow` / `this_week` / `null`
  for ten steps before telling the user itself that the tool could not see it.
- **Severity:** High — a whole class of ordinary requests was impossible

### Description
`list_events` accepted only three presets. `create_event` and `delete_event`
both took an arbitrary date, so the agent could write anywhere and look nowhere.

### Fix
- **Fixed:** 2026-08-17
- **Change:** `date=YYYY-MM-DD` for a single day at any distance, `start`/`end`
  for a span (capped at 62 days), plus `next_week` and `this_month`. A day view
  addresses any date directly, so seven months out costs what tomorrow costs.
- **Verified live** at 2027-03-05, 200 days out and across a year boundary.

---

## BUG-030: rescheduling an event cost two confirmations and could destroy it

- **Found:** 2026-08-17 — live trace
  ([`13372c0e0990.jsonl`](traces/13372c0e0990.jsonl))
- **Severity:** High — approving the first step and declining the second left
  the event deleted with no replacement

### Description
There was no "move". The model did `delete_event` then `create_event`, so one
intention became two irreversible-sounding questions, with a window in between
where the event simply did not exist.

### Fix
- **Fixed:** 2026-08-17
- **Change:** `move_event` ([`agent/loop.py`](agent/loop.py)) asks **once**,
  naming both dates, and carries the time over from the record rather than from
  the model. Creates **before** deleting, so a failure leaves a visible
  duplicate rather than nothing — losing the user's data is the one outcome
  worth ordering around.
- Same-day retiming inverts that order deliberately: two copies sharing a title
  *and* a date cannot be told apart, so the old one goes first.

---

## BUG-031: an event could end before it started

- **Found:** 2026-08-17 — reading CalDAV after a "successful" move
- **Severity:** High — silent data corruption the agent then misreported

### Description
`create_event` accepted `start_time: "12:00", end_time: "02:00"` (the model
meaning 2pm). Nextcloud rolled the end into the next day, producing a
fourteen-hour overnight booking, and the agent reported the move as keeping the
same 12:00–14:00 time.

### Fix
- **Fixed:** 2026-08-17
- **Change:** [`ncal/browser.py`](ncal/browser.py) rejects an end that is not
  after the start on the same day, suggesting 24-hour time. Nothing is written.

---

## BUG-032: "ys" was treated as ambiguous rather than as a typo

- **Found:** 2026-08-17 — live trace: a mistyped yes cost a full clarification
  round trip
- **Severity:** Low, but it compounded BUG-033 into three prompts for one delete

### Fix
- **Fixed:** 2026-08-17
- **Change:** `_classify_confirmation_reply` does a near-miss pass for short
  single-word replies. Deliberately narrow: a sentence carrying real
  information still returns "unclear" and reaches BUG-006's handling intact,
  and anything close to *both* yes and no stays unclear.

---

## BUG-033: a yes given to the model did not settle the gate's question

- **Found:** 2026-08-17 — live trace: the gate asked, the user typed "ys", the
  model asked again in its own words, the user said "yes" — and the gate asked
  a **third** time.
- **Severity:** Medium — one decision cost three answers

### Description
The gate's confirmation and the model's own `ask_user` are two channels onto
the same question, and they did not talk to each other. The yes went to
`ask_user`; the gate never heard it.

### Fix
- **Fixed:** 2026-08-17
- **Change:** a shared pending intent (`_confirm_intent`). Whichever channel
  hears the yes records it against the specific action, keyed on every field the
  human was shown, so a yes can only ever settle the thing it was about. An
  explicit "no" clears it so a later unrelated yes cannot revive it.

---

## BUG-034: week and month listings did not say which day an event was on

- **Found:** 2026-08-17 — the agent listed a month, then asked the user which
  date an event was on
- **Severity:** Medium — it asked for something it had that moment read

### Fix
- **Fixed:** 2026-08-17
- **Change:** `_read_visible_events` reads FullCalendar's `data-date` off the
  cell owning each event, in one page evaluation rather than a round trip per
  field. Every event now carries its own date.

---

## BUG-035: final messages narrated the process instead of stating the result

- **Found:** 2026-08-17 — reported by the user. Verbatim: *"The user confirmed
  with yes after a clarification step, and the deletion was completed
  successfully."*
- **Severity:** Low, but it affected every single reply

### Description
Summaries described the machinery of the exchange — confirmations, clarification
steps, that the request was complete — none of which the user lacked, since they
had just watched it happen. The one fact they wanted was buried.

### Fix
- **Fixed:** 2026-08-17
- **Change:** split along this codebase's usual line. **Facts from code:**
  calendar mutations record a human-phrased sentence built from the verified
  result, and that becomes the reply when a run did exactly one thing — so it is
  also more trustworthy than a paraphrase. **Conversation from the model:** for
  read-only runs `_plain_text` drops sentences that only describe the exchange,
  conservatively, keeping anything carrying a date, time or quoted title.
- A prompt rule carries the same instruction, with examples.
- **Note:** the stripper is deliberately conservative. If removing narration
  would leave nothing, the original stands — an empty reply is worse than a
  wordy one.

---

## BUG-039: "yes but from 9 am to 1 pm" was recorded as a refusal

- **Found:** 2026-09-02 — found in the user's own testing, trace
  `traces/223200e8de09.jsonl`
- **Severity:** High — the user asked for something and was told they had
  declined it

### Description
Asked *"Shall I also block Wednesday, 16 September 2026 out on your calendar as
\"Leave: Project Presentation\"?"*, the user answered **"yes but from 9 am to 1
pm"**. That is a yes with a correction attached. The offer read it as a no:
nothing was created, the result said `declined: true`, and the message handed to
the model was *"No calendar entry was created - the user answered 'yes but from
9 am to 1 pm' ... Do not create it anyway; if they change their mind they will
ask."*

So both halves of the reply were thrown away. The user got no entry, and was
told they had refused one they had just asked for. The model, given a result
that contradicted what it could see the user say, then narrated an event that
did not exist - *"Here are your events for today: From 09:00 to 13:00 - Leave:
Project Presentation"* - though the ledger correctly reported only the leave, so
the invention never reached the final message.

This is BUG-006 in a new place. `apply_leave` and `cancel_leave` have surfaced
unclear replies verbatim since that bug precisely because *"not a plain yes/no"
is usually the user supplying information*. Both calendar offers, added later,
collapsed everything that was not the literal token `yes` into a decline -
including **"yes please"**, which also classifies as unclear, so this was not an
exotic phrasing.

- **Also latent:** the offer only ever creates an all-day event, so even a
  correctly understood "from 9 am to 1 pm" had no path through it.

### Fix
- **Fixed:** 2026-09-02
- **Change:** both offers are now three-way. A plain `no` declines. A plain
  `yes` acts. Anything else returns `unclear: true` with the reply verbatim and
  instructions to act on it - `create_event` with the times or title the user
  actually asked for, or `delete_event` on the cancel side - which is how the
  all-day-only limitation is answered too: the model has the general tool, and
  it is already gated and grounded.
- **The question now invites the answer that broke it.** It ends "(yes/no - or
  tell me the times if you would rather block only part of the day.)" rather
  than presenting a binary it would then mishandle.
- **An unclear answer changes nothing and claims nothing.** No calendar write,
  and no ledger line - a record of verified actions must not carry an entry for
  an action nobody took.

## BUG-038: cancelling a leave left the day blocked out on the calendar

- **Found:** 2026-09-01 — found in the user's own testing, trace
  `traces/3fe676fe6496.jsonl`
- **Severity:** High — the two systems disagree, and nothing says so

### Description
*"delete the leave on 11 septmeber"* cancelled request #1 correctly. Nothing
touched the calendar: `_cancel_leave_with_gate` calls `cancel_leave` and stops.

The feature was one-way. Applying leave put an all-day entry on the calendar;
cancelling it left the entry there. The calendar then asserts the person is away
on a day they are working - to them, and to anyone who shares that calendar -
and no part of the conversation says so. Silent wrong state is the failure this
project cares most about (BUG-001, BUG-023 are the same shape).

It did not bite in the trace itself only by luck: request #1 predated the
calendar feature, so 11 September had no entry to orphan. The user's two live
requests, on 10 and 22 September, both had one.

- **Also wrong, and the same root cause:** the offer to *create* was folded into
  the leave's own confirmation, so the two directions were not symmetric and
  could not be. See BUG-037.

### Fix
- **Fixed:** 2026-09-01
- **Change:** both directions are now explicit offers made after the LMS write
  has succeeded. `_offer_calendar_block` after `apply_leave`,
  `_offer_calendar_release` after `cancel_leave`.
- **The event is found before the question is asked.** The day is read, matched
  against the exact title this feature would have written - both the plain and
  the `(half day)` spelling, since which one applies is not reliably
  recoverable from a rendered row - and the user is shown that exact title. No
  match means no question, so nobody is asked about an entry that does not
  exist. An unrelated event on the same day is never offered: deleting the
  wrong one cannot be undone (BUG-023).
- **Neither half can be lost to the other.** A calendar failure is reported
  beside the cancellation, never instead of it, and gets its own ledger line
  because at that point the two systems really do disagree. A *declined* offer
  gets no ledger line at all - a record of verified actions should not carry an
  entry for something nobody did.

## BUG-037: the confirmation promised a calendar entry the agent could not write

- **Found:** 2026-08-30 — found in the user's own testing, trace
  `traces/329ca15b896d.jsonl`
- **Severity:** High — the human's consent was spent on something that could
  not happen, and the half that *did* happen is irreversible

### Description
The user asked, in one sentence, to *"apply for a leave on 3rd september,
annual leave, reason: doc appointment. And create an event in calendar for this
leave"*.

The confirmation read *"You're about to apply for 1 working day of ANNUAL leave
on Thursday, 3 September 2026 — reason: doc appointment. I'll also block those
days out on your calendar as \"Leave: doc appointment\". Confirm? (yes/no)"*
They said yes. The leave was filed as request #568. Only then did the calendar
write check for a Nextcloud session, find none, and report that the entry could
not be created.

Everything downstream behaved correctly — the leave was not misreported, the
ledger carried both lines, and the final message said plainly that the calendar
entry had not been made. That is not the defect. The defect is that the
question asked *before* the irreversible step made a promise nothing had
checked, and by the time the promise failed there was no "no" left to give. The
user had asked for the calendar entry explicitly; being told afterwards to sign
in and ask again is a worse outcome than being told beforehand, when the leave
could still have waited.

This is BUG-013 in a new place. The LMS half of this gate has pre-flighted
against exactly this since it was written — *"asking the human to approve a
request that then fails ... spends their decision on nothing"* — and the
calendar half, added later, skipped it.

### Fix
- **Fixed:** 2026-08-30
- **Superseded, and the reason is the fix.** The first repair pre-flighted the
  calendar so the promise would be truthful. The promise itself was the
  problem: one answer was binding writes to two systems that fail
  independently. The calendar is now a separate offer made *after* the leave is
  filed (see BUG-038 and ARCHITECTURE 6.5), so the leave's confirmation makes
  no claim about the calendar at all and there is nothing left to pre-flight.
- **Original change:** `_ensure_calendar_for_leave` ran the Nextcloud sign-in
  handshake *before* `_build_apply_confirmation`, and the question was built
  from the result. The handshake already existed and is what every calendar tool uses —
  it opens Nextcloud's login in the shared window, emits `awaiting_auth` and
  waits — but the leave path had never called it, so a task that asked for a
  leave *and* a calendar entry got the LMS login and never the calendar one.
  It reported "not signed in" where it should have offered a way to sign in.
  With a session it promises the event as before; without one it says it can
  NOT add it, names the remedy, and still asks about the leave on its own
  terms.
- **The pause is the remedy, so the write re-checks.** The confirmation tells
  the user to sign in while it is waiting for their answer, which is only
  useful if signing in then actually works — so the write path keeps its own
  probe rather than trusting the pre-flight's verdict. Pinned by
  `test_signing_in_during_the_confirmation_still_gets_the_event`.
- **A broken browser and a signed-out one give the same answer here.** For
  "dare I promise this?" they are the same, so the probe never raises. The
  write path keeps the distinction, because there it changes what the user is
  told afterwards.

## BUG-036: `half_day="False"` was read as a half-day, so the user could not apply for a full day

- **Found:** 2026-08-18 — reported by the user, trace `traces/faaf0ea22fd2.jsonl`
- **Severity:** High — the run could not be completed at all, and the human was
  asked to approve a request that did not match what would be submitted

### Description
The user asked for a full day of sick leave and answered every question
correctly. The confirmation came back as *"0.5 working days of SICK leave on
Wednesday, 19 August 2026 (half-day)"*, they declined, and the model reissued
the identical call — three times in the trace, with no path out.

The model sent `"half_day": "False"` — Python's own `repr(False)` as a JSON
string, which small local models emit readily. Nothing coerced it. The loop
read the model's arguments raw (`args.get("half_day", False)`), and a non-empty
string is truthy in Python, so every agent-side gate treated it as a half-day.

The sharper half of the bug is the *divergence*. The MCP boundary validates
with pydantic, which coerces `"False"` to `False` correctly — so the request
that would actually be submitted was a full day, while the sentence the human
was asked to approve said half. Two different values for one argument, on
either side of the confirmation this agent's whole design exists to make
trustworthy. In the committed version the day count was computed agent-side too
(`calculate_working_days`), so both halves of the sentence were wrong together
and it merely read as consistent-but-incorrect; once the count started coming
from the LMS over MCP, the same bug produces a self-contradicting confirmation
— "1 working day … (half-day)" — which is worse.

- **Also latent:** `cancel_leave`'s `request_id` is declared `integer` and is
  matched with `==` against ids read from the live system. A model sending
  `"3"` would have been told the request was not one of its cancellable ones.

### Fix
- **Fixed:** 2026-08-18
- **Change:** `prompt.coerce_args` brings the model's arguments to the types
  the tool declares, called once in `loop.run` immediately after the arguments
  are parsed and before any gate, emit or dispatch reads them. It resolves the
  three schema shapes in play — bare `"type"`, the type-list form the
  agent-local schemas use, and the `anyOf` form pydantic generates for
  MCP-discovered tools — and repairs booleans, integers and numbers.
- **Deliberately at the boundary, not the call site.** Patching
  `_build_apply_confirmation` would have fixed the sentence and left the
  agent and the server still disagreeing about the value. One coercion, before
  anything reads the arguments, is what makes them equal.
- **Conservative.** Only strings are touched, and only where the schema says
  otherwise. A boolean field carrying `"maybe"` is left as it came, so it
  reaches `_validate_call` and the model as itself — silently resolving it to
  `True` would be this bug again.
- **Tests:** `tests/test_arg_coercion.py`, including the verbatim trace case.

---

## Known, understood, deliberately not fixed yet

- **The session signing key is a committed default** — `LMS_SECRET_KEY` falls
  back to `dev-secret-change-me`, which is in `auth.py`, `run.sh` and
  `.env.example`. It signs session cookies, so it can be used to mint a session
  for any `user_id` with no password: demonstrated during review by forging a
  manager session the API accepted. CWE-321 / CWE-798; OWASP ASVS v4.0 §2.10.
  The three-line fix and the reason for deferring it are in ARCHITECTURE.md
  §9.3 — briefly, refusing to start on the known-bad value would stop the
  project running for a reviewer who has not set a key, which is the wrong
  trade while the priority is that it can be cloned and run. Not a production
  deployment.
- **Lower severity, same review:** no PKCE on the OAuth2 flow (fine for a
  confidential client under OAuth 2.0, required by 2.1); any Nextcloud account
  self-provisions an LMS employee; identity joins on email, so an address
  change orphans a leave history.

## Known non-bugs (logged so they aren't rediscovered)
- **The `screenshot` tool captures real pixels but the model never sees
  them** — `llm.py` only sends text to LM Studio, no image content blocks.
  This is a deliberate scope boundary (see conversation), not a bug: fixing
  it would require a vision-capable model and a real architecture change,
  not a patch.
