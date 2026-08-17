"""The plan -> act -> observe loop, and the guardrails around it.

The target model is a local 7B 4-bit model, so nothing here trusts the model
to be correct. The rule this file exists to enforce:

    Code enforces facts. The model supplies conversation.

Every guardrail below was added in response to an observed failure, not a
hypothetical one. Each is tagged with a BUG-xxx id at the point it applies -
see BUGS.md for the trace that caused it, the fix, and its regression test.
Those inline tags are load-bearing: they are what stops a future reader
deleting a check that looks arbitrary out of context.

Shape of a turn:
    build context -> call model -> validate the tool call
      -> _dispatch (routing, plus the three gated mutations)
      -> record what actually happened -> loop

Budgets: AGENT_MAX_STEPS per task, AGENT_MAX_RETRIES per tool.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional

from playwright.async_api import Page

from lms.app.leave_service import calculate_working_days

from . import prompt as prompt_mod
from .dates import format_range, parse_iso
from .events import (
    ASK_USER,
    AUTH_OK,
    AWAITING_AUTH,
    ERROR,
    FINAL,
    RETRY,
    SCREENSHOT,
    USAGE,
    THOUGHT,
    TOOL_CALL,
    TOOL_RESULT,
    EventEmitter,
)
from .llm import LLMClient, LLMError
from .prompt import TOOL_NAMES, is_manager, required_args, schemas_for_role
from . import browser as browser_tools
from ncal.browser import (
    EventMayExistError as NcalEventMayExistError,
    NextcloudBrowser,
    ToolError as NcalToolError,
)

AskUserFn = Callable[[str], Awaitable[str]]

AFFIRMATIVE = {"yes", "y", "yeah", "yep", "confirm", "confirmed", "sure", "do it", "go ahead", "ok", "okay"}
NEGATIVE = {
    "no", "n", "nope", "nah", "cancel", "don't", "dont", "stop", "abort",
    "never mind", "nevermind", "not now", "not yet",
}


# Everything the user must have actually decided before they are shown a
# confirmation. leave_type/start/end are already schema-required, so in
# practice `reason` is the one this catches - but listing all four keeps the
# completeness contract in one readable place (BUG-011).
REQUIRED_APPLY_FIELDS = ("leave_type", "start", "end", "reason")


def _missing_apply_fields(args: Dict[str, Any]) -> list[str]:
    """Which required apply_leave fields are absent, empty, or whitespace."""
    return [
        field
        for field in REQUIRED_APPLY_FIELDS
        if args.get(field) is None or not str(args.get(field)).strip()
    ]


# The blocking event's identity is fixed here rather than taken from the
# model. "Blocking a range" has no user-supplied title to ground against, and
# letting the model name it would either invent something (rejected) or force
# a pointless extra question. 00:00-23:55 rather than an all-day flag because
# the editor's time picker only offers 5-minute steps, so 23:55 is the latest
# selectable minute - the span still covers every day in the range end to end.
BLOCK_EVENT_TITLE = "On leave"
BLOCK_START_TIME = "00:00"
BLOCK_END_TIME = "23:55"


LEAVE_STATUSES = ("pending", "approved", "rejected", "cancelled")

# Ways a model spells "no filter" when it should have omitted the field or
# sent JSON null. "None" is Python's repr leaking through the model's own
# formatting, and it is the one that actually bit (BUG-026).
_NULLISH_FILTERS = {"", "none", "null", "all", "any", "undefined", "n/a"}


def _normalize_status_filter(raw: Any) -> tuple:
    """Interpret read_leave_requests' optional status filter.

    Returns (status, error). `status` is a real status or None for "no
    filter"; `error` is a message when the value cannot mean anything.

    This exists because the filter used to be passed through untouched into a
    string comparison, so an unusable value matched no rows and produced an
    empty list - indistinguishable from a genuinely empty account. Confirmed
    live: the model sent the string "None", every row was filtered out, and
    the agent told the user "there are currently no leave requests on file for
    you" while a pending request sat in the database. A filter that cannot be
    honoured has to fail loudly; silence here becomes a false statement of
    fact to the user.
    """
    if raw is None:
        return None, None
    text = str(raw).strip()
    if text.lower() in _NULLISH_FILTERS:
        return None, None
    if text.lower() in LEAVE_STATUSES:
        return text.lower(), None
    return None, (
        f"'{raw}' is not a leave status. Use one of {', '.join(LEAVE_STATUSES)}, or omit "
        "the field entirely to list every request. Nothing was read - do not treat this "
        "as an empty list."
    )


# Sentences that talk ABOUT the exchange rather than answering it. Observed
# verbatim in live finals: "The user's original request has been completed.",
# "The user confirmed with yes after a clarification step, and the deletion
# was completed successfully." None of it is information the user lacks - they
# were there - and it pushes the actual answer down the message (BUG-035).
_META_SENTENCE = re.compile(
    r"^\s*(the user(?:'s)?\b|i (?:have |then |now )?(?:displayed|showed|retrieved|completed)\b"
    r"|displayed\b|this (?:completes|fulfils|fulfills)\b|the (?:request|task) (?:has been|was)\b)",
    re.I,
)


def _plain_text(text: str) -> str:
    """Drop process narration, keep the answer.

    A blunt instrument on purpose: it removes whole sentences that open by
    describing the interaction, and leaves everything else exactly as the
    model wrote it. Rewriting the model's prose in code would be worse - the
    parts worth keeping are the parts we cannot generate.

    If that leaves nothing, the original stands: an empty reply is a far
    worse failure than a wordy one.
    """
    if not text:
        return text

    def is_noise(sentence: str) -> bool:
        # Only drop narration that carries nothing else. A sentence naming a
        # date, a time or a title is answering the question even if it opens
        # clumsily ("Displayed the user's events for August: ..."), and
        # deleting it would take the answer with it.
        if not _META_SENTENCE.match(sentence):
            return False
        # A digit or a genuinely quoted span counts as content. A bare
        # apostrophe does not - "the user's request has been completed" is
        # pure narration, and matching on the ' in "user's" kept it alive.
        return not re.search(r"\d|[\"“”]|'[^']{2,}'", sentence)

    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [s for s in sentences if s.strip() and not is_noise(s)]
    cleaned = " ".join(kept).strip()
    return cleaned or text.strip()


def _times_from_display(shown: str) -> Optional[tuple]:
    """"12:00 PM - 2:00 PM" -> ("12:00", "14:00"), or None if unreadable.

    The grid renders times for humans; a move has to write them back as
    24-hour values. Returning None rather than guessing keeps a half-read
    time from silently relocating an event to the wrong hour.
    """
    found = re.findall(r"(\d{1,2})(?::(\d{2}))?\s*([APap][Mm])?", shown or "")
    parts = [f for f in found if f[0] != ""]
    if len(parts) < 2:
        return None

    out = []
    for hour_s, minute_s, meridiem in parts[:2]:
        hour, minute = int(hour_s), int(minute_s or 0)
        if meridiem:
            upper = meridiem.upper()
            if upper == "PM" and hour != 12:
                hour += 12
            elif upper == "AM" and hour == 12:
                hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        out.append(f"{hour:02d}:{minute:02d}")
    return (out[0], out[1])


def _event_signature(
    title: str,
    date_str: str,
    start_time: str,
    end_time: str,
    description: Optional[str] = None,
    end_date: Optional[str] = None,
) -> tuple:
    """Identity of a calendar event for the confirmation ledger (BUG-018).

    Deliberately covers every field the human is shown in the confirmation
    question and nothing else: that equivalence is what makes suppressing a
    second confirmation safe. Change any of them and the signature changes,
    so the human is asked afresh about the thing that actually differs.
    """
    return (
        title.strip(),
        date_str,
        end_date or date_str,
        start_time,
        end_time,
        (description or "").strip(),
    )


# Words that carry no meaning of their own in a leave reason, so a model
# using them is not inventing anything. Everything else in a reason has to
# have come from the user (BUG-015).
_REASON_FILLER = {
    "reason", "reasons", "leave", "day", "days", "off", "the", "and", "for",
    "with", "some", "need", "want", "take", "taking", "have", "has", "due",
    "this", "that", "from", "will", "would", "like", "please", "apply",
    "applying", "request", "requesting", "going", "out",
}


def _significant_words(text: str) -> set:
    """Lowercased content words, crudely singularised.

    Deliberately simple: apostrophes dropped so "doctor's" matches "doctors",
    a trailing "s" trimmed so plurals match, short tokens and filler removed.
    """
    cleaned = re.sub(r"['’]", "", (text or "").lower())
    words = set()
    for token in re.split(r"[^a-z0-9]+", cleaned):
        if len(token) < 3 or token in _REASON_FILLER:
            continue
        words.add(token[:-1] if len(token) > 3 and token.endswith("s") else token)
    return words


def _reason_is_grounded(reason: str, user_texts: list) -> bool:
    """Did the reason actually come from the user, or did the model make it up?

    BUG-015: the completeness check (BUG-011) only tested that `reason` was
    non-empty, which a model can satisfy by inventing one - it submitted
    "Family gathering" and "Personal reasons" the user had never said, and
    the user rightly objected that they were never asked. Presence is not
    provenance.

    A leave reason ends up on an official record, so it should be the user's
    words rather than the agent's guess. Every content word in the reason
    must appear somewhere the user actually wrote.
    """
    needed = _significant_words(reason)
    if not needed:
        return False  # nothing but filler is not a reason
    said = set()
    for text in user_texts:
        said |= _significant_words(text)
    return needed <= said


_WEEKDAY_NAMES = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
_WEEKDAY_RE = re.compile(
    r"\b(" + "|".join(_WEEKDAY_NAMES) + r")\b", re.IGNORECASE
)


def _weekday_mismatch(user_text: str, start_iso: str, end_iso: str) -> Optional[str]:
    """If the user named a weekday, the dates must actually fall on one.

    BUG-012: asked for "next friday", the model returned 2026-08-11 - a
    Tuesday. The anchor table listed the right answer; it simply read the
    wrong row. A weekday name in the user's own words is a cheap, exact
    check the code can run, so a mismatch never reaches the user as a
    plausible-looking confirmation.

    Deliberately lenient: it passes if *any* named weekday matches either end
    of the range, so "Monday to Wednesday" is fine. It only fires when none
    of the weekdays the user named appear anywhere in the range - which is
    the unambiguous case.
    """
    named = {_WEEKDAY_NAMES[m.lower()] for m in _WEEKDAY_RE.findall(user_text or "")}
    if not named:
        return None

    start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    if (end - start).days > 6:
        return None  # a range over a week long covers every weekday anyway

    covered = set()
    cursor = start
    while cursor <= end:
        covered.add(cursor.weekday())
        cursor += timedelta(days=1)

    if named & covered:
        return None

    wanted = ", ".join(
        sorted(n for n, i in _WEEKDAY_NAMES.items() if i in named)
    ).title()
    return (
        f"Date mismatch: the user said {wanted}, but {start_iso} is a "
        f"{start.strftime('%A')}"
        + (f" and {end_iso} is a {end.strftime('%A')}" if end != start else "")
        + ". Look up the correct date in the exact-phrase list in your "
        "instructions and call apply_leave again with it. Nothing has been submitted."
    )


def _safe_range(start_iso: Optional[str], end_iso: Optional[str], fallback: Optional[str]) -> str:
    """Human-readable date range from the row's ISO attributes.

    Falls back to the page's own display text if the attributes are missing or
    unparseable, so a formatting change on the page can degrade this text but
    can never raise inside a confirmation the human is waiting on.
    """
    try:
        return format_range(str(start_iso), str(end_iso))
    except (ValueError, TypeError):
        return fallback or "an unknown date"


def _classify_confirmation_reply(reply: str) -> str:
    """Three-way, not binary: a reply that's neither a clear yes nor a clear
    no (e.g. "it's a doctor appointment") must not be silently treated as a
    decline - that discards real information the user is trying to give
    (BUG-006). Returns "yes", "no", or "unclear".

    Exact matches first, then a near-miss pass for short replies (BUG-032).
    "ys" is a typo for "yes", not an ambiguity, and treating it as one cost a
    user three confirmation prompts for one deletion - observed live. The
    fuzzy pass is deliberately narrow: single short tokens only, so a
    sentence carrying real information still lands on "unclear" and reaches
    BUG-006's handling intact. Anything close to BOTH sets stays unclear.
    """
    normalized = reply.strip().lower()
    if normalized in AFFIRMATIVE:
        return "yes"
    if normalized in NEGATIVE:
        return "no"

    # Only rescue something that was plainly meant to be one word.
    if len(normalized) <= 5 and normalized.isalpha():
        near_yes = difflib.get_close_matches(normalized, AFFIRMATIVE, n=1, cutoff=0.75)
        near_no = difflib.get_close_matches(normalized, NEGATIVE, n=1, cutoff=0.75)
        if near_yes and not near_no:
            return "yes"
        if near_no and not near_yes:
            return "no"
    return "unclear"


class AgentLoop:
    def __init__(
        self,
        page: Page,
        emitter: EventEmitter,
        ask_user: AskUserFn,
        user_name: str,
        user_role: str,
        screenshots_dir: Path,
        ncal_base_url: str,
        max_steps: Optional[int] = None,
        max_retries: Optional[int] = None,
        llm: Optional[LLMClient] = None,
    ):
        self.page = page
        self.emitter = emitter
        self.ask_user = ask_user
        self.user_name = user_name
        self.user_role = user_role
        self.screenshots_dir = screenshots_dir
        self.max_steps = max_steps or int(os.getenv("AGENT_MAX_STEPS", "12"))
        self.max_retries = max_retries or int(os.getenv("AGENT_MAX_RETRIES", "3"))
        self.llm = llm or LLMClient()
        self.user_texts: list[str] = []  # replaced per run(); see last_user_text
        # Same browser/page as the LMS - one SSO login covers both apps in
        # the common case (see ncal/browser.py's from_existing_page
        # docstring). It is NOT guaranteed to still be valid by the time a
        # calendar tool actually runs though: the LMS's own session cookie
        # (replayed from storage_state.json on every task, per
        # AgentBrowser.ensure_authenticated) can outlive Nextcloud's
        # independently-expiring session, and nothing re-checks Nextcloud
        # specifically - confirmed live, a stale Nextcloud session left the
        # page stuck on Nextcloud's login/404 pages while the LMS side
        # looked completely fine. _ensure_ncal_authenticated() is the fix:
        # checked lazily, right before the first calendar tool use per run.
        self.ncal = NextcloudBrowser.from_existing_page(page, ncal_base_url)
        self._ncal_authed = False
        # Calendar confirmation ledger, per run (BUG-018). A human who has
        # already approved an exact event should not be asked twice just
        # because the browser flaked: _event_preconfirmed holds signatures
        # confirmed by the human whose creation then failed *before* any
        # write, so an identical retry runs straight through.
        # _events_created holds signatures that actually landed, so a model
        # that calls create_event twice gets refused rather than silently
        # creating a duplicate. Both die with the run - there is no
        # cross-run memory anywhere in this agent, and consent should not be
        # the one exception.
        self._event_preconfirmed: set = set()
        self._events_created: set = set()
        # Deletions get the same treatment (BUG-028). Unlike a create, a
        # failed delete is never ambiguous: delete_event reads the day back,
        # so "still there" is established fact rather than a maybe. That makes
        # replaying a confirmed deletion strictly safe - there is no partial
        # state to worry about, only an action that did or did not happen.
        self._deletes_confirmed: set = set()
        # One decision by the user should cost one answer, wherever they
        # happen to give it (BUG-033). A gate's confirmation and the model's
        # own ask_user are two channels onto the same question, and they did
        # not talk to each other: observed live, a user answered "ys", the
        # gate read it as unclear, the model asked again in its own words,
        # the user said "yes" - and the gate then asked a THIRD time, because
        # the yes had gone to ask_user rather than to the gate. Whichever
        # channel hears the yes now records it against the pending intent.
        self._pending_confirmation: Optional[tuple] = None
        self._confirmed_intents: set = set()

    @property
    def last_user_text(self) -> str:
        """The user's most recent words - always the tail of `user_texts`.

        A derived view rather than a second variable: the two were previously
        assigned in lockstep at five sites, which is one invariant too many to
        maintain by hand.
        """
        return self.user_texts[-1] if self.user_texts else ""

    async def _ask(self, question: str) -> str:
        """Put a question to the human and record their reply.

        Every question the agent asks goes through here, so the trace event
        and the `user_texts` record can never drift apart - they used to be
        written by hand at five separate sites.
        """
        await self.emitter.emit(ASK_USER, {"question": question})
        reply = await self.ask_user(question)
        self.user_texts.append(reply)
        # A yes here settles whatever confirmation is outstanding, even when
        # the model asked the question rather than the gate (BUG-033).
        if self._pending_confirmation and _classify_confirmation_reply(reply) == "yes":
            self._confirmed_intents.add(self._pending_confirmation)
            self._pending_confirmation = None
        return reply

    async def _confirm_intent(self, intent: tuple, question: str) -> tuple:
        """Confirm `intent`, honouring a yes the user already gave elsewhere.

        Returns (verdict, reply) exactly like _confirm. `intent` identifies
        the specific action - every field the human is shown - so a yes can
        only ever settle the thing it was about.
        """
        if intent in self._confirmed_intents:
            return "yes", None
        self._pending_confirmation = intent
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            self._confirmed_intents.add(intent)
        if verdict == "no":
            # An explicit refusal must not be left outstanding for a later,
            # unrelated "yes" to pick up.
            self._pending_confirmation = None
        return verdict, reply

    async def _confirm(self, question: str) -> tuple:
        """Ask for confirmation and classify the answer three ways.

        Returns (verdict, reply) where verdict is "yes" | "no" | "unclear".
        """
        reply = await self._ask(question)
        return _classify_confirmation_reply(reply), reply

    async def run(self, task: str) -> str:
        system_prompt = prompt_mod.build_system_prompt(date.today(), self.user_name, self.user_role)
        # An employee is never shown the manager tools at all (the dispatch
        # gate refuses them regardless - this only keeps them out of sight).
        tool_schemas = schemas_for_role(self.user_role)
        messages: list[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": task},
        ]

        retry_counts: Dict[str, int] = {}
        step = 0
        screenshot_seq = 0
        # Re-checked once per run, not once per connection - same cadence as
        # the LMS's own ensure_authenticated, which re-validates every task
        # rather than trusting a session stays good indefinitely.
        self._ncal_authed = False
        self.last_messages = messages  # exposed for tests to inspect the transcript
        self.mutation_log: list[str] = []  # ground-truth record, built from tool results only
        self._plain_outcomes: list[str] = []  # the subset already phrased for a human
        self.token_usage: Dict[str, Any] = {}  # what this run cost, per the provider
        self.mutation_failures = 0  # how many of those did not succeed
        any_tool_executed = False  # BUG-002 guard: blocks a first-move finish
        nudges_used = 0  # BUG-003 guard: budgeted nudges before bare text ends the run
        # The user's own most recent words, used for the weekday cross-check
        # (BUG-012). Updated on every ask_user reply, including the
        # confirmation gate's - a correction like "no, next week friday" is
        # exactly the text that needs checking against.
        # Everything the user has actually written this run, oldest first.
        # `last_user_text` is a view onto the end of this list - the reason on
        # a leave request must be traceable to one of these entries, not
        # invented by the model (BUG-015).
        self.user_texts = [task]

        while step < self.max_steps:
            try:
                assistant_msg = await self.llm.chat(messages, tool_schemas)
            except LLMError as e:
                await self.emitter.emit(ERROR, {"message": str(e)})
                return f"I couldn't reach the language model: {e}"
            await self._record_usage(step + 1)

            messages.append(_strip_to_openai_shape(assistant_msg))

            content = (assistant_msg.get("content") or "").strip()
            if content:
                await self.emitter.emit(THOUGHT, {"text": content})

            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls:
                # BUG-003: bare text (often a clarifying question the model
                # forgot to ask via ask_user) used to end the run immediately,
                # silently dropping the human's reply into a brand-new run
                # with no memory of the question. Nudge once toward an
                # explicit tool choice before accepting it as final - this
                # costs one extra turn only for runs that hit the bug; a
                # model that already calls ask_user/finish properly never
                # takes this path.
                # BUG-012: this was a single one-shot nudge per run, so a
                # model that drifted into prose a second time ended the task
                # dead - including right after the user had corrected a wrong
                # date and was waiting for it to retry. Give it the same
                # retry budget every other correction path gets.
                if nudges_used < self.max_retries:
                    nudges_used += 1
                    await self.emitter.emit(
                        RETRY,
                        {
                            "tool": "(no tool call)",
                            "reason": "Model replied with plain text and no tool call - nudging "
                            "toward an explicit ask_user/finish choice instead of ending the run.",
                            "attempt": nudges_used,
                        },
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "You must respond with a tool call, not plain text. If you're "
                                "asking me something, call ask_user with that question so I can "
                                "reply without losing this conversation. If you're done, call "
                                "finish with your summary."
                            ),
                        }
                    )
                    # Deliberately does NOT consume a step. A nudge is a
                    # correction, not progress, and charging the task budget
                    # for the model's formatting habit shortens every run it
                    # touches - measured live on nemotron, which opens with
                    # prose in most runs, sometimes more than once. The loop
                    # still cannot spin here: nudges_used is capped by
                    # max_retries just above.
                    continue
                # Still no tool call after the nudge - treat as final rather
                # than looping forever.
                return await self._finish(content or "(no response)")

            primary, extras = tool_calls[0], tool_calls[1:]
            for extra in extras:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": extra["id"],
                        "content": json.dumps(
                            {
                                "ok": False,
                                "error": "Only one tool call is processed per turn. This call "
                                "was skipped - call it again next turn if still needed.",
                            }
                        ),
                    }
                )

            name = primary["function"]["name"]
            try:
                args = json.loads(primary["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = None

            error = _validate_call(name, args)
            if error:
                retry_counts[name] = retry_counts.get(name, 0) + 1
                await self.emitter.emit(RETRY, {"tool": name, "reason": error, "attempt": retry_counts[name]})
                if retry_counts[name] > self.max_retries:
                    return await self._finish(f"Gave up on '{name}' after {self.max_retries} invalid attempts.")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": primary["id"],
                        "content": json.dumps({"ok": False, "error": error}),
                    }
                )
                step += 1
                continue

            await self.emitter.emit(TOOL_CALL, {"tool": name, "args": args})

            if name == "finish":
                if not any_tool_executed:
                    # BUG-002: finish was reachable as the very first action of
                    # a run, with nothing checked and nothing done - the
                    # verified-outcome ledger only corrects a claim against a
                    # result that was actually attempted, so a claim with zero
                    # attempts behind it slips through with nothing to
                    # contradict it. Require at least one real tool call
                    # (a read, ask_user, or a mutation) before finish is honored.
                    retry_counts["finish"] = retry_counts.get("finish", 0) + 1
                    reason = (
                        "finish cannot be called before any other tool has run this task - "
                        "check real state first (e.g. read_leave_requests, read_balances) or "
                        "ask_user, then finish."
                    )
                    await self.emitter.emit(
                        RETRY, {"tool": "finish", "reason": reason, "attempt": retry_counts["finish"]}
                    )
                    if retry_counts["finish"] > self.max_retries:
                        return await self._finish(
                            "Gave up: repeatedly tried to finish without checking any real state."
                        )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": primary["id"],
                            "content": json.dumps({"ok": False, "error": reason}),
                        }
                    )
                    step += 1
                    continue
                return await self._finish(args.get("summary", "Done."))

            try:
                result = await self._dispatch(name, args, screenshot_seq)
                if name == "screenshot":
                    screenshot_seq += 1
            except Exception as e:  # tool-level failure (element missing, navigation error, ...)
                retry_counts[name] = retry_counts.get(name, 0) + 1
                result = {"ok": False, "error": f"Tool error: {e}"}
                await self.emitter.emit(RETRY, {"tool": name, "reason": str(e), "attempt": retry_counts[name]})
                if retry_counts[name] > self.max_retries:
                    self._record_mutation(name, args, result)
                    return await self._finish(
                        f"Gave up on '{name}' after {self.max_retries} failed attempts: {e}"
                    )

            any_tool_executed = True
            self._record_mutation(name, args, result)
            await self.emitter.emit(TOOL_RESULT, {"tool": name, "result": result})
            messages.append(
                {"role": "tool", "tool_call_id": primary["id"], "content": json.dumps(result, default=str)}
            )
            step += 1

        return await self._finish(f"Stopped after reaching the {self.max_steps}-step budget for this task.")

    def _record_mutation(self, name: str, args: Dict[str, Any], result: Dict[str, Any]) -> None:
        """Append a ground-truth line for apply_leave/cancel_leave, built only
        from the tool's actual result - this is what the ledger in _finish
        reports, regardless of what the model later claims happened."""
        if name not in (
            "apply_leave", "cancel_leave", "approve_leave", "reject_leave",
            "create_event", "delete_event", "move_event", "block_calendar",
        ):
            return

        if result.get("confirmed") is False:
            # An unclear confirmation reply (BUG-006) is a step in the
            # confirmation handshake, not an attempt against the system:
            # nothing was submitted or cancelled, and the user watched the
            # whole exchange happen in the chat. Recording it as a mutation
            # made an ordinary "wrong date, then supply a reason, then yes"
            # conversation render as a list of failures in the final message
            # (BUG-008). The model still receives the full result - only the
            # user-facing ledger skips it.
            return

        if name == "apply_leave":
            when = format_range(str(args.get("start")), str(args.get("end")))
            if result.get("ok"):
                line = (
                    f"Applied leave: request #{result.get('request_id')} "
                    f"({args.get('leave_type')} on {when}) - succeeded."
                )
            else:
                if result.get("errors"):
                    errors = "; ".join(result["errors"])
                else:
                    # Covers the confirmation-denied path (BUG-005), which
                    # uses "message" like cancel_leave's abort does, not
                    # "errors" - falling through to "unknown error" here
                    # would misreport a plain denial as a mystery failure.
                    errors = result.get("message") or result.get("error") or "unknown error"
                line = (
                    f"Apply leave for {args.get('leave_type')} on {when} "
                    f"did NOT succeed: {errors}"
                )
            self.mutation_log.append(line)
        elif name in ("approve_leave", "reject_leave"):
            # A decision on someone else's leave is the mutation most worth
            # recording from ground truth: the employee it affects is not in
            # the conversation to notice if the model misreports it (BUG-001).
            request_id = args.get("request_id")
            past, noun = (
                ("Approved", "Approval") if name == "approve_leave" else ("Rejected", "Rejection")
            )
            if result.get("ok"):
                line = f"{past} request #{request_id} - succeeded."
            else:
                reason = result.get("message") or result.get("error") or "unknown reason"
                line = f"{noun} of request #{request_id} did NOT complete: {reason}"
            self.mutation_log.append(line)
        elif name in ("create_event", "delete_event", "move_event", "block_calendar"):
            # Calendar mutations get a plain, user-facing sentence built from
            # the verified result (BUG-035). It becomes the thing the user
            # actually reads, so it says what happened and stops - no
            # "the user confirmed with yes after a clarification step".
            if result.get("ok"):
                line = str(result.get("message") or f"{name} succeeded.")
                # Kept separately from the ledger: the ledger's lines are
                # audit records ("... - succeeded."), phrased to be checked
                # rather than read. These are already written for a person,
                # so they can stand as the reply itself.
                self._plain_outcomes.append(line)
            else:
                reason = result.get("error") or result.get("message") or "unknown reason"
                line = f"{name} did NOT complete: {reason}"
            self.mutation_log.append(line)
        else:  # cancel_leave
            request_id = args.get("request_id")
            if result.get("ok"):
                line = f"Cancelled request #{request_id} - succeeded."
            else:
                reason = result.get("message") or result.get("error") or "unknown reason"
                line = f"Cancel request #{request_id} did NOT complete: {reason}"
            self.mutation_log.append(line)

        if not result.get("ok"):
            self.mutation_failures += 1

    async def _record_usage(self, turn: int) -> None:
        """Record what the turn just taken cost, if the provider said.

        Read off the client rather than returned by chat(), so a stand-in LLM
        that reports nothing (every test's FakeLLM, or a provider that omits
        the block) simply contributes nothing instead of breaking the run.

        Worth having because the shape of this agent's bill is not where
        people expect: the loop is stateless, so every turn re-sends the
        system prompt and all prior messages, and the fixed prefix alone
        measured 4,875 tokens for an employee before the user has said
        anything. A three-turn task therefore pays for that prefix three
        times, while the actual leave and calendar data in it is worth about
        a hundred tokens. None of that was visible anywhere until now.
        """
        usage = getattr(self.llm, "last_usage", None)
        if not usage:
            return
        for key in ("prompt", "completion", "total", "reasoning"):
            if usage.get(key):
                self.token_usage[key] = self.token_usage.get(key, 0) + usage[key]
        if usage.get("cost"):
            self.token_usage["cost"] = round(
                self.token_usage.get("cost", 0.0) + float(usage["cost"]), 6
            )
        self.token_usage["turns"] = turn
        await self.emitter.emit(USAGE, {"turn": turn, **usage})

    def _clean_mutation_result(self) -> Optional[str]:
        """The one verified thing this run did, phrased for the user - or None.

        Only when exactly one mutation happened, it succeeded, and it already
        carries human wording. Anything messier - a failure, several actions -
        still needs the model's account plus the ledger, because summarising
        *that* well is a language problem, not a formatting one.
        """
        if self.mutation_failures or len(self.mutation_log) != 1:
            return None
        if len(self._plain_outcomes) != 1:
            return None
        return self._plain_outcomes[0]

    def _ledger_is_worth_showing(self) -> bool:
        """The ledger exists to catch the model misreporting what happened
        (BUG-001), not to narrate every run. A single mutation that plainly
        succeeded cannot be misreported in a way this footer would reveal, so
        appending it is pure noise - the model's own one-line summary already
        says the same thing (BUG-008).

        It still shows whenever there is something to catch: any failure or
        denial, or several mutations in one run - multi-step runs being
        exactly where a small model loses track of what it did, which is the
        case BUG-001 was built for.
        """
        if not self.mutation_log:
            return False
        if len(self.mutation_log) == 1 and self.mutation_failures == 0:
            return False
        return True

    async def _finish(self, model_text: str) -> str:
        final_text = _plain_text(model_text)
        if self._clean_mutation_result() is not None:
            # One verified mutation, no failures: say what happened and stop.
            # The model's own version narrated the machinery around the act -
            # "The user confirmed with yes after a clarification step, and the
            # deletion was completed successfully" - which tells the user
            # things they already know and buries the one fact they wanted
            # (BUG-035). This sentence is built from the tool result, so it is
            # both shorter and more trustworthy than the paraphrase.
            final_text = self._clean_mutation_result()
        elif self._ledger_is_worth_showing():
            ledger = "\n".join(f"- {line}" for line in self.mutation_log)
            final_text = f"{final_text}\n\nVerified outcome (from system records, not the model's account):\n{ledger}"
        # The trace keeps the complete record even when the chat text omits
        # it - only the user-facing message is trimmed.
        await self.emitter.emit(
            FINAL,
            {
                "summary": model_text,
                "verified_actions": list(self.mutation_log),
                "text": final_text,
                # Run total, so a trace can be costed without replaying it.
                "usage": dict(self.token_usage),
            },
        )
        return final_text

    async def _ensure_ncal_authenticated(self) -> None:
        """Lazily confirm the shared browser session is actually signed into
        Nextcloud, before the first calendar tool use each run.

        Not a given just because the LMS side already checked out fine this
        run (see the comment on self._ncal_authed in __init__ for why) -
        confirmed live, a stale Nextcloud session left every calendar tool
        call failing against Nextcloud's own login/404 pages while
        /api/auth/me kept validating the LMS session as if nothing were
        wrong. Same shape as AgentBrowser.ensure_authenticated: navigate to
        the real login page, wait for a human to sign in, poll for success.
        """
        if self._ncal_authed:
            return
        if await self.ncal.is_signed_in_probe():
            self._ncal_authed = True
            return

        timeout_seconds = int(os.getenv("AUTH_TIMEOUT_SECONDS", "180"))
        await self.page.goto(f"{self.ncal.base_url}/login")
        await self.emitter.emit(
            AWAITING_AUTH,
            {
                "message": (
                    "Your Nextcloud session has expired - waiting for you to sign in "
                    "again in the browser window…"
                ),
                "timeout_seconds": timeout_seconds,
            },
        )

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            # is_signed_in_probe(), not is_signed_in(): the latter calls
            # self.page.goto(), which would repeatedly navigate the human
            # away from the login form they're actively filling in on this
            # same shared page - confirmed live, it reproduced exactly as
            # "the page keeps reloading itself" every 0.5s.
            if await self.ncal.is_signed_in_probe():
                await self.emitter.emit(AUTH_OK, {"system": "Nextcloud Calendar"})
                self._ncal_authed = True
                return
            await asyncio.sleep(0.5)

        raise TimeoutError(f"No successful Nextcloud sign-in detected within {timeout_seconds}s.")

    async def _dispatch(self, name: str, args: Dict[str, Any], screenshot_seq: int) -> Dict[str, Any]:
        if name == "ask_user":
            answer = await self._ask(args["question"])
            return {"ok": True, "answer": answer}

        if name == "cancel_leave":
            return await self._cancel_leave_with_gate(args)

        if name == "screenshot":
            path = self.screenshots_dir / f"{screenshot_seq:03d}.png"
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            result = await browser_tools.screenshot(self.page, str(path))
            url = f"/traces/{self.emitter.run_id}/screenshots/{screenshot_seq:03d}.png"
            await self.emitter.emit(SCREENSHOT, {"path": str(path), "url": url})
            return result

        if name == "goto_page":
            return await browser_tools.goto_page(self.page, args["target"])
        if name == "read_balances":
            return {"balances": await browser_tools.read_balances(self.page)}
        if name == "read_leave_requests":
            status, error = _normalize_status_filter(args.get("status"))
            if error:
                return {"ok": False, "error": error}
            return {"requests": await browser_tools.read_leave_requests(self.page, status)}
        if name == "read_holidays":
            return {"holidays": await browser_tools.read_holidays(self.page)}
        if name == "apply_leave":
            return await self._apply_leave_with_gates(args)

        if name == "list_events":
            await self._ensure_ncal_authenticated()
            # Null-ish spellings mean "no preset given", not a range called
            # "None" - the same normalisation read_leave_requests needed
            # (BUG-026). Left unhandled here, `range: null` quietly fell back
            # to today and the model read an empty day as an empty calendar.
            raw = args.get("range")
            preset = None if raw is None or str(raw).strip().lower() in _NULLISH_FILTERS else str(raw)
            try:
                events = await self.ncal.list_events(
                    range=preset,
                    date=args.get("date"),
                    start=args.get("start"),
                    end=args.get("end"),
                )
            except NcalToolError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "events": events}
        if name == "move_event":
            await self._ensure_ncal_authenticated()
            return await self._move_event_with_gate(args)
        if name == "create_event":
            await self._ensure_ncal_authenticated()
            return await self._create_event_with_gate(args)
        if name == "delete_event":
            await self._ensure_ncal_authenticated()
            return await self._delete_event_with_gate(args)
        if name == "block_calendar":
            # No _ensure_ncal_authenticated() here: the leave precondition is
            # read from the LMS and very often ends the call before any
            # calendar work happens. Authenticating first would drag the user
            # through a Nextcloud sign-in to be told their leave isn't
            # applied. The gate authenticates itself once it needs to write.
            return await self._block_calendar_with_gates(args)

        if name in ("read_pending_approvals", "approve_leave", "reject_leave"):
            # Enforcement, not decoration. schemas_for_role already keeps these
            # out of an employee's tool list, but that is a hint to the model,
            # and a prompt rule is not enforcement. Without this check a
            # non-manager reaches _ensure_on(page, "approvals"), where the nav
            # link does not render, falls through to a raw goto, and fails with
            # an opaque navigation timeout instead of a legible refusal.
            if not is_manager(self.user_role):
                return {
                    "ok": False,
                    "error": (
                        f"'{name}' is only available to managers, and you are signed in as "
                        f"{self.user_name} ({self.user_role}). Tell the user you cannot "
                        "approve or reject leave from this account, and finish."
                    ),
                }
            if name == "read_pending_approvals":
                return {"approvals": await browser_tools.read_pending_approvals(self.page)}
            return await self._decide_leave_with_gate(
                args, approve=(name == "approve_leave")
            )

        raise ValueError(f"Unknown tool '{name}'")

    async def _cancel_leave_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Cancel a request, by id or by the date it falls on, after the human
        confirms the specific request in words.

        Safety-critical: the confirmation lives here, not in the prompt, so it
        holds regardless of what the model remembers to do.

        Resolving a date to an id happens here rather than being demanded from
        the user (BUG-027). A person knows they booked "the 30th"; the id is an
        internal number they have no reason to hold. Confirmed live: asked to
        cancel leave on 30 August, the agent asked twice for a request id it
        could have looked up itself. The lookup is also the safer place for
        this - matching against the live list means a date that matches
        nothing, or matches two requests, is caught here instead of becoming a
        guess.
        """
        request_id = args.get("request_id")
        on_date = str(args.get("date") or "").strip()

        if request_id is None and not on_date:
            return {
                "ok": False,
                "needs": ["request_id or date"],
                "message": (
                    "Cannot cancel anything yet - give either a request_id, or the date "
                    "(YYYY-MM-DD) the leave falls on and it will be looked up. Nothing has "
                    "been cancelled."
                ),
            }

        # Read the live list once: it resolves a date, and it supplies the
        # detail the confirmation is built from. Same principle as the
        # approval confirmations - describe the request from what the record
        # says, never from what the model asserted.
        rows = await browser_tools.read_leave_requests(self.page, None)
        cancellable = [
            r for r in rows if (r.get("status") or "").strip().lower() in ("pending", "approved")
        ]

        if request_id is None:
            target_day = parse_iso(on_date)
            if target_day is None:
                return {
                    "ok": False,
                    "error": (
                        f"The date must be YYYY-MM-DD - got {on_date!r}. Nothing has been "
                        "cancelled."
                    ),
                }

            matches = []
            for row in cancellable:
                start, end = parse_iso(row.get("start_date") or ""), parse_iso(
                    row.get("end_date") or ""
                )
                if start and end and start <= target_day <= end:
                    matches.append(row)

            if not matches:
                listing = (
                    "; ".join(
                        f"#{r['id']} {r.get('type')} {format_range(r['start_date'], r['end_date'])}"
                        for r in cancellable
                    )
                    or "none"
                )
                return {
                    "ok": False,
                    "error": (
                        f"No cancellable leave covers {format_range(on_date, on_date)}. "
                        f"Your pending or approved requests are: {listing}. Nothing has been "
                        "cancelled - tell the user exactly this rather than asking them for "
                        "a request id."
                    ),
                }
            if len(matches) > 1:
                listing = "; ".join(
                    f"#{r['id']} {r.get('type')} ({r.get('status')})" for r in matches
                )
                return {
                    "ok": False,
                    "ambiguous": True,
                    "message": (
                        f"{len(matches)} requests cover that date: {listing}. Call ask_user to "
                        "find out which one they mean, then call cancel_leave with that "
                        "request_id. Nothing has been cancelled."
                    ),
                }
            request_id = matches[0]["id"]

        match = next((r for r in cancellable if r["id"] == request_id), None)
        if match is None:
            listing = (
                "; ".join(
                    f"#{r['id']} {r.get('type')} {format_range(r['start_date'], r['end_date'])}"
                    for r in cancellable
                )
                or "none"
            )
            return {
                "ok": False,
                "error": (
                    f"Request #{request_id} is not one of your cancellable requests. Pending "
                    f"or approved: {listing}. Nothing has been cancelled."
                ),
            }

        # Built from the record, not from the model's arguments. "#3" alone
        # told the user nothing about what they were agreeing to lose.
        detail = (
            f"{match.get('type')} on {format_range(match['start_date'], match['end_date'])}"
            f" ({match.get('days')} day(s), status {match.get('status')})"
        )
        reason = (match.get("reason") or "").strip()
        if reason and reason != "—":
            detail += f', reason "{reason}"'
        question = (
            f"The agent wants to cancel leave request #{request_id} — {detail}. "
            "Confirm cancellation? (yes/no)"
        )
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            return await browser_tools.cancel_leave(self.page, request_id)
        if verdict == "no":
            return {"ok": False, "message": "Cancellation aborted: user did not confirm."}
        # BUG-006: not a plain yes/no - surface the actual reply instead
        # of guessing. Nothing has been cancelled.
        return {
            "ok": False,
            "confirmed": False,
            "message": (
                f'The user did not give a plain yes/no - they replied: "{reply}". '
                "Nothing has been cancelled yet. Read their reply: if it changes what "
                "should happen, act on it; otherwise call ask_user again for a clear yes or no."
            ),
        }

    async def _move_event_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Move an event to another day behind ONE confirmation.

        Composed of a create and a delete, but the human is asked once, about
        the thing they actually want: "move X from A to B". Driving it as two
        separate tools asked them to approve a deletion and then a creation -
        two irreversible-sounding questions for one intent, with the event
        briefly appearing to be simply destroyed. Worse, if they said yes to
        the delete and no to the create, the event was just gone.

        Create first, delete second, deliberately. If the delete fails we are
        left with a duplicate, which is visible and fixable; if the create
        failed after a delete the event would be gone with nothing to recover
        from. Losing the user's data is the one outcome worth ordering around.
        """
        missing = [f for f in ("title", "from_date", "to_date") if not str(args.get(f) or "").strip()]
        if missing:
            return {
                "ok": False,
                "needs": missing,
                "message": (
                    f"Cannot move anything yet - still missing: {', '.join(missing)}. Call "
                    "list_events for the day it is on now, then call move_event with the "
                    "exact title, the date it is on, and the date it should go to."
                ),
            }

        title = str(args["title"]).strip()
        from_day, to_day = parse_iso(str(args["from_date"])), parse_iso(str(args["to_date"]))
        if from_day is None or to_day is None:
            return {
                "ok": False,
                "error": (
                    f"Dates must be YYYY-MM-DD - got from_date={args['from_date']!r}, "
                    f"to_date={args['to_date']!r}. Nothing has been moved."
                ),
            }
        # Same day is allowed when the TIME is what is changing. Refusing it
        # outright sent the model back to delete_event + create_event, which
        # is precisely the two-confirmation path this tool exists to remove -
        # observed live, on a request to shift a lunch by two hours.
        retiming = from_day == to_day
        if retiming and not (str(args.get("start_time") or "").strip()
                             and str(args.get("end_time") or "").strip()):
            return {
                "ok": False,
                "needs": ["start_time", "end_time"],
                "message": (
                    f"'{title}' is already on {from_day.isoformat()}. If the user wants it at a "
                    "different time that day, call move_event again with start_time and "
                    "end_time; otherwise there is nothing to change."
                ),
            }

        # Find it, and take its times from the record rather than from the
        # model - a move should preserve the time unless the user changed it.
        try:
            on_day = await self.ncal.list_events(date=from_day.isoformat())
        except NcalToolError as e:
            return {"ok": False, "error": str(e)}

        match = next((e for e in on_day if title.lower() in (e.get("title") or "").lower()), None)
        if match is None:
            present = ", ".join(e.get("title", "?") for e in on_day) or "nothing"
            return {
                "ok": False,
                "error": (
                    f"No event matching '{title}' on {format_range(from_day.isoformat(), from_day.isoformat())}. "
                    f"That day has: {present}. Nothing has been moved."
                ),
            }

        start_time = str(args.get("start_time") or "").strip()
        end_time = str(args.get("end_time") or "").strip()
        if not (start_time and end_time):
            parsed = _times_from_display(match.get("time") or "")
            if parsed is None:
                return {
                    "ok": False,
                    "needs": ["start_time", "end_time"],
                    "message": (
                        f"Could not read the existing time for '{title}' (shown as "
                        f"{match.get('time')!r}), so it cannot be carried over. Call move_event "
                        "again with start_time and end_time, or ask the user for them."
                    ),
                }
            start_time, end_time = parsed

        exact_title = match.get("title") or title
        if retiming:
            question = (
                f'Change "{exact_title}" on {format_range(to_day.isoformat(), to_day.isoformat())} '
                f"to {start_time}-{end_time}? (yes/no)"
            )
        else:
            question = (
                f'Move "{exact_title}" from {format_range(from_day.isoformat(), from_day.isoformat())} '
                f"to {format_range(to_day.isoformat(), to_day.isoformat())}, "
                f"{start_time}-{end_time}? (yes/no)"
            )
        verdict, reply = await self._confirm_intent(
            ("move_event", exact_title, from_day.isoformat(), to_day.isoformat(), start_time, end_time),
            question,
        )
        if verdict == "no":
            return {"ok": False, "message": "Move aborted: user did not confirm."}
        if verdict != "yes":
            return {
                "ok": False,
                "confirmed": False,
                "message": (
                    f'The user did not give a plain yes/no - they replied: "{reply}". '
                    "Nothing has been moved. If their reply changes the dates, call move_event "
                    "again with them; otherwise call ask_user for a clear yes or no."
                ),
            }

        sig = _event_signature(exact_title, to_day.isoformat(), start_time, end_time)
        diagnostics = self.screenshots_dir.parent / "diagnostics"

        if retiming:
            # Opposite order to a real move, and deliberately: both copies
            # would share a title AND a date, so delete_event could not tell
            # the old one from the new and might remove the replacement.
            # Deleting first is also far less costly than it once sounded -
            # the event goes to the trash bin, not to nothing.
            try:
                removed = await self.ncal.delete_event(
                    title=exact_title, date=from_day.isoformat(), artifact_dir=diagnostics
                )
            except NcalToolError as e:
                removed = {"ok": False, "error": str(e)}
            if not removed.get("ok"):
                return {
                    "ok": False,
                    "error": removed.get("error"),
                    "message": (
                        f"'{exact_title}' could not be removed from {from_day.isoformat()}, so "
                        "its time is unchanged. Nothing was lost."
                    ),
                }
            created = await self._run_create_event(
                sig, title=exact_title, date=to_day.isoformat(),
                start_time=start_time, end_time=end_time,
            )
            if not created.get("ok"):
                old = _times_from_display(match.get("time") or "") or (None, None)
                restored = None
                if old[0]:
                    restored = await self._run_create_event(
                        _event_signature(exact_title, from_day.isoformat(), old[0], old[1]),
                        title=exact_title, date=from_day.isoformat(),
                        start_time=old[0], end_time=old[1],
                    )
                return {
                    "ok": False,
                    "error": created.get("error") or created.get("message"),
                    "message": (
                        f"'{exact_title}' was removed but could not be re-created at the new "
                        + ("time, and the original time was restored." if restored and restored.get("ok")
                           else "time. It is in the calendar's trash and can be restored from there.")
                        + " Tell the user exactly this."
                    ),
                }
            self._deletes_confirmed.discard((exact_title, from_day.isoformat()))
            return {
                "ok": True,
                "message": (
                    f"Changed '{exact_title}' on {to_day.isoformat()} to {start_time}-{end_time}"
                ),
            }

        created = await self._run_create_event(
            sig, title=exact_title, date=to_day.isoformat(),
            start_time=start_time, end_time=end_time,
        )
        if not created.get("ok"):
            return {
                "ok": False,
                "error": created.get("error") or created.get("message"),
                "message": (
                    f"The copy on {to_day.isoformat()} could not be created, so the original "
                    f"on {from_day.isoformat()} has been left exactly where it was. Nothing "
                    "was lost. Tell the user what failed."
                ),
            }

        try:
            removed = await self.ncal.delete_event(
                title=exact_title, date=from_day.isoformat(),
                artifact_dir=self.screenshots_dir.parent / "diagnostics",
            )
        except NcalToolError as e:
            removed = {"ok": False, "error": str(e)}

        if not removed.get("ok"):
            return {
                "ok": False,
                "partial": True,
                "error": removed.get("error"),
                "message": (
                    f"'{exact_title}' was created on {to_day.isoformat()} but the original on "
                    f"{from_day.isoformat()} could NOT be removed, so it now appears on both "
                    "days. Tell the user plainly that there is a duplicate and which date "
                    "still needs clearing - do not describe this as a completed move."
                ),
            }

        self._deletes_confirmed.discard((exact_title, from_day.isoformat()))
        return {
            "ok": True,
            "message": (
                f"Moved '{exact_title}' from {from_day.isoformat()} to {to_day.isoformat()} "
                f"({start_time}-{end_time})"
            ),
        }

    async def _delete_event_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Delete a calendar event, but only one that actually exists and only
        after the human confirms it by name.

        Existence is checked here rather than left to the browser layer for
        the same reason approvals check the queue first: a confirmation for a
        thing that is not there wastes the human's one real decision, and a
        title the model half-remembered must never become a delete of whatever
        happened to be nearby. The exact title is required - no fuzzy
        matching, because the cost of matching the wrong event is unrecoverable
        (there is no undo, which is the whole reason this tool exists).
        """
        missing = [f for f in ("title", "date") if not str(args.get(f) or "").strip()]
        if missing:
            return {
                "ok": False,
                "needs": missing,
                "message": (
                    f"Cannot delete anything yet - still missing: {', '.join(missing)}. Call "
                    "list_events to see what is on the calendar, then call delete_event with "
                    "the exact title and date. Nothing has been deleted."
                ),
            }

        title, date_str = str(args["title"]).strip(), str(args["date"]).strip()
        if parse_iso(date_str) is None:
            return {
                "ok": False,
                "error": (
                    f"The date must be YYYY-MM-DD - got {date_str!r}. Nothing has been deleted."
                ),
            }

        # BUG-028: the browser can fail to reach the Delete control several
        # times in a row, and each attempt used to re-ask. Observed live: the
        # same deletion was put to the user five times in one run, which
        # teaches them to stop reading confirmations - the opposite of what
        # the gate is for. The signature covers everything they were shown, so
        # a different event still gets its own question.
        sig = (title, date_str)
        if sig not in self._deletes_confirmed:
            # Not "permanently ... cannot be undone": Nextcloud moves a
            # deleted event to its trash bin (the row keeps a deleted_at
            # stamp rather than disappearing), so that warning overstated the
            # stakes of every delete - which is what made a third prompt for
            # the same deletion feel like an interrogation.
            question = (
                f'Delete the calendar event "{title}" on {format_range(date_str, date_str)}? '
                "It goes to your calendar's trash, so it can be restored there. (yes/no)"
            )
            verdict, reply = await self._confirm_intent(("delete_event", title, date_str), question)
            if verdict == "no":
                return {"ok": False, "message": "Deletion aborted: user did not confirm."}
            if verdict != "yes":
                return {
                    "ok": False,
                    "confirmed": False,
                    "message": (
                        f'The user did not give a plain yes/no - they replied: "{reply}". '
                        "Nothing has been deleted. If their reply names a different event, call "
                        "delete_event again with that one; otherwise call ask_user for a clear "
                        "yes or no."
                    ),
                }
            self._deletes_confirmed.add(sig)

        try:
            result = await self.ncal.delete_event(
                title=title, date=date_str, artifact_dir=self.screenshots_dir.parent / "diagnostics"
            )
        except NcalToolError as e:
            return {"ok": False, "error": str(e)}

        # A deleted event may legitimately be created again in the same run,
        # so it must not stay in the ledger as "already created".
        if result.get("ok"):
            self._events_created = {
                sig for sig in self._events_created if not (sig[0] == title and sig[1] == date_str)
            }
        return result

    async def _block_calendar_with_gates(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Block a date range on the calendar, gated on leave already existing.

        Three gates: completeness -> leave precondition -> confirmation.

        The middle one is the point of this tool. A user who says "block my
        calendar, I'm on leave those days" is stating a *premise*, not asking
        for a leave application - but a model reads it as an instruction and
        starts assembling apply_leave (BUG-019, seen live). Leaving that to
        the prompt would repeat the mistake this codebase keeps relearning:
        this tool cannot apply for leave, at all, by construction. It checks,
        reports, and hands the decision back to the human.

        No title argument, deliberately. The blocking event's title is chosen
        here, so there is nothing for the model to invent and the grounding
        check that guards create_event has nothing to guard.
        """
        missing = [f for f in ("start", "end") if not str(args.get(f) or "").strip()]
        if missing:
            return {
                "ok": False,
                "needs": missing,
                "message": (
                    f"Cannot block anything yet - still missing: {', '.join(missing)}. Call "
                    "ask_user for the missing date(s), then call block_calendar again. "
                    "Nothing has been blocked."
                ),
            }

        start, end = parse_iso(str(args["start"])), parse_iso(str(args["end"]))
        if start is None or end is None:
            return {
                "ok": False,
                "error": (
                    f"Dates must be YYYY-MM-DD - got start={args['start']!r}, "
                    f"end={args['end']!r}. Nothing has been blocked."
                ),
            }
        if end < start:
            return {
                "ok": False,
                "error": (
                    f"The end date {end.isoformat()} is before the start date "
                    f"{start.isoformat()}. Nothing has been blocked."
                ),
            }

        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]

        # --- gate 2: is this range actually covered by leave? ---------------
        # Every calendar day counts, weekends included: the user asked to
        # block the range, and a single spanning event covers it regardless.
        # Coverage is accumulated across all live requests rather than
        # looked for in a single one, so a range split over two adjacent
        # requests is correctly seen as covered.
        requests = await browser_tools.read_leave_requests(self.page, None)
        covered: set = set()
        for req in requests:
            if (req.get("status") or "").strip().lower() not in ("pending", "approved"):
                continue
            req_start, req_end = parse_iso(req.get("start_date") or ""), parse_iso(
                req.get("end_date") or ""
            )
            if req_start is None or req_end is None:
                continue
            for i in range((req_end - req_start).days + 1):
                covered.add(req_start + timedelta(days=i))

        uncovered = [d for d in days if d not in covered]
        if uncovered:
            # Code-generated, not paraphrased (BUG-014): the model is told
            # exactly which dates are unprotected and explicitly forbidden
            # from fixing it on its own initiative.
            gap = format_range(uncovered[0].isoformat(), uncovered[-1].isoformat())
            return {
                "ok": False,
                "needs_leave": True,
                "uncovered_dates": [d.isoformat() for d in uncovered],
                "message": (
                    f"Nothing has been blocked. You have no pending or approved leave "
                    f"covering {gap}. Do NOT call apply_leave on your own initiative - the "
                    "user asked you to block their calendar, not to book leave. Tell them "
                    "their leave for these dates has not been applied for yet, that you will "
                    "block the calendar once it has been, and use ask_user to ask whether "
                    "they want you to apply for it now. Only if they say yes, call apply_leave "
                    "(you will need the leave type and their own words for the reason), and "
                    "then call block_calendar again afterwards."
                ),
            }

        # --- gate 3: confirmation -------------------------------------------
        span = format_range(start.isoformat(), end.isoformat())
        question = (
            f"You're about to block your calendar for {span} — one event titled "
            f'"{BLOCK_EVENT_TITLE}" spanning all {len(days)} day(s). Confirm? (yes/no)'
        )
        sig = _event_signature(
            BLOCK_EVENT_TITLE,
            start.isoformat(),
            BLOCK_START_TIME,
            BLOCK_END_TIME,
            None,
            end.isoformat(),
        )
        if sig in self._events_created:
            return {
                "ok": False,
                "already_created": True,
                "message": (
                    f"Your calendar was already blocked for {span} earlier in this task. "
                    "Nothing further was done. Tell the user and finish."
                ),
            }

        if sig not in self._event_preconfirmed:
            verdict, reply = await self._confirm(question)
            if verdict == "no":
                return {"ok": False, "message": "Calendar blocking aborted: user did not confirm."}
            if verdict != "yes":
                return {
                    "ok": False,
                    "confirmed": False,
                    "message": (
                        f'The user did not give a plain yes/no - they replied: "{reply}". '
                        "Nothing has been blocked yet. If their reply changes the dates, call "
                        "block_calendar again with the corrected range; otherwise call ask_user "
                        "for a clear yes or no."
                    ),
                }

        await self._ensure_ncal_authenticated()
        return await self._run_create_event(
            sig,
            title=BLOCK_EVENT_TITLE,
            date=start.isoformat(),
            start_time=BLOCK_START_TIME,
            end_time=BLOCK_END_TIME,
            end_date=end.isoformat(),
        )

    async def _run_create_event(
        self,
        sig: tuple,
        *,
        title: str,
        date: str,
        start_time: str,
        end_time: str,
        description: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Execute a create_event whose confirmation is already settled, and
        keep the ledger honest about what the browser actually did.

        The three outcomes are deliberately not collapsed: whether a retry is
        safe depends entirely on which side of the Save click the failure
        landed on, and only ncal.browser knows that.
        """
        try:
            result = await self.ncal.create_event(
                title=title,
                date=date,
                start_time=start_time,
                end_time=end_time,
                description=description,
                end_date=end_date,
            )
        except NcalEventMayExistError as e:
            # The write may already have landed. Do NOT pre-confirm a retry -
            # that is exactly how a duplicate gets made without the human
            # seeing a second confirmation.
            self._event_preconfirmed.discard(sig)
            return {
                "ok": False,
                "may_have_been_created": True,
                "error": str(e),
                "message": (
                    "This may or may not have been created. Do NOT call create_event again. "
                    "Call list_events for that date to check what is actually on the calendar, "
                    "then tell the user what you found."
                ),
            }
        except NcalToolError as e:
            # Failed before anything was written, so a retry is free - and the
            # human's confirmation still stands for this exact event.
            self._event_preconfirmed.add(sig)
            return {
                "ok": False,
                "error": str(e),
                "message": (
                    "Nothing was created - this failed before anything was written. You may "
                    "call create_event again with the SAME details to retry; the user's "
                    "confirmation still stands, so they will not be asked again."
                ),
            }
        if result.get("ok"):
            self._events_created.add(sig)
            self._event_preconfirmed.discard(sig)
        return result

    async def _create_event_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Create a calendar event through three gates: completeness,
        grounding, confirmation - the same shape as _cancel_leave_with_gate,
        not _apply_leave_with_gates' full five stages, because there is no
        dry-run/pre-flight endpoint for calendar the way validate_leave
        exists for the LMS.
        """
        required = ("title", "date", "start_time", "end_time")
        missing = [f for f in required if not str(args.get(f) or "").strip()]
        if missing:
            return {
                "ok": False,
                "confirmed": False,
                "needs": missing,
                "message": (
                    f"Cannot ask the user to confirm yet - still missing: "
                    f"{', '.join(missing)}. Call ask_user to get the missing detail(s), then "
                    "call create_event again with everything filled in. Do not invent a value. "
                    "Nothing has been created."
                ),
            }

        title = str(args["title"])
        description = args.get("description")
        # Same rule as a leave reason (BUG-015): the model inventing a
        # plausible title/description is worse than it inventing nothing,
        # because this goes straight onto the user's real calendar.
        if not _reason_is_grounded(title, self.user_texts):
            return {
                "ok": False,
                "confirmed": False,
                "needs": ["title"],
                "message": (
                    f'You wrote the title "{title}", but the user never said that. Do not '
                    "invent or assume an event title. Call ask_user to ask what the event "
                    "should be called, then call create_event again using the words they give "
                    "you. Nothing has been created."
                ),
            }
        if description and not _reason_is_grounded(str(description), self.user_texts):
            return {
                "ok": False,
                "confirmed": False,
                "needs": ["description"],
                "message": (
                    f'You wrote the description "{description}", but the user never said that. '
                    "Do not invent one. Call ask_user for the description, or call create_event "
                    "again with description omitted if the user did not give one. Nothing has "
                    "been created."
                ),
            }

        date_str, start_time, end_time = args["date"], args["start_time"], args["end_time"]
        sig = _event_signature(title, date_str, start_time, end_time, description)

        # Already created this exact event in this run - refuse rather than
        # silently make a second one. Each Save issues a fresh event UUID, so
        # a duplicate here is invisible to the model and permanent for the
        # user (BUG-018).
        if sig in self._events_created:
            return {
                "ok": False,
                "already_created": True,
                "message": (
                    f'The event "{title}" on {date_str} {start_time}-{end_time} was already '
                    "created earlier in this task. Nothing further was done - do not create it "
                    "again. Tell the user it is already on their calendar and finish."
                ),
            }

        # BUG-018: the human already approved this exact event and the attempt
        # failed before anything was written. Asking them to approve the
        # identical thing a second time is noise, not safety - the signature
        # covers every field they were shown, so any change to what they
        # approved falls through to a fresh confirmation below.
        if sig in self._event_preconfirmed:
            return await self._run_create_event(
                sig,
                title=title,
                date=date_str,
                start_time=start_time,
                end_time=end_time,
                description=description,
            )

        desc_text = f' — "{description}"' if description else ""
        question = (
            f'You\'re about to create the calendar event "{title}" on {date_str} from '
            f"{start_time} to {end_time}{desc_text}. Confirm? (yes/no)"
        )
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            return await self._run_create_event(
                sig,
                title=title,
                date=date_str,
                start_time=start_time,
                end_time=end_time,
                description=description,
            )
        if verdict == "no":
            return {"ok": False, "message": "Event creation aborted: user did not confirm."}
        # BUG-006: not a plain yes/no - surface the actual reply instead of
        # guessing. Nothing has been created.
        return {
            "ok": False,
            "confirmed": False,
            "message": (
                f'The user did not give a plain yes/no - they replied: "{reply}". '
                "Nothing has been created yet. Read their reply: if it supplies missing "
                "information or a correction, call create_event again with that included so "
                "the confirmation is asked again correctly; otherwise call ask_user again for "
                "a clear yes or no."
            ),
        }

    async def _apply_leave_with_gates(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Submit a leave request through five sequential gates.

        Each stage returns early on failure, so the request only reaches the
        real form once every one has passed:

          1. completeness   - every field actually known          (BUG-011)
          2. grounding      - the reason came from the user       (BUG-015)
          3. weekday check  - dates match any weekday they named  (BUG-012)
          4. pre-flight     - the server's own rules, dry run     (BUG-013)
          5. confirmation   - the human approves the exact detail (BUG-005)
        """
        missing = _missing_apply_fields(args)
        if missing:
            return {
                "ok": False,
                "confirmed": False,
                "needs": missing,
                "message": (
                    f"Cannot ask the user to confirm yet - still missing: "
                    f"{', '.join(missing)}. Call ask_user to get the missing detail(s) "
                    "from the user, then call apply_leave again with everything filled "
                    "in. Do not invent a value. Nothing has been submitted."
                ),
            }

        # BUG-015: a reason being present is not the same as the user
        # having given it. The model satisfied the check above by making
        # one up ("Family gathering"), and the user's objection was
        # exactly "you did not ask for a reason". A leave reason goes on
        # an official record, so it must be the user's own words.
        if not _reason_is_grounded(str(args.get("reason")), self.user_texts):
            return {
                "ok": False,
                "confirmed": False,
                "needs": ["reason"],
                "message": (
                    f'You wrote the reason "{args.get("reason")}", but the user never '
                    "said that. Do not invent or assume a reason. Call ask_user to ask "
                    "the user what the reason is, then call apply_leave again using "
                    "the words they give you. Nothing has been submitted."
                ),
            }

        leave_type = args["leave_type"]
        start_str = args["start"]
        end_str = args["end"]
        half_day = args.get("half_day", False)
        reason = args.get("reason")

        # BUG-012: if the user named a weekday, the resolved date has to
        # land on it. Catching this here means a wrong date never reaches
        # the user dressed up as a plausible confirmation.
        try:
            mismatch = _weekday_mismatch(self.last_user_text, start_str, end_str)
        except ValueError:
            mismatch = None  # malformed date - the real submission will reject it
        if mismatch:
            return {"ok": False, "confirmed": False, "message": mismatch}

        # BUG-013: dry-run the server's real rules before taking a
        # confirmation. Asking the human to approve a request that then
        # fails on an overlap or a balance limit spends their decision on
        # nothing, and buries the actual reason behind a confirmation
        # step. Validating first means every confirmation shown is for a
        # request that can actually succeed.
        preflight = await browser_tools.validate_leave(
            self.page,
            leave_type=leave_type,
            start=start_str,
            end=end_str,
            half_day=half_day,
            reason=reason,
        )
        if not preflight.get("ok", True):
            # BUG-014: do NOT hand the reason to the model and hope it
            # relays it - it demonstrably paraphrases the detail away
            # ("there is a conflict") and then cannot answer "which one?".
            # The explanation is built here, from the structured error
            # fields, and put in front of the user directly. The model
            # gets the same text afterwards to reason with.
            explanation = self._explain_validation_errors(
                preflight.get("errors", []), leave_type, start_str, end_str
            )
            reply = await self._ask(explanation)
            return {
                "ok": False,
                "confirmed": False,
                "errors": [e["message"] for e in preflight.get("errors", [])],
                "shown_to_user": explanation,
                "user_reply": reply,
                "message": (
                    f"The request was NOT submitted. The user has already been shown "
                    f"this exact explanation: \"{explanation}\" They replied: \"{reply}\". "
                    "Do not repeat the explanation back to them - act on their reply."
                ),
            }

        # Safety-critical: confirmation lives here, not in the prompt, so
        # it holds regardless of what the model asked (or didn't ask)
        # beforehand - same reasoning as cancel_leave's gate (BUG-005).
        question = await self._build_apply_confirmation(
            leave_type, start_str, end_str, half_day, reason
        )
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            submitted = await browser_tools.apply_leave(
                self.page,
                leave_type=leave_type,
                start=start_str,
                end=end_str,
                half_day=half_day,
                reason=reason,
            )
            if not submitted.get("ok"):
                # Pre-flight passed but the real submission still failed -
                # a race, or a rule the dry run could not see. Rare, but
                # the user must still be told the specifics directly
                # rather than via the model (BUG-014).
                detail = "; ".join(
                    submitted.get("errors") or [submitted.get("error", "Unknown problem.")]
                )
                notice = (
                    f"I could not apply {leave_type} leave for "
                    f"{format_range(start_str, end_str)} after all: {detail}\n\n"
                    "Nothing has been submitted. What would you like to do instead?"
                )
                follow_up = await self._ask(notice)
                submitted = dict(submitted)
                submitted["shown_to_user"] = notice
                submitted["user_reply"] = follow_up
            return submitted
        if verdict == "no":
            return {"ok": False, "message": "Application aborted: user did not confirm."}
        # BUG-006: not a plain yes/no - often the user supplying missing
        # information (like a reason) rather than deciding anything.
        # Surface it verbatim so the model can incorporate it and retry,
        # instead of the code discarding it and guessing "no". Nothing
        # has been submitted.
        return {
            "ok": False,
            "confirmed": False,
            "message": (
                f'The user did not give a plain yes/no - they replied: "{reply}". '
                "Nothing has been submitted yet. Read their reply: if it supplies missing "
                "information (like a reason or a date change), call apply_leave again with "
                "that information included so the confirmation is asked again correctly; "
                "otherwise call ask_user again for a clear yes or no."
            ),
        }

    async def _decide_leave_with_gate(
        self, args: Dict[str, Any], approve: bool
    ) -> Dict[str, Any]:
        """Approve or reject someone else's leave, through three gates.

        This is the only tool whose effect lands on a person who is not in the
        conversation: it changes an employee's leave record and their balance,
        and they never see the confirmation. That asymmetry is why every fact
        in the confirmation is read from the live queue rather than taken from
        the model's arguments - the model supplies a request id and nothing
        else, so it cannot misdescribe what is about to happen.

          1. completeness - a rejection carries a note              (BUG-011)
          2. grounding    - the note is the manager's own words     (BUG-015)
          3. existence    - the id is really in this manager's queue(BUG-013)
          4. confirmation - the human approves the exact request    (BUG-005)
        """
        request_id = args["request_id"]
        note = args.get("note")
        verb = "approve" if approve else "reject"

        # A rejection lands on the employee's record with no explanation
        # unless the manager gives one, so treat a missing note exactly as
        # apply_leave treats a missing reason. Approval notes stay optional.
        if not approve and not str(note or "").strip():
            return {
                "ok": False,
                "confirmed": False,
                "needs": ["note"],
                "message": (
                    "Cannot reject a request without a note explaining why - it goes onto "
                    "the employee's record. Call ask_user to ask the manager for their "
                    "reason, then call reject_leave again with it. Do not invent one. "
                    "Nothing has been rejected."
                ),
            }

        # BUG-015, applied to the decision note: a note that is present is not
        # a note the manager actually gave. The employee reads this.
        if note and not _reason_is_grounded(str(note), self.user_texts):
            return {
                "ok": False,
                "confirmed": False,
                "needs": ["note"],
                "message": (
                    f'You wrote the note "{note}", but the user never said that. Do not '
                    f"invent a reason for {verb}ing someone's leave. Call ask_user to ask "
                    f"what the note should say, then call {verb}_leave again using their "
                    "words. Nothing has been decided."
                ),
            }

        # BUG-013, applied to approvals: never take a confirmation for a
        # decision that cannot happen. The queue is also the only trustworthy
        # source of the request's real details.
        queue = await browser_tools.read_pending_approvals(self.page)
        match = next((row for row in queue if row["id"] == request_id), None)
        if match is None:
            # BUG-014: generated here, from the real queue, and shown to the
            # user directly - the model reliably paraphrases "which requests
            # are actually pending?" into something the user cannot act on.
            explanation = self._explain_missing_approval(request_id, queue, verb)
            reply = await self._ask(explanation)
            return {
                "ok": False,
                "confirmed": False,
                "shown_to_user": explanation,
                "user_reply": reply,
                "message": (
                    f"Request #{request_id} is not in your pending queue, so nothing was "
                    f'{verb}ed. The user has already been shown this exact explanation: '
                    f'"{explanation}" They replied: "{reply}". Do not repeat the '
                    "explanation back to them - act on their reply."
                ),
            }

        question = self._build_decision_confirmation(match, approve, note)
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            return await browser_tools.decide_leave(
                self.page, request_id, approve, note
            )
        if verdict == "no":
            return {
                "ok": False,
                "message": f"Decision aborted: user did not confirm {verb}ing #{request_id}.",
            }
        # BUG-006: neither a clear yes nor a clear no. Surface it verbatim
        # rather than guessing - on this path a guess decides someone's leave.
        return {
            "ok": False,
            "confirmed": False,
            "message": (
                f'The user did not give a plain yes/no - they replied: "{reply}". '
                f"Request #{request_id} has NOT been {verb}ed. Read their reply: if it "
                f"supplies a note or changes which request they mean, call the right tool "
                "again with that information; otherwise call ask_user for a clear yes or no."
            ),
        }

    def _explain_missing_approval(self, request_id: int, queue: list, verb: str) -> str:
        """Say which requests really are awaiting a decision.

        A bare "request #12 not found" leaves the manager with no next move,
        and the model cannot be trusted to list the queue accurately from the
        tool result (BUG-014) - so the list is built here and shown directly.
        """
        if not queue:
            return (
                f"I could not {verb} request #{request_id} - there is nothing waiting for "
                "your decision at the moment. Nothing has been changed. Is there something "
                "else you would like to do?"
            )

        lines = [
            f"I could not {verb} request #{request_id} - it is not in your pending queue. "
            "It may already have been decided, or it may belong to someone who does not "
            "report to you.",
            "",
            "These are the requests waiting for your decision:",
        ]
        for row in queue:
            when = _safe_range(row.get("start_date"), row.get("end_date"), row.get("dates"))
            lines.append(
                f"  • #{row['id']} - {row.get('employee') or 'Unknown'}, "
                f"{row.get('type') or 'Leave'} on {when}"
            )
        lines.append("")
        lines.append("Nothing has been changed. Which one did you mean?")
        return "\n".join(lines)

    def _build_decision_confirmation(
        self, row: Dict[str, Any], approve: bool, note: Optional[str]
    ) -> str:
        """Build the confirmation entirely from the live queue row.

        Not one fact here comes from the model's arguments except the request
        id it looked up, so the manager is always shown what the system is
        really about to do rather than what the model believes it is doing.
        """
        when = _safe_range(row.get("start_date"), row.get("end_date"), row.get("dates"))
        employee = row.get("employee") or "an employee"
        leave_type = row.get("type") or "leave"
        days = row.get("days")
        days_text = f"{days} " if days else ""
        note_text = f' with the note: "{note}"' if note else " with no note"
        return (
            f"You're about to {'APPROVE' if approve else 'REJECT'} request #{row['id']} — "
            f"{employee}'s {leave_type}, {days_text}on {when}{note_text}. "
            f"This changes {employee}'s leave record and balance. Confirm? (yes/no)"
        )

    def _explain_validation_errors(
        self, errors: list, leave_type: str, start_iso: str, end_iso: str
    ) -> str:
        """Turn structured validation errors into a complete explanation.

        Written from the errors' `context` fields rather than their prose, so
        the specifics - which request, which dates, which balance - are always
        present. This is generated in code precisely because the model cannot
        be trusted to carry the detail through (BUG-014).
        """
        when = format_range(start_iso, end_iso)
        lines = [f"I could not apply {leave_type} leave for {when}:"]

        for err in errors:
            code = err.get("code")
            context = err.get("context") or {}

            if code == "OVERLAP" and context.get("conflicts"):
                for c in context["conflicts"]:
                    clash_when = format_range(c["start_date"], c["end_date"])
                    lines.append(
                        f"  • It overlaps your existing request #{c['request_id']} - "
                        f"{c['leave_type']} on {clash_when} ({c['status']})."
                    )
            elif code == "INSUFFICIENT_BALANCE" and context:
                lines.append(
                    f"  • You do not have enough {context['leave_type']}: this request needs "
                    f"{context['requested_days']:g} day(s) but only "
                    f"{context['available_days']:g} are available "
                    f"({context['used_days']:g} used, {context['pending_days']:g} pending, "
                    f"out of {context['allocated_days']:g} allocated)."
                )
            else:
                lines.append(f"  • {err.get('message', 'Unknown problem.')}")

        lines.append("")
        lines.append(
            "Nothing has been submitted. What would you like to do - pick different dates, "
            "or cancel the conflicting existing request?"
        )
        return "\n".join(lines)

    async def _build_apply_confirmation(
        self, leave_type: str, start_str: str, end_str: str, half_day: bool, reason: Optional[str]
    ) -> str:
        """Build the confirmation question, including a real working-day
        count computed the same way the server will (weekends and holidays
        excluded) - not just an echo of the raw dates the model chose."""
        day_count_text = ""
        try:
            start = date.fromisoformat(start_str)
            end = date.fromisoformat(end_str)
            holidays_raw = await browser_tools.read_holidays(self.page)
            holidays = {date.fromisoformat(h["day"]) for h in holidays_raw}
            days = calculate_working_days(start, end, half_day, holidays)
            day_word = "day" if days == 1 else "days"
            day_count_text = f"{days:g} working {day_word} of "
        except (ValueError, TypeError):
            # Malformed date from the model - let the real submission surface
            # a clean validation error rather than failing the preview here.
            pass

        half_day_text = " (half-day)" if half_day else ""
        reason_text = f"reason: {reason}" if reason else "no reason given"
        # Weekday-bearing human format, not ISO: "Monday, 10 August 2026" makes
        # a wrong date obvious when the user asked for a Thursday, which raw
        # "2026-08-10" does not. This is the last line of defence for dates the
        # anchor table can't cover (far-future ones especially).
        return (
            f"You're about to apply for {day_count_text}{leave_type} leave on "
            f"{format_range(start_str, end_str)}{half_day_text} — {reason_text}. "
            "Confirm? (yes/no)"
        )


def _validate_call(name: Optional[str], args: Optional[Dict[str, Any]]) -> Optional[str]:
    if name is None or name not in TOOL_NAMES:
        return f"'{name}' is not a known tool. Valid tools: {sorted(TOOL_NAMES)}"
    if args is None:
        return "Tool arguments were not valid JSON. Send a single valid JSON object."
    missing = [k for k in required_args(name) if k not in args or args[k] in (None, "")]
    if missing:
        return f"Missing required argument(s) for '{name}': {missing}"
    return None


def _strip_to_openai_shape(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only the fields the API expects when echoing the assistant turn back."""
    out = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return out
