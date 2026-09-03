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
from .mcp_client import McpToolClient
from .prompt import (
    AGENT_LOCAL_TOOL_NAMES,
    MANAGER_TOOL_NAMES,
    coerce_args,
    is_manager,
    required_args,
    schemas_for_role,
)
from . import browser as browser_tools
# NextcloudBrowser is imported for SESSION LIFECYCLE only - the shared
# authenticated page the calendar MCP server binds to. Semantic calendar
# work leaves this module over MCP, never by calling it directly.
from ncal.browser import NextcloudBrowser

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


# Tools served by the calendar system - they need a live Nextcloud session
# before the call, which the agent (not the server) is responsible for.
_CALENDAR_TOOLS = {"list_events", "create_event", "delete_event"}

LEAVE_STATUSES = ("pending", "approved", "rejected", "cancelled")
# Not a stored status but a real question: the requests that still stand. The
# browser tool resolves it; the loop only has to stop calling it invalid.
LEAVE_STATUS_FILTERS = ("active",) + LEAVE_STATUSES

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
    if text.lower() in LEAVE_STATUS_FILTERS:
        return text.lower(), None
    return None, (
        f"'{raw}' is not a leave status. Use one of {', '.join(LEAVE_STATUS_FILTERS)}, or omit "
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


def _event_signature(
    title: str,
    date_str: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    description: Optional[str] = None,
    end_date: Optional[str] = None,
    all_day: bool = False,
) -> tuple:
    """Identity of a calendar event for the confirmation ledger (BUG-018).

    Deliberately covers every field the human is shown in the confirmation
    question and nothing else: that equivalence is what makes suppressing a
    second confirmation safe. Change any of them and the signature changes,
    so the human is asked afresh about the thing that actually differs.

    `all_day` is in here for the same reason the times are: "off all day" and
    "off 09:00-10:00" are different things to approve, and without the flag an
    all-day event would share a signature with a timed one whose times both
    happened to be blank.
    """
    return (
        title.strip(),
        date_str,
        end_date or date_str,
        start_time or "",
        end_time or "",
        (description or "").strip(),
        bool(all_day),
    )


# The calendar event that mirrors an approved leave request. Kept here, next
# to the signature it feeds, because the title is the one string that has to
# match across three places: what the confirmation promises, what is written
# to the calendar, and what the ledger reports afterwards.
def _leave_event_title(reason: str, half_day: bool = False) -> str:
    """"Leave: <the user's own reason>", plus a half-day marker when the
    day is not actually fully blocked.

    The marker is not decoration. The event occupies the whole day either
    way - Nextcloud has no half-day - so without it the calendar would assert
    something the leave record does not: that the person is away all day.
    """
    title = f"Leave: {str(reason).strip()}"
    return f"{title} (half day)" if half_day else title


def _calendar_note(calendar: Dict[str, Any]) -> str:
    """What to tell the model about the calendar half of an applied leave.

    Three outcomes, and collapsing any two of them misleads: a write that
    landed, one that provably did not, and one whose fate is unknown because
    the editor did not close after Save. Telling the model the third "was not
    created" would send it to create a duplicate the user can never see us
    make (BUG-018), so that case is sent to verify instead.
    """
    if calendar.get("ok"):
        # declined / nothing_to_remove / already_present all carry their own
        # sentence and are not failures - the message says what happened.
        return str(calendar.get("message") or "The calendar entry was updated.")

    detail = calendar.get("error") or calendar.get("message") or "unknown reason"
    if calendar.get("may_have_been_created"):
        return (
            f"{detail} The leave itself went through. The calendar event may or may "
            "not exist - call list_events for those dates to find out, tell the user "
            "what you found, and do NOT call create_event."
        )
    return (
        f"{detail} Say this to the user plainly: the leave went through and the "
        "calendar entry did not. Do NOT call create_event yourself to fix it unless "
        "the user asks you to."
    )


def _event_when(
    date_str: str,
    end_date: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> str:
    """The "when" clause of a calendar event, in one place.

    It reads back to the user in a confirmation and again in the refusal to
    create a duplicate, and those two have to describe the same event in the
    same words or the refusal looks like it is about something else.
    """
    span = date_str if not end_date or end_date == date_str else f"{date_str} to {end_date}"
    if not (start_time and end_time):
        return f"{span} (all day)"
    if span == date_str:
        return f"{span} from {start_time} to {end_time}"
    return f"{span}, {start_time} to {end_time}"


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
        mcp_client: Optional["McpToolClient"] = None,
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
        # The agent's only route to system capabilities. `page`/`ncal`
        # below remain for SESSION LIFECYCLE only - launching, the human
        # sign-in handshake and the shared authenticated context that the
        # MCP servers bind to. Neither is used to execute semantic tools.
        self.mcp = mcp_client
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
        # checked lazily, right before every Calendar tool use.  It also
        # restores Calendar when a preceding LMS tool moved the shared page.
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
        # How many times each event has failed BEFORE the write. "Retry is
        # safe" and "retry is worth it" are different claims, and only the
        # first was being made: a create_event that cannot find its button
        # fails identically every time, and a model told it may retry did so
        # four times at 32s each (trace 4acd1d16c8fd).
        self._event_failures: Dict[tuple, int] = {}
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

    async def run(
        self,
        task: str,
        history: Optional[list] = None,
        prior_user_texts: Optional[list] = None,
    ) -> str:
        """Run one task to completion and return the text shown to the user.

        `history` is what the human and the agent already said to each other on
        this connection - one user message and one answer per previous task,
        not the full transcript of each. A follow-up like "now add it to my
        calendar" is meaningless without it, and this agent was rebuilding the
        message list from scratch every task, so the model had no idea what
        "it" was and asked for every detail again.

        A digest rather than a replay, for two reasons. Tool results are the
        bulk of a transcript and the least reusable part of it - the answer
        already carries the request id and the dates. And an assistant message
        holding tool_calls is only valid alongside the tool messages that
        answer it, so trimming a replayed transcript to fit a budget risks
        sending the provider a broken pair; whole (user, answer) couples cannot
        break that way.

        `prior_user_texts` carries every word the human has actually typed on
        this connection, which is separate from the digest because the
        grounding gate (BUG-015) needs their literal wording. A reason given
        one task ago is still the user's own words, and rejecting it as
        invented is exactly the "it asks me everything again" complaint.
        """
        system_prompt = prompt_mod.build_system_prompt(date.today(), self.user_name, self.user_role)
        # An employee is never shown the manager tools at all (the dispatch
        # gate refuses them regardless - this only keeps them out of sight).
        # Source of truth: whatever the connected MCP servers advertised at
        # start-up, converted to OpenAI schemas, plus the agent-local tools.
        # Nothing here is hand-maintained, so a tool cannot be offered to the
        # model unless a server really implements it.
        discovered = self.mcp.openai_schemas() if self.mcp else []
        # Two sets, deliberately. `tool_schemas` is what the model is OFFERED,
        # with manager tools withheld from an employee. `known_schemas` is
        # everything that exists, and is what argument validation runs against
        # - so a manager tool called by an employee is recognised and refused
        # with a reason (GR-15), instead of being reported as a tool that does
        # not exist, which tells the user nothing and invites a retry.
        known_schemas = schemas_for_role("manager", discovered)
        tool_schemas = schemas_for_role(self.user_role, discovered)
        # The system prompt is rebuilt every task rather than carried: it holds
        # today's date anchors, and a conversation that crosses midnight must
        # not keep yesterday's.
        messages: list[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *(history or []),
            {"role": "user", "content": task},
        ]

        retry_counts: Dict[str, int] = {}
        step = 0
        screenshot_seq = 0
        # Tracks the last successful check for diagnostics only.  Readiness is
        # still re-checked before every Calendar tool because this shared page
        # may have moved back to the LMS since the previous tool.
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
        self.user_texts = [*(prior_user_texts or []), task]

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
                                "You must respond with a tool call, not plain text. If what you "
                                "just wrote IS the answer, call finish and put that same text in "
                                "the summary - do not replace it with a question, and do not "
                                "shorten it. If you were asking me something, call ask_user with "
                                "that question so I can reply without losing this conversation."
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

            # BUG-036: repair the model's argument TYPES before anything reads
            # them. `known_schemas` rather than `tool_schemas` for the same
            # reason validation uses it - a tool this user may not call is
            # still a tool whose declared types we know. Done here, once, so
            # every gate below and the MCP server downstream agree on the
            # value; done later or per-call-site, they would not.
            args = coerce_args(name, args, known_schemas)

            error = _validate_call(name, args, known_schemas)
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
            "create_event", "delete_event",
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
                # The calendar half of the same approved act. Folded into this
                # one line when it worked, so the ordinary case still reads as
                # a single mutation and the ledger footer stays hidden
                # (BUG-008); given a line of its own when it did not, because
                # then there IS a discrepancy for the user to see - the leave
                # is filed and their calendar does not show it.
                calendar = result.get("calendar") or {}
                if (calendar.get("declined") or calendar.get("nothing_to_remove")
                        or calendar.get("unclear")):
                    # Nothing happened on the calendar and nothing was meant
                    # to. A ledger of verified actions should not carry a line
                    # about an action nobody took.
                    pass
                elif calendar.get("ok"):
                    line += f" Calendar: {calendar.get('message')}"
                elif calendar:
                    self.mutation_log.append(line)
                    # "may or may not" is not hedging - it is the only honest
                    # reading of a Save whose editor never closed, and the
                    # ledger's whole value is that it does not overstate.
                    outcome = (
                        "may or may not have been created"
                        if calendar.get("may_have_been_created")
                        else "was NOT created"
                    )
                    line = (
                        f"Calendar event for that leave {outcome}: "
                        f"{calendar.get('error') or calendar.get('message') or 'unknown reason'}"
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
        elif name in ("create_event", "delete_event"):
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
                calendar = result.get("calendar") or {}
                if (calendar.get("declined") or calendar.get("nothing_to_remove")
                        or calendar.get("unclear")):
                    pass
                elif calendar.get("ok"):
                    line += f" Calendar: {calendar.get('message')}"
                elif calendar:
                    self.mutation_log.append(line)
                    line = (
                        "Calendar entry for that leave was NOT removed: "
                        f"{calendar.get('error') or calendar.get('message') or 'unknown reason'}"
                    )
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

    async def _ncal_session_live(self) -> bool:
        """Is the shared browser on a usable Calendar session right now?

        The two cheap halves of `_ensure_ncal_authenticated`, split out
        because one caller needs them without the third: the human sign-in
        wait. Blocking a conversation for three minutes is the right trade
        when the calendar IS the task, and the wrong one when the leave has
        already been filed and the calendar is a follow-on - there the honest
        move is to say the event was not added and let the user act on it.
        """
        if await self.ncal.is_signed_in_probe():
            self._ncal_authed = True
            return True
        # This is a browser navigation, not an API auth check.  With a valid
        # session it takes a dashboard/LMS page straight to Calendar.  With an
        # expired session Nextcloud may redirect to login itself.
        if await self.ncal.is_signed_in():
            self._ncal_authed = True
            return True
        return False

    async def _calendar_session_ready(self) -> bool:
        """Can the calendar be written to right now? Never raises, never waits.

        Asked twice per leave application, deliberately. Once before the
        confirmation, so the question can only promise what it can deliver
        (BUG-013), and again at the write itself - because the human may have
        signed in during the pause, which is exactly what a confirmation that
        found no session asks them to do.
        """
        try:
            return await self._ncal_session_live()
        except Exception:
            # A broken browser is not a signed-out one, but for the purpose of
            # "dare I promise this?" they are the same answer. The write path
            # keeps the distinction, because there it changes what to tell the
            # user afterwards.
            return False

    async def _ensure_calendar_for_leave(self) -> Optional[str]:
        """Get a Nextcloud session for the leave's calendar event, asking the
        human to sign in if there isn't one.

        The same handshake every calendar tool goes through - it navigates the
        shared window to Nextcloud's login, emits AWAITING_AUTH so the console
        shows it, and polls until the human is in. The leave path used to skip
        it and merely report "not signed in", so a task that said "apply for
        leave AND create an event in calendar" got the LMS login and never the
        calendar one (trace 329ca15b896d).

        Called before the confirmation and before any write, which is the only
        moment when signing in still changes the outcome. Blocking is therefore
        free here in a way it is not after the leave is filed - nothing is
        pending, and the wait is the user's own decision to make.

        Waits 45s rather than the 180s a calendar task gets
        (`LEAVE_CALENDAR_AUTH_TIMEOUT_SECONDS`). The asymmetry is deliberate:
        there, the login is the task and there is nothing to do without it;
        here the leave proceeds either way, so a user who does not want the
        calendar entry should not be held for three minutes to say so.

        Returns None when the calendar is usable, otherwise the reason it is
        not - phrased for a person, because it is read back to them. A blanket
        boolean made a dead browser and a declined login indistinguishable, and
        both then reported "not signed in to Nextcloud", which is a guess
        dressed as a fact in one of the two cases.

        Never raises. A timeout or a broken browser is not a reason to lose a
        leave that is already filed; it only means the calendar half did not
        happen and has to be reported as such.

        Anything that is NOT a timeout is still swallowed - the leave must
        survive it - but it is emitted first. A blanket silent catch here made
        a broken handshake indistinguishable from a user who simply did not
        sign in, and both render to the user as "not signed in to Nextcloud";
        the run would degrade forever with nothing in the trace to show for it.
        Confirmed by a stale test stub whose signature no longer matched: the
        TypeError vanished and the flow looked like an ordinary declined login.
        """
        try:
            await self._ensure_ncal_authenticated(
                timeout_seconds=int(os.getenv("LEAVE_CALENDAR_AUTH_TIMEOUT_SECONDS", "45"))
            )
            return None
        except TimeoutError:
            # The expected outcome: they were asked and did not sign in.
            return "you are not signed in to Nextcloud"
        except Exception as exc:
            await self.emitter.emit(
                ERROR,
                {
                    "message": (
                        f"The Nextcloud sign-in step failed unexpectedly "
                        f"({type(exc).__name__}: {exc}). The leave itself is unaffected; "
                        "its calendar entry will not be created."
                    )
                },
            )
            return f"the calendar could not be reached ({type(exc).__name__}: {exc})"

    async def _ensure_ncal_authenticated(self, timeout_seconds: Optional[int] = None) -> None:
        """Put the shared browser on a verified Calendar page before a tool.

        Authentication and location are separate facts in a shared browser.
        A valid Nextcloud session may currently be showing Files, Dashboard,
        or the LMS; conversely, an LMS session says nothing about whether the
        Nextcloud session has expired.  Therefore every Calendar tool reaches
        this method.  It does nothing when the visible Calendar grid is
        already present, otherwise it navigates to Calendar and verifies the
        grid before allowing the MCP call to continue.

        If sign-in is required, the login URL retains Calendar as its return
        destination.  Some Nextcloud configurations still land on Dashboard
        or Files after login, so the polling loop notices that completed
        transition and performs one final UI navigation to Calendar.

        `timeout_seconds` overrides the default wait.  How long to hold a
        conversation open for a login is not a property of the login but of
        what is waiting on it: a calendar task cannot proceed without one, so
        it waits the full time, while a leave application only loses its
        calendar entry, so it gives up sooner rather than making the user
        stare at a login they may not want.
        """
        if await self._ncal_session_live():
            return

        if timeout_seconds is None:
            timeout_seconds = int(os.getenv("AUTH_TIMEOUT_SECONDS", "180"))

        await self.ncal.open_login()
        await self.emitter.emit(
            AWAITING_AUTH,
            {
                "message": (
                    "Waiting for you to sign in to Nextcloud in the browser window "
                    "that just opened…"
                ),
                "timeout_seconds": timeout_seconds,
            },
        )
        if await self.ncal.wait_until_signed_in(timeout_seconds):
            await self.emitter.emit(AUTH_OK, {"system": "Nextcloud Calendar"})
            self._ncal_authed = True
            return

        raise TimeoutError(f"No successful Nextcloud sign-in detected within {timeout_seconds}s.")

    # Tools that need a gate before the MCP call. Everything absent from this
    # map is forwarded to the MCP client untouched - which is the point: a new
    # read-only capability on any server becomes callable with no change here.
    GATED_TOOLS = {
        "apply_leave": "_apply_leave_with_gates",
        "cancel_leave": "_cancel_leave_with_gate",
        "create_event": "_create_event_with_gate",
        "delete_event": "_delete_event_with_gate",
        "approve_leave": "_approve_with_gate",
        "reject_leave": "_reject_with_gate",
    }

    async def _dispatch(self, name: str, args: Dict[str, Any], screenshot_seq: int) -> Dict[str, Any]:
        """Route one tool call.

        Three kinds of tool, in order:

        1. **Agent-local control** - ask_user and screenshot. No external
           system is involved; no MCP server could answer them.
        2. **Gated** - anything that mutates, or that needs a role check. The
           gate runs here, in the agent, and only then calls MCP. Consent is a
           property of a conversation with a human, so it must not live in a
           server that has no human to ask.
        3. **Everything else** - forwarded straight to the MCP client, routed
           by the name the servers advertised at discovery.
        """
        if name == "ask_user":
            answer = await self._ask(args["question"])
            return {"ok": True, "answer": answer}

        if name == "screenshot":
            # Agent-local on purpose: this writes into *this run's* trace
            # directory and emits a trace event. It is an observability
            # artifact of the agent, not a capability of either system.
            path = self.screenshots_dir / f"{screenshot_seq:03d}.png"
            self.screenshots_dir.mkdir(parents=True, exist_ok=True)
            result = await browser_tools.screenshot(self.page, str(path))
            url = f"/traces/{self.emitter.run_id}/screenshots/{screenshot_seq:03d}.png"
            await self.emitter.emit(SCREENSHOT, {"path": str(path), "url": url})
            return result

        if name in MANAGER_TOOL_NAMES and not is_manager(self.user_role):
            # Enforcement, not decoration. Role filtering of the advertised
            # schema list is a hint to the model; this is the check that binds.
            return {
                "ok": False,
                "error": (
                    f"'{name}' is only available to managers, and you are signed in as "
                    f"{self.user_name} ({self.user_role}). Tell the user you cannot "
                    "approve or reject leave from this account, and finish."
                ),
            }

        gate = self.GATED_TOOLS.get(name)
        if gate:
            if name in _CALENDAR_TOOLS:
                await self._ensure_ncal_authenticated()
            return await getattr(self, gate)(args)

        # Ungated pass-through. Calendar reads still need a live session.
        if name in _CALENDAR_TOOLS:
            await self._ensure_ncal_authenticated()
        if name == "read_leave_requests":
            # Null-ish spellings mean "no filter", not a status called "None"
            # (BUG-026). Normalised here rather than in the server so every
            # caller of that tool - agent or otherwise - is not silently
            # handed an empty list it would report as fact.
            status, error = _normalize_status_filter(args.get("status"))
            if error:
                return {"ok": False, "error": error}
            args = {**args, "status": status}
        if name == "list_events":
            raw = args.get("range")
            args = {
                **args,
                "range": None if raw is None or str(raw).strip().lower() in _NULLISH_FILTERS else str(raw),
            }
        return await self.call_mcp(name, args)

    async def call_mcp(self, tool: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """The agent's single exit to its capabilities.

        Every system tool leaves the orchestration layer through here and
        travels the MCP protocol - `call_tool` on a real ClientSession - to a
        server that owns the browser work. Arguments carrying None are dropped
        so a server's own defaults apply rather than being overridden by an
        explicit null the model emitted for a field it had nothing to say about.
        """
        if self.mcp is None:
            return {
                "ok": False,
                "error": (
                    f"No MCP client is connected, so '{tool}' cannot be called. "
                    "This agent reaches every system tool over MCP."
                ),
            }
        payload = {k: v for k, v in arguments.items() if v is not None}
        return await self.mcp.call_tool(tool, payload)

    async def _mcp_list(self, tool: str, arguments: Dict[str, Any], key: str) -> tuple:
        """Read a list through MCP, returning (items, failure).

        `failure` is None on success. Unwrapping with `.get(key, [])` alone is
        unsafe: a tool that failed carries no list, so an error would read as
        "there is nothing there" - and every caller below turns that into a
        confident statement to the user ("no event matching X", "you have no
        cancellable leave"). A failure must stay a failure. Same class of
        mistake as BUG-025 and BUG-026, reintroduced here by the protocol
        boundary, which is exactly where it would be easiest to miss.
        """
        result = await self.call_mcp(tool, arguments)
        if result.get("ok") is False:
            return [], {
                "ok": False,
                "error": result.get("error") or result.get("message") or f"{tool} failed",
                "message": (
                    f"Could not read {tool} - this is a failure, not an empty result. "
                    "Tell the user what went wrong rather than reporting that nothing "
                    "was found."
                ),
            }
        return result.get(key) or [], None

    async def _approve_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return await self._decide_leave_with_gate(args, approve=True)

    async def _reject_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return await self._decide_leave_with_gate(args, approve=False)

    async def _cancel_leave_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Confirm a discovered MCP cancellation tool against live LMS data.

        The agent does not define or enrich the tool contract: `request_id`
        comes from the LMS MCP server's discovered schema. This method is only
        a guardrail. It reads the real record through MCP so the confirmation
        describes what will be changed, then calls the same MCP tool after a
        clear yes.
        """
        request_id = args["request_id"]

        rows, failure = await self._mcp_list("read_leave_requests", {}, "requests")
        if failure:
            return failure
        cancellable = [
            r for r in rows if (r.get("status") or "").strip().lower() in ("pending", "approved")
        ]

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
            cancelled = await self.call_mcp("cancel_leave", {"request_id": request_id})
            if cancelled.get("ok"):
                # The day is no longer taken, so the calendar should stop
                # saying it is. Asked rather than assumed, and symmetric with
                # what applying a leave offers.
                calendar = await self._offer_calendar_release(match)
                cancelled = dict(cancelled)
                cancelled["calendar"] = calendar
                cancelled["message"] = (
                    f"{str(cancelled.get('message') or '').strip()} "
                    f"{_calendar_note(calendar)}"
                ).strip()
            return cancelled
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

        result = await self.call_mcp("delete_event", {"title": title, "date": date_str})

        # A deleted event may legitimately be created again in the same run,
        # so it must not stay in the ledger as "already created".
        if result.get("ok"):
            self._events_created = {
                sig for sig in self._events_created if not (sig[0] == title and sig[1] == date_str)
            }
        return result

    async def _run_create_event(
        self,
        sig: tuple,
        *,
        title: str,
        date: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        description: Optional[str] = None,
        end_date: Optional[str] = None,
        all_day: bool = False,
    ) -> Dict[str, Any]:
        """Execute a create_event whose confirmation is already settled, and
        keep the ledger honest about what the browser actually did.

        The three outcomes are deliberately not collapsed: whether a retry is
        safe depends entirely on which side of the Save click the failure
        landed on, and only ncal.browser knows that.
        """
        result = await self.call_mcp(
            "create_event",
            {
                "title": title, "date": date, "start_time": start_time,
                "end_time": end_time, "description": description,
                "end_date": end_date, "all_day": all_day,
            },
        )

        if not result.get("ok"):
            # Which side of the Save click did this fail on? The server tells
            # us in the payload, because an exception type cannot cross a
            # protocol boundary - and getting this wrong in either direction is
            # costly: re-asking the human for a retry that is free (BUG-018),
            # or silently retrying a write that may already have landed and
            # duplicating the event.
            if result.get("may_have_been_created"):
                self._event_preconfirmed.discard(sig)
                return {
                    **result,
                    "message": (
                        "This may or may not have been created. Do NOT call create_event again. "
                        "Call list_events for that date to check what is actually on the calendar, "
                        "then tell the user what you found."
                    ),
                }
            self._event_preconfirmed.add(sig)
            self._event_failures[sig] = self._event_failures.get(sig, 0) + 1
            if self._event_failures[sig] >= 2:
                # Twice with the same details is not bad luck, it is a
                # deterministic failure, and each further attempt costs the
                # user another timeout to learn nothing.
                return {
                    **result,
                    "give_up": True,
                    "message": (
                        f"This has now failed {self._event_failures[sig]} times with the same "
                        "details and the same error, so it is not a transient glitch. Do NOT "
                        "call create_event again. Tell the user plainly that the calendar "
                        "entry could not be created, quote the error above, and finish."
                    ),
                }
            return {
                **result,
                "message": (
                    "Nothing was created - this failed before anything was written. You may "
                    "call create_event again ONCE with the SAME details to retry; the user's "
                    "confirmation still stands, so they will not be asked again. If it fails "
                    "again, stop and tell the user."
                ),
            }

        if result.get("ok"):
            self._events_created.add(sig)
            self._event_preconfirmed.discard(sig)
            self._event_failures.pop(sig, None)
        return result

    async def _create_event_with_gate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Create a calendar event through three gates: completeness,
        grounding, confirmation - the same shape as _cancel_leave_with_gate,
        not _apply_leave_with_gates' full five stages, because there is no
        dry-run/pre-flight endpoint for calendar the way validate_leave
        exists for the LMS.
        """
        all_day = bool(args.get("all_day"))
        # An all-day event has no times to be missing, so requiring them would
        # send the model off to ask_user for something it must not supply -
        # ncal.browser rejects times and all_day together outright.
        required = ("title", "date") if all_day else ("title", "date", "start_time", "end_time")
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

        date_str = args["date"]
        start_time = None if all_day else args["start_time"]
        end_time = None if all_day else args["end_time"]
        end_date = args.get("end_date") or None
        sig = _event_signature(
            title, date_str, start_time, end_time, description, end_date, all_day=all_day
        )

        # Already created this exact event in this run - refuse rather than
        # silently make a second one. Each Save issues a fresh event UUID, so
        # a duplicate here is invisible to the model and permanent for the
        # user (BUG-018).
        if sig in self._events_created:
            return {
                "ok": False,
                "already_created": True,
                "message": (
                    f'The event "{title}" on {_event_when(date_str, end_date, start_time, end_time)} '
                    "was already created earlier in this task. Nothing further was done - do not create it "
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
                end_date=end_date,
                all_day=all_day,
            )

        desc_text = f' — "{description}"' if description else ""
        question = (
            f'You\'re about to create the calendar event "{title}" on '
            f"{_event_when(date_str, end_date, start_time, end_time)}{desc_text}. Confirm? (yes/no)"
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
                end_date=end_date,
                all_day=all_day,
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

    async def _offer_calendar_block(
        self,
        *,
        leave_type: str,
        start_str: str,
        end_str: str,
        half_day: bool,
        reason: str,
        request_id: Any = None,
    ) -> Dict[str, Any]:
        """Offer to block the day out, and do it only if the human says yes.

        The calendar write is its own decision, asked once the leave is
        actually filed. An earlier version folded it into the leave's own
        confirmation - one yes for both - which read well but coupled two
        writes to two different systems to a single answer, and made the
        question promise something that could then fail (BUG-037).

        Asking here costs nothing that matters. The calendar entry is not
        urgent and not irreversible-by-omission: a "no" leaves the leave
        exactly as filed, and the user can ask for the entry later. What it
        buys is that the question is asked at the moment it can be acted on,
        so it never promises a session it does not have.
        """
        title = _leave_event_title(reason, half_day)
        sig = _event_signature(
            title, start_str, None, None, None, end_str, all_day=True
        )

        # An identical event already went on in this run - a re-application
        # after a correction, say. Each Save mints a fresh UUID, so a second
        # write here is a permanent duplicate the model never sees (BUG-018).
        if sig in self._events_created:
            return {
                "ok": True,
                "already_present": True,
                "title": title,
                "message": f'"{title}" was already on the calendar from earlier in this task.',
            }

        verdict, reply = await self._confirm(
            f"That leave is applied. Shall I also block "
            f"{format_range(start_str, end_str)} out on your calendar as "
            f'"{title}"? (yes/no - or tell me the times if you would rather block '
            "only part of the day.)"
        )
        if verdict == "no":
            # Not a failure. The leave stands; the user simply did not want a
            # calendar entry, and saying so is the whole point of asking.
            return {
                "ok": True,
                "declined": True,
                "title": title,
                "user_reply": reply,
                "message": (
                    f'No calendar entry was created - the user answered "{reply}". The leave '
                    "itself is filed and unaffected. Do not create it anyway; if they change "
                    "their mind they will ask."
                ),
            }
        if verdict != "yes":
            # BUG-006, in a new place. "yes but from 9 am to 1 pm" is a yes with
            # a correction attached, and reading it as a no threw away both
            # halves: the user got no entry at all and was told they had
            # declined one (trace 223200e8de09). Even "yes please" classifies
            # as unclear. So the reply goes to the model verbatim, exactly as
            # apply_leave and cancel_leave have done since BUG-006, instead of
            # this code guessing which way they meant it.
            return {
                "ok": True,
                "unclear": True,
                "title": title,
                "user_reply": reply,
                "message": (
                    f"No calendar entry has been created yet - the user did not give a plain "
                    f'yes or no, they replied: "{reply}". The leave itself is filed and '
                    "unaffected, so nothing is at stake here. Read their reply: if they want "
                    "the entry but with different times or a different title, call "
                    f'create_event with exactly what they asked for (title "{title}" on '
                    f"{start_str}, all_day=true for the whole day, or start_time and end_time "
                    "in 24-hour HH:MM for part of it). If they were declining, leave it alone. "
                    "If you genuinely cannot tell, call ask_user."
                ),
            }

        blocked = await self._ensure_calendar_for_leave()
        if blocked:
            return {
                "ok": False,
                "auth_required": "signed in" in blocked,
                "title": title,
                "error": (
                    f"The leave is filed, but the calendar entry was not created because "
                    f"{blocked}."
                ),
            }

        result = await self._run_create_event(
            sig,
            title=title,
            date=start_str,
            end_date=end_str,
            description=f"{leave_type} leave"
            + (f", request #{request_id}" if request_id else ""),
            all_day=True,
        )
        return {**result, "title": title}

    async def _offer_calendar_release(self, match: Dict[str, Any]) -> Dict[str, Any]:
        """Offer to take a cancelled leave's day back off the calendar.

        The mirror of `_offer_calendar_block`, and the half that was missing:
        applying leave put a day on the calendar and cancelling it left the day
        there, so the calendar went on saying the person was away on a day they
        were working. Nothing in the chat said so either, which is the failure
        this codebase treats as worst.

        The event is looked up before the question is asked, so the user is
        only ever asked about something that is really there, and is told its
        exact title rather than being asked to trust that the right one will be
        picked.
        """
        reason = (match.get("reason") or "").strip()
        start, end = match["start_date"], match["end_date"]
        # Both spellings, because whether the leave was a half day is not
        # reliably recoverable from a rendered row - and an exact title is what
        # delete_event requires, deliberately (BUG-023).
        candidates = {
            _leave_event_title(reason, False),
            _leave_event_title(reason, True),
        }

        found: Optional[str] = None
        could_look = await self._calendar_session_ready()
        if could_look:
            listing = await self.call_mcp("list_events", {"date": start})
            if listing.get("ok"):
                found = next(
                    (
                        e.get("title")
                        for e in listing.get("events", [])
                        if e.get("title") in candidates
                    ),
                    None,
                )
                if found is None:
                    # Nothing to remove, so nothing to ask about.
                    return {
                        "ok": True,
                        "nothing_to_remove": True,
                        "message": (
                            "That leave had no calendar entry, so there was nothing to remove."
                        ),
                    }

        label = f'"{found}"' if found else "the calendar entry for that leave"
        verdict, reply = await self._confirm(
            f"That leave is cancelled. Shall I also remove {label} from your calendar on "
            f"{format_range(start, end)}? It goes to your calendar's trash, so it can be "
            "restored there. (yes/no)"
        )
        if verdict == "no":
            return {
                "ok": True,
                "declined": True,
                "user_reply": reply,
                "message": (
                    f'The calendar entry was left in place - the user answered "{reply}". '
                    "The cancellation itself stands."
                ),
            }
        if verdict != "yes":
            # Same as the apply side: an unclear answer is information, not a
            # refusal, and this code must not decide which (BUG-006).
            return {
                "ok": True,
                "unclear": True,
                "user_reply": reply,
                "message": (
                    f"The calendar entry has NOT been removed - the user did not give a plain "
                    f'yes or no, they replied: "{reply}". The cancellation itself stands. Read '
                    "their reply: if they want the entry gone, call delete_event with title "
                    f'"{found}" and date {start}. If they want it kept, leave it alone. If you '
                    "genuinely cannot tell, call ask_user."
                ),
            }

        blocked = await self._ensure_calendar_for_leave()
        if blocked:
            return {
                "ok": False,
                "auth_required": "signed in" in blocked,
                "error": (
                    f"The leave is cancelled, but its calendar entry could not be removed "
                    f"because {blocked}."
                ),
            }

        if found is None:
            # We could not see the calendar before asking; now we can.
            listing = await self.call_mcp("list_events", {"date": start})
            found = next(
                (
                    e.get("title")
                    for e in listing.get("events", [])
                    if e.get("title") in candidates
                ),
                None,
            )
            if found is None:
                return {
                    "ok": True,
                    "nothing_to_remove": True,
                    "message": (
                        "That leave had no calendar entry, so there was nothing to remove."
                    ),
                }

        result = await self.call_mcp("delete_event", {"title": found, "date": start})
        if result.get("ok"):
            # The ledger must stop claiming this run created it, or a later
            # create_event for the same day would be refused as a duplicate.
            self._events_created = {
                sig for sig in self._events_created
                if not (sig[0] == found and sig[1] == start)
            }
        return {**result, "title": found}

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
        preflight = await self.call_mcp(
            "validate_leave",
            {
                "leave_type": leave_type, "start": start_str, "end": end_str,
                "half_day": half_day, "reason": reason,
            },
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
        # This confirmation is about the leave and nothing else. The calendar
        # entry is a separate decision, asked after the leave is really filed
        # (_offer_calendar_block) - so this question cannot promise a write to
        # another system that might then fail (BUG-037).
        question = await self._build_apply_confirmation(
            leave_type, start_str, end_str, half_day, reason, preflight.get("days")
        )
        verdict, reply = await self._confirm(question)
        if verdict == "yes":
            submitted = await self.call_mcp(
                "apply_leave",
                {
                    "leave_type": leave_type, "start": start_str, "end": end_str,
                    "half_day": half_day, "reason": reason,
                },
            )
            if submitted.get("ok"):
                # The leave is filed. Now, and only now, ask about the day on
                # the calendar - on the success path only, so a rejected or
                # failed application never leads to a calendar question at all.
                calendar = await self._offer_calendar_block(
                    leave_type=leave_type,
                    start_str=start_str,
                    end_str=end_str,
                    half_day=half_day,
                    reason=reason,
                    request_id=submitted.get("request_id"),
                )
                submitted = dict(submitted)
                submitted["calendar"] = calendar
                submitted["message"] = (
                    f"{str(submitted.get('message') or '').strip()} "
                    f"{_calendar_note(calendar)}"
                ).strip()
                return submitted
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
        # Explicitly pending: a decision can only be made on a request awaiting
        # one, so the existence check must not be satisfied by a settled row.
        queue, failure = await self._mcp_list(
            "read_team_leave_requests", {"status": "pending"}, "approvals"
        )
        if failure:
            return failure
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
            # Two distinct MCP tools, not decide_leave(approve=bool): the
            # tool name carries the intent, and a flipped boolean here lands
            # on a third party's record.
            return await self.call_mcp(
                "approve_leave" if approve else "reject_leave",
                {"request_id": request_id, "note": note},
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
        # "6 " alone rendered as "Annual Leave, 6 on Wednesday, 23 to ...".
        # This sentence is the only description of what a manager is about to
        # do to someone else's record, so a dropped noun is not cosmetic.
        days_text = f"{days} day{'' if str(days) == '1' else 's'} " if days else ""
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
        self, leave_type: str, start_str: str, end_str: str,
        half_day: bool, reason: Optional[str], days: Optional[float] = None,
    ) -> str:
        """Build the confirmation question, including the real working-day
        count - weekends and public holidays excluded.

        `days` comes from the pre-flight `validate_leave` result, i.e. from the
        LMS itself by way of an MCP tool. It used to be recomputed here by
        importing `lms.app.leave_service.calculate_working_days`, which reached
        past the browser into the other system's domain layer: the agent would
        have been wrong the moment the LMS changed its own rule, and the import
        could not exist at all against a system we do not own. Asking the
        system what it thinks is both correct and the only thing that
        generalises.
        """
        day_count_text = ""
        if days is not None:
            day_word = "day" if days == 1 else "days"
            day_count_text = f"{days:g} working {day_word} of "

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


def _validate_call(
    name: Optional[str], args: Optional[Dict[str, Any]], schemas: Optional[list] = None
) -> Optional[str]:
    """Check a proposed call against the tools actually on offer this run.

    `schemas` is the live set - MCP-discovered plus agent-local - rather than a
    module-level constant, so the model can never be told a tool is unknown
    that a connected server really implements, nor the reverse.
    """
    known = {t["function"]["name"] for t in (schemas or [])} or set(AGENT_LOCAL_TOOL_NAMES)
    if name is None or name not in known:
        return f"'{name}' is not a known tool. Valid tools: {sorted(known)}"
    if args is None:
        return "Tool arguments were not valid JSON. Send a single valid JSON object."
    missing = [
        k for k in required_args(name, schemas) if k not in args or args[k] in (None, "")
    ]
    if missing:
        return f"Missing required argument(s) for '{name}': {missing}"
    return None


def _strip_to_openai_shape(msg: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only the fields the API expects when echoing the assistant turn back."""
    out = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return out
