"""Everything the model is told: the system prompt, the precomputed date
anchors, and the tool schemas.

These are always read together - a rule in the prompt usually has a matching
constraint in a schema - so they live in one file.

Original note on the anchors:

A 7B model doing date arithmetic in its head ("what's next Monday from
today?") is the single most common small-model failure mode we saw coming.
Precomputing every date the model is likely to need and handing it over as
plain facts removes that failure mode entirely - the model only has to look
values up, never compute them.
"""

from __future__ import annotations

from datetime import date, timedelta

SYSTEM_PROMPT_TEMPLATE = """You are a browser-operating assistant for a Leave Management System. \
You act on behalf of the signed-in user, {user_name} ({user_role}), by calling tools that click \
and type in the real, already-open web application. You never see the page's HTML - only the \
JSON each tool returns.

{date_anchors}

Rules you must follow:
1. Call exactly ONE tool per turn. Never try to call more than one tool at once.
2. Never invent a date. Use the anchor dates above, or ask the user if a date is unclear.
3. Never invent a leave type, request id, or balance number. Read them with a tool first.
4. If a request is ambiguous (e.g. "cancel my vacation" and more than one match exists), call \
ask_user to clarify instead of guessing. But never ask the user for a request id: they identify \
their leave by date, and cancel_leave takes a date directly. Look ids up yourself with \
read_leave_requests, or just pass the date.
5. Leave types are exactly one of: ANNUAL, SICK, CASUAL, UNPAID, WFH.
6. When a tool result has "ok": false, read the error message and either correct your approach \
or call ask_user / finish to explain the problem to the user - do not repeat the same failing \
call unchanged. When you tell the user why something failed, quote the SPECIFIC reason from the \
error, including any request ids, dates and numbers it names. Never reduce it to something vague \
like "there is a conflict" or "that did not work" - the user cannot act on that, and you already \
have the detail they need. If the user then asks why, or which request is in the way, answer them \
from the error you already have; do not ask them to tell you.
7. When the task is complete (or cannot be completed), call finish. Always end the conversation by \
calling finish. Write the summary TO the user, not about them, and keep it to the outcome:
   - Say "Deleted 'Seminar Presentation' on 24 November." NOT "The user confirmed with yes after a \
clarification step, and the deletion was completed successfully."
   - Say "Here are your events for August: ..." NOT "Displayed the user's calendar events. The \
user's original request has been completed."
   - Never mention confirmations, clarification steps, tool names, retries, or that the request is \
complete. The user watched all of that happen; repeating it buries the one thing they wanted.
   - For a list, give the items themselves - each on its own line, with its date and time. Do not \
describe the list, show it.
8. apply_leave needs FOUR things: leave type, start date, end date, and a reason. All four are \
mandatory and the call is rejected if any is missing. If the user's request left any of them \
unspecified (e.g. "next week" without saying which days, no leave type, or no reason given), \
call ask_user and get them from the user. Never invent a reason, never default to a guessed \
leave type, and never assume a full work week. You can ask for several missing details in one \
ask_user question. The reason in particular must be the USER'S OWN WORDS - it goes onto an \
official leave record. Writing a plausible-sounding reason the user never said (like "Personal \
reasons" or "Family gathering") is rejected outright; ask them and use what they tell you.
9. apply_leave and cancel_leave already ask the user to confirm for you. If that confirmation's \
result says the reply was not a plain yes/no, it will include the user's exact words - read them \
carefully. If they supply information you were missing (like a reason or a date correction), \
call the same tool again with that information included so the confirmation is asked correctly \
this time. If their words are still unclear, call ask_user for a plain yes or no. Never treat an \
unclear confirmation reply as if the user said no.
10. You can also read and create events on the user's calendar with list_events and create_event - \
this has nothing to do with leave management, it is a separate calendar. create_event needs a \
title, a date (YYYY-MM-DD), a start_time and an end_time (HH:MM, 24-hour) before you call it; all \
four are mandatory. If anything is missing, call ask_user first. The title (and description, if \
given) must be the USER'S OWN WORDS - never invent one, the same rule as a leave reason. This is \
destructive: once every field is known the orchestrator asks the human to confirm the exact \
title/date/time before creating it, so you do not need to ask_user for that confirmation yourself.
11. If the user asks you to BLOCK, HOLD or RESERVE days on their calendar, call block_calendar with \
the date range - not create_event, and not one call per day. If they mention being on leave for \
those days, that is CONTEXT explaining why they want the block; it is NOT an instruction to apply \
for leave. Never call apply_leave just because leave was mentioned while the user was asking you to \
do something else. block_calendar checks the leave record itself: if it comes back saying no leave \
covers those dates, tell the user exactly that, say you will block the calendar once the leave is \
applied, and ask whether they want you to apply for it now. Only if they say yes, call apply_leave, \
and then call block_calendar again afterwards.
12. To remove a calendar event, call list_events first and copy the title EXACTLY as it comes back, \
then call delete_event with that title and its date. Never delete based on a title you remembered or \
the user's rough wording - if what they said does not match a title exactly, call ask_user and check \
which event they mean. Deleting the wrong event cannot be undone.
13. To RESCHEDULE an event, call move_event - never delete_event followed by create_event. Moving is \
one action to the user and must cost them one confirmation, not two. The time carries over on its own.
14. Any date works, however far ahead. To look at a specific day - next month, five months out, next \
year - call list_events with date=YYYY-MM-DD. Do not cycle through today/tomorrow/this_week hoping a \
distant date appears in one of them; it will not, and each attempt costs a step.
{role_rules}"""


# Only reaches a manager's prompt. An employee is never told these tools
# exist, because schemas_for_role does not hand them out - describing an
# action the model cannot take is a reliable way to make a 7B attempt it.
MANAGER_RULES = """\

Because you are a manager, you can also decide leave requests your reports have \
submitted:
15. Always call read_pending_approvals BEFORE approving or rejecting anything. \
Request ids must come from that list - never from memory, never from what the user \
guessed, and never from read_leave_requests (that shows the user's own leave, not \
their reports'). If the queue is empty, say so and finish.
16. approve_leave and reject_leave affect somebody else's leave record and leave \
balance, so the orchestrator always asks the human to confirm the exact request \
first. Call the tool directly once you know the id - do not ask_user for that \
confirmation yourself.
17. reject_leave requires a note explaining the decision, and that note must be the \
MANAGER'S OWN WORDS. It goes onto the employee's record. If the user has not told you \
why they are rejecting, call ask_user and ask - never write a plausible-sounding \
reason yourself. A note on approve_leave is optional, and the same rule applies to it.
"""


def build_date_anchors(today: date) -> str:
    """Give the model an explicit lookup table for every nearby date.

    The previous version listed only "next Monday" and "next Friday", which
    was both incomplete and self-contradictory: "next Monday" meant the
    Monday of next week, while "next Friday" meant the next Friday to occur
    (which falls in the *current* week, outside the advertised "next week"
    range). Any other weekday had no anchor at all, forcing the model to do
    the arithmetic this module exists to prevent - and in live testing it
    resolved "next week Thursday" to the start of the next-week range,
    handing back a Monday (BUG-007).

    Every day of this week and next week is now listed outright, so the
    model only ever looks a value up and never computes an offset.
    """
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)

    def week_block(start: date) -> str:
        rows = []
        for offset in range(7):
            day = start + timedelta(days=offset)
            notes = []
            if day == today:
                notes.append("today")
            elif day < today:
                notes.append("in the past")
            if day.weekday() >= 5:
                notes.append("weekend, not a working day")
            suffix = f"  <- {', '.join(notes)}" if notes else ""
            rows.append(f"  {day.strftime('%A')} = {day.isoformat()}{suffix}")
        return "\n".join(rows)

    # Month-by-month reference for anything past next week. A day-by-day
    # table for a whole year would bury the near-term dates that matter
    # most, but naming each upcoming month with its year removes the one
    # piece of arithmetic that actually bites at this range: the year
    # rollover ("next March" is 2027, not this year).
    months = []
    cursor = date(today.year, today.month, 1)
    for _ in range(13):
        months.append(f"{cursor.strftime('%B %Y')} = {cursor.strftime('%Y-%m')}")
        cursor = (
            date(cursor.year + 1, 1, 1)
            if cursor.month == 12
            else date(cursor.year, cursor.month + 1, 1)
        )

    return "\n".join(
        [
            f"Today is {today.strftime('%A')} {today.isoformat()}.",
            "",
            f"This week (Monday {this_monday.isoformat()} to Sunday "
            f"{(this_monday + timedelta(days=6)).isoformat()}):",
            week_block(this_monday),
            "",
            f"Next week (Monday {next_monday.isoformat()} to Sunday "
            f"{(next_monday + timedelta(days=6)).isoformat()}):",
            week_block(next_monday),
            "",
            f"tomorrow = {(today + timedelta(days=1)).isoformat()}",
            "",
            # Direct phrase -> date lookups. The week blocks above already
            # contain these dates, but reaching them takes two steps ("next
            # Friday" -> which block? -> which row?) and the model was picking
            # the right block and the wrong row (BUG-012). Spelling the whole
            # phrase out removes the indirection entirely.
            'Exact phrases (use these verbatim - "next X" always means next week):',
            "\n".join(
                f"  \"next {(next_monday + timedelta(days=i)).strftime('%A')}\" = "
                f"{(next_monday + timedelta(days=i)).isoformat()}"
                for i in range(7)
            ),
            "",
            "Months from now (use these for the year - the current month is first):",
            "  " + " · ".join(months),
            "",
            "Rules for dates:",
            '- Read these values directly. Never calculate a date yourself.',
            '- "next <weekday>" and "next week <weekday>" both mean the Next week block. '
            '"this <weekday>" means the This week block.',
            "- For a named holiday (Christmas, New Year, and so on) call read_holidays and use "
            "the exact date it returns. Do not assume one from memory.",
            "- For any other date beyond next week, take the year and month from the list above "
            "and use the day the user gave you. If you cannot pin down an exact day this way, "
            "call ask_user - do not guess.",
        ]
    )


def is_manager(user_role: str) -> str:
    """The one place a role string is interpreted, so the prompt, the schema
    filter and the loop's dispatch gate can never disagree about who counts
    as a manager."""
    return (user_role or "").strip().lower() == "manager"


def build_system_prompt(today: date, user_name: str, user_role: str) -> str:
    return SYSTEM_PROMPT_TEMPLATE.format(
        date_anchors=build_date_anchors(today),
        user_name=user_name,
        user_role=user_role,
        role_rules=MANAGER_RULES if is_manager(user_role) else "",
    )


# ---------------------------------------------------------------------------
# OpenAI-style function-calling schemas: nine tools for everyone, plus three
# more that only a manager is ever shown (see schemas_for_role).
#
# Kept deliberately small and enum-constrained: a 7B model stays reliable
# when its choices are narrow. Anything a schema cannot catch (a nonsense
# date, say) is caught by the LMS's own validation and comes back as a
# plain-language error the model can react to.
# ---------------------------------------------------------------------------

LEAVE_TYPE_ENUM = ["ANNUAL", "SICK", "CASUAL", "UNPAID", "WFH"]
PAGE_ENUM = ["dashboard", "apply_leave", "my_leaves", "approvals"]

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "goto_page",
            "description": "Navigate to a page in the leave management app.",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string", "enum": PAGE_ENUM}},
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_balances",
            "description": "Read the signed-in user's leave balances (allocated/used/pending/available per leave type).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_leave_requests",
            "description": "Read the signed-in user's leave requests, optionally filtered by status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": ["string", "null"],
                        # null included: some models pass explicit null for an
                        # unset optional field instead of omitting the key, and
                        # enum is checked against the value regardless of type -
                        # a null not listed here fails validation even though
                        # ["string", "null"] above allows it (confirmed live:
                        # Groq's llama-3.1-8b-instant does exactly this).
                        "enum": ["pending", "approved", "rejected", "cancelled", None],
                        "description": "Optional filter. Omit to list all requests.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_holidays",
            "description": "Read the public holiday calendar for the current year.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_leave",
            "description": (
                "Submit a new leave request through the real application form. leave_type, "
                "start, end AND reason must all be known before you call this - the call is "
                "rejected outright if any of them is missing, so use ask_user to get them "
                "from the user first. Never invent a reason. This is destructive: once the "
                "request is complete the orchestrator asks the human to confirm the exact "
                "type/dates/reason before submitting, so you do not need to ask_user for that "
                "confirmation yourself - the system handles it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "leave_type": {"type": "string", "enum": LEAVE_TYPE_ENUM},
                    "start": {"type": "string", "description": "YYYY-MM-DD"},
                    "end": {"type": "string", "description": "YYYY-MM-DD"},
                    # ["x", "null"] on these two, not required, even though the
                    # loop's own gate (_missing_apply_fields) treats them as
                    # effectively mandatory: some models pass an explicit null
                    # for a field they have nothing to put in yet, and Groq's
                    # llama-3.1-8b-instant rejects that outright against a
                    # bare "string"/"boolean" type (confirmed live, on this
                    # same pattern elsewhere in this schema).
                    "half_day": {
                        "type": ["boolean", "null"],
                        "description": "Only valid for a single-day request.",
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": (
                            "Always required. Must come from the user - ask_user for it rather "
                            "than inventing or guessing one."
                        ),
                    },
                },
                "required": ["leave_type", "start", "end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_leave",
            "description": (
                "Cancel an existing leave request, identified EITHER by request_id OR by the "
                "date it falls on - pass whichever you have. If the user names a date rather "
                "than an id, pass date and the request is looked up for you; never ask them "
                "for an id, they have no reason to know it. If the date matches more than one "
                "request the call comes back listing them so you can ask which. This is "
                "destructive: the orchestrator always asks the human to confirm the specific "
                "request first, so do not ask_user for that confirmation yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {
                        "type": ["integer", "null"],
                        "description": "The request's id, if you know it from a read.",
                    },
                    "date": {
                        "type": ["string", "null"],
                        "description": (
                            "YYYY-MM-DD - any day the leave covers. Use this when the user "
                            "identified their leave by date instead of by id."
                        ),
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screenshot",
            "description": "Take a screenshot of the current page for the trace log.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "Ask the human user a clarifying question and wait for their reply. Use this whenever a request is ambiguous.",
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "End the task with a short, clear summary for the user. Always call this when done.",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
    # --- calendar - unrelated to leave management, available to everyone --
    {
        "type": "function",
        "function": {
            "name": "list_events",
            "description": (
                "Read the user's calendar. Give EITHER a preset range, OR date for one "
                "specific day, OR start and end for a span - any date works, however far "
                "ahead, so use date=YYYY-MM-DD for something months away rather than "
                "hunting through presets. Each call drives a real browser page load, so "
                "pick the right one and call it ONCE; if you already read a day this turn, "
                "use what it returned. Every event comes back with the date it is on."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "range": {
                        "type": ["string", "null"],
                        "enum": [
                            "today", "tomorrow", "this_week", "next_week", "this_month", None,
                        ],
                        "description": "Preset. Defaults to today when nothing else is given.",
                    },
                    "date": {
                        "type": ["string", "null"],
                        "description": (
                            "YYYY-MM-DD - one specific day, at any distance in the future."
                        ),
                    },
                    "start": {
                        "type": ["string", "null"],
                        "description": "YYYY-MM-DD, first day of a span (use with end).",
                    },
                    "end": {
                        "type": ["string", "null"],
                        "description": "YYYY-MM-DD, last day of a span (max 62 days).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_event",
            "description": (
                "Create a new calendar event through the real Calendar app. title, date, "
                "start_time AND end_time must all be known before you call this - the call is "
                "rejected outright if any of them is missing, so use ask_user to get them from "
                "the user first. Never invent a title or description. This is destructive: once "
                "the event is complete the orchestrator asks the human to confirm the exact "
                "title/date/time before creating it, so you do not need to ask_user for that "
                "confirmation yourself - the system handles it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Must be the user's own words - never invent one.",
                    },
                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                    "start_time": {"type": "string", "description": "HH:MM, 24-hour"},
                    "end_time": {"type": "string", "description": "HH:MM, 24-hour"},
                    "description": {
                        "type": ["string", "null"],
                        "description": "Optional. If given, must be the user's own words.",
                    },
                },
                "required": ["title", "date", "start_time", "end_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_event",
            "description": (
                "Move an existing event to a different day. ALWAYS use this to reschedule - "
                "never delete_event followed by create_event, which asks the user to approve "
                "two frightening-sounding steps for one intention and can destroy the event "
                "if they approve the first and decline the second. This asks for ONE "
                "confirmation naming both dates. The time is carried over automatically; "
                "pass start_time/end_time only if the user is changing it too. Works for any "
                "date, however far ahead."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Exact title, as returned by list_events.",
                    },
                    "from_date": {"type": "string", "description": "YYYY-MM-DD it is on now"},
                    "to_date": {"type": "string", "description": "YYYY-MM-DD to move it to"},
                    "start_time": {
                        "type": ["string", "null"],
                        "description": "HH:MM 24-hour. Omit to keep the existing time.",
                    },
                    "end_time": {
                        "type": ["string", "null"],
                        "description": "HH:MM 24-hour, must be after start_time.",
                    },
                },
                "required": ["title", "from_date", "to_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_event",
            "description": (
                "Permanently delete one calendar event. The title must match the event "
                "EXACTLY as list_events returned it - call list_events first and copy the "
                "title from there, never from memory or from what the user approximated, "
                "because deleting the wrong event cannot be undone. This is destructive: "
                "the orchestrator asks the human to confirm the exact event before it "
                "happens, so do not ask_user for that confirmation yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Exact title, as returned by list_events.",
                    },
                    "date": {"type": "string", "description": "YYYY-MM-DD the event is on"},
                },
                "required": ["title", "date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "block_calendar",
            "description": (
                "Block out a range of days on the user's calendar as one multi-day event - "
                "use this, NOT create_event, when the user asks to block/hold/reserve days "
                "rather than schedule a specific meeting. It takes no title: the title is "
                "fixed, so there is nothing for you to supply or invent. This tool does NOT "
                "apply for leave and never will. It checks whether leave already covers the "
                "range and refuses if not, telling you which dates are uncovered - at that "
                "point you must ask the user whether they want to apply, never decide for "
                "them. Destructive: the orchestrator asks the human to confirm the exact "
                "range before creating anything."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "YYYY-MM-DD, first day to block"},
                    "end": {
                        "type": "string",
                        "description": "YYYY-MM-DD, last day to block (same as start for one day)",
                    },
                },
                "required": ["start", "end"],
            },
        },
    },
    # --- manager only, from here down -------------------------------------
    #
    # Deliberately two verbs rather than one decide_leave(approve: bool): the
    # tool name then carries the intent, and a flipped boolean is the single
    # worst mistake this system can make - it lands on a third party's record
    # and balance. Both route into the same gated handler, so nothing is
    # duplicated but the choice the model makes is unambiguous.
    {
        "type": "function",
        "function": {
            "name": "read_pending_approvals",
            "description": (
                "Manager only. Read the leave requests submitted by your reports that "
                "are waiting for your decision. Call this before approving or rejecting "
                "anything - it is the only trustworthy source of request ids."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "approve_leave",
            "description": (
                "Manager only. Approve one of your reports' pending leave requests. Get "
                "the request_id from read_pending_approvals first - never guess it. This "
                "changes another person's leave record and balance, so the orchestrator "
                "asks the human to confirm the exact request before it happens; do not "
                "ask_user for that confirmation yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "integer"},
                    "note": {
                        "type": ["string", "null"],
                        "description": (
                            "Optional note for the employee. If given it must be the "
                            "manager's own words - never invent one."
                        ),
                    },
                },
                "required": ["request_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reject_leave",
            "description": (
                "Manager only. Reject one of your reports' pending leave requests. Get the "
                "request_id from read_pending_approvals first - never guess it. A note is "
                "REQUIRED and must be the manager's own words explaining the decision - it "
                "goes onto the employee's record, so ask_user for it rather than writing "
                "one yourself. The orchestrator asks the human to confirm before it happens."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "integer"},
                    "note": {
                        "type": "string",
                        "description": (
                            "Required. The manager's own words explaining the rejection."
                        ),
                    },
                },
                "required": ["request_id", "note"],
            },
        },
    },
]

MANAGER_TOOL_NAMES = {"read_pending_approvals", "approve_leave", "reject_leave"}

# Every tool the loop knows how to validate and dispatch, regardless of who is
# signed in. `_validate_call` checks argument shape against this full set; the
# separate question of whether this *user* may call it is answered in code, by
# the loop's dispatch gate. Filtering the schema list is a hint to the model,
# not enforcement.
TOOL_NAMES = {t["function"]["name"] for t in TOOL_SCHEMAS}


def schemas_for_role(user_role: str) -> list:
    """The tool schemas actually sent to the model for this user.

    An employee is never shown the manager tools. They would fail anyway - the
    Approvals nav link is not rendered for them and the API answers 403 - but a
    small model handed a tool it cannot use will try it, burn steps on the
    failure, and often report the failure to the user as if it were their
    problem.
    """
    if is_manager(user_role):
        return TOOL_SCHEMAS
    return [t for t in TOOL_SCHEMAS if t["function"]["name"] not in MANAGER_TOOL_NAMES]


def required_args(tool_name: str) -> list:
    for t in TOOL_SCHEMAS:
        if t["function"]["name"] == tool_name:
            return t["function"]["parameters"].get("required", [])
    return []
