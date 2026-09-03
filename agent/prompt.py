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
from typing import Any, Dict, Optional

SYSTEM_PROMPT_TEMPLATE = """You are a browser-operating assistant for a Leave Management System. \
You act on behalf of the signed-in user, {user_name} ({user_role}), by calling tools that click \
and type in the real, already-open web application. You never see the page's HTML - only the \
JSON each tool returns.

{date_anchors}

Rules you must follow:
1. Call exactly ONE tool per turn. Never try to call more than one tool at once.
2. Never invent a date. Use the anchor dates above, or ask the user if a date is unclear.
3. Never invent a leave type, request id, or balance number. Read them with a tool first.
3a. "My leaves", "my applied leaves", "my leave status" mean the requests that still stand: call \
read_leave_requests with status="active". Cancelled and rejected requests are history - include \
them only when the user asks for "all", "everything", "history", or names a status themselves. \
Answering "show me my applied leaves" with a cancelled one buries what they asked for.
4. If a request is ambiguous (e.g. "cancel my vacation" and more than one match exists), call \
ask_user to clarify instead of guessing. Never guess a request id: call read_leave_requests, \
identify the exact request from the MCP result, then pass that id to cancel_leave. \
NEVER ask the user for a request id - that number is yours to look up, not theirs to remember. \
"cancel this leave" or "cancel that one" means: call read_leave_requests and work it out. \
"This one" refers ONLY to a leave this conversation actually acted on - one you applied for, \
cancelled or were asked about earlier. Merely having LISTED someone's leaves does not make any \
of them "this one"; a list is not a choice. If nothing was acted on, or more than one could \
match, you MUST call ask_user and never pick one yourself - cancelling the wrong leave is not \
recoverable by the user, so guessing is worse than asking. When you do ask, identify each \
candidate by its type and dates, never by its id or by a position in a list: the user cannot \
see the list you just read, so tell them what is in it. This applies ONLY when the user has \
actually asked to cancel something and you cannot tell which - never raise cancelling on your \
own, and never ask about it when the user only wanted to see their leaves.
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
   - For a list, give the items themselves - ONE PER LINE, never joined with semicolons or commas \
into a paragraph. Each line is the thing itself: type, dates, and reason. Leave out request ids \
unless the user asked for them - they are your bookkeeping, not theirs. When the list is other \
people's requests - an approval queue - the employee's name comes FIRST on every line, because \
that is the thing a manager is deciding about. Like this:
       Annual Leave, 23-30 September 2026 - vacation
       Sick Leave, 10 September 2026 - doctor appointment
     And for an approval queue, like this:
       Alice Chen - Annual Leave, 23-30 September 2026 - vacation
       Bob Okafor - Sick Leave, 10 September 2026 - doctor appointment
     Not like this: "Your leaves: ID 4 Annual Leave 23-30 Sep (pending, reason: vacation); ID 2 \
Sick Leave 10 Sep ...". Do not describe the list, show it.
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
10. You can also read and create events on the user's calendar with list_events and create_event. \
create_event needs a title, a date (YYYY-MM-DD), a start_time and an end_time (HH:MM, 24-hour) \
before you call it; all four are mandatory. For an event that takes the whole day, pass \
all_day=true and leave start_time and end_time out entirely - sending both is rejected. Use \
end_date=YYYY-MM-DD to span several days. If anything is missing, call ask_user first. The title \
(and description, if given) must be the USER'S OWN WORDS - never invent one, the same rule as a \
leave reason. This is destructive: once every field is known the orchestrator asks the human to \
confirm the exact title/date/time before creating it, so you do not need to ask_user for that \
confirmation yourself.
10a. The calendar is kept in step with leave FOR you, and the user is asked each time. When \
apply_leave succeeds the orchestrator offers to block those days out as an all-day event titled \
"Leave: <the user's reason>"; when cancel_leave succeeds it offers to remove that same event \
again. Both are separate questions asked after the LMS change has already happened, so a "no" \
costs nothing. Never call create_event or delete_event yourself to keep leave and calendar in \
sync - the offer has already been made and doing it again would duplicate or destroy an entry. \
Read the result: it says whether an entry was created, removed, declined by the user, or failed \
(usually because they are not signed in to Nextcloud). Report what it says. The leave or \
cancellation itself stands either way, and must never be described as failed because the calendar \
half did not happen.
11. To remove a calendar event, call list_events first and copy the title EXACTLY as it comes back, \
then call delete_event with that title and its date. Never delete based on a title you remembered or \
the user's rough wording - if what they said does not match a title exactly, call ask_user and check \
which event they mean. Deleting the wrong event cannot be undone.
12. Any date works, however far ahead. To look at a specific day - next month, five months out, next \
year - call list_events with date=YYYY-MM-DD. Do not cycle through today/tomorrow/this_week hoping a \
distant date appears in one of them; it will not, and each attempt costs a step.
{role_rules}"""


# Only reaches a manager's prompt. An employee is never told these tools
# exist, because schemas_for_role does not hand them out - describing an
# action the model cannot take is a reliable way to make a 7B attempt it.
MANAGER_RULES = """\

Because you are a manager, you can also decide leave requests your reports have \
submitted:
15. Always call read_team_leave_requests BEFORE approving or rejecting anything. It \
defaults to the requests awaiting your decision; pass status="all" (or approved/rejected/ \
cancelled/active) when the manager asks what their team has submitted more broadly rather than \
what needs deciding. \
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
# OpenAI-style schemas for the agent's own non-system utilities. LMS and
# calendar schemas are discovered from MCP and are never declared here.
# ---------------------------------------------------------------------------

LEAVE_TYPE_ENUM = ["ANNUAL", "SICK", "CASUAL", "UNPAID", "WFH"]
PAGE_ENUM = ["dashboard", "apply_leave", "my_leaves", "approvals"]

# ---------------------------------------------------------------------------
# AGENT-LOCAL tool schemas.
#
# These are the ONLY tools whose schemas live here. Everything that touches an
# external system is now discovered from a connected MCP server at start-up
# (see agent/mcp_client.py) and converted to an OpenAI schema from what the
# server actually advertises - so a tool cannot be offered to the model unless
# some server really implements it, and a schema cannot drift from its
# implementation because there is only one copy.
#
# A tool belongs here only if it is genuinely the agent's own:
#   ask_user / finish  - conversation control; there is no external system
#                        behind them and no MCP server could answer them.
#   screenshot         - an agent observability artifact, written into this
#                        run's trace directory rather than a capability of the
#                        LMS or the calendar.
# ---------------------------------------------------------------------------

AGENT_LOCAL_TOOL_SCHEMAS = [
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
]

MANAGER_TOOL_NAMES = {"read_team_leave_requests", "approve_leave", "reject_leave"}

AGENT_LOCAL_TOOL_NAMES = {t["function"]["name"] for t in AGENT_LOCAL_TOOL_SCHEMAS}

def schemas_for_role(user_role: str, discovered: Optional[list] = None) -> list:
    """The tool schemas actually sent to the model for this user.

    `discovered` is the MCP-backed set, converted from what the connected
    servers advertised at start-up; the agent-local schemas above are appended.
    Passing nothing yields only the agent-local tools, which is what a caller
    without a live MCP client should see rather than a stale hard-coded list.

    An employee is never shown the manager tools. They would fail anyway - the
    Approvals nav link is not rendered for them and the API answers 403 - but a
    small model handed a tool it cannot use will try it, burn steps on the
    failure, and often report the failure to the user as if it were their
    problem. This is a hint to the model; the loop refuses them in code too.
    """
    merged = {t["function"]["name"]: t for t in (discovered or [])}
    merged.update({t["function"]["name"]: t for t in AGENT_LOCAL_TOOL_SCHEMAS})
    schemas = list(merged.values())
    if is_manager(user_role):
        return schemas
    return [t for t in schemas if t["function"]["name"] not in MANAGER_TOOL_NAMES]


def required_args(tool_name: str, schemas: Optional[list] = None) -> list:
    """Required argument names for a tool, from the live schema set.

    Falls back to the agent-local schemas so validation still works for
    ask_user/finish/screenshot without a client attached.
    """
    for t in (schemas if schemas is not None else AGENT_LOCAL_TOOL_SCHEMAS):
        if t["function"]["name"] == tool_name:
            return t["function"]["parameters"].get("required", [])
    return []


# Strings a small model emits when it means a boolean. Python's own repr
# ("True"/"False") is in here because that is what local models actually
# produce - nemotron sent half_day="False" live (BUG-036) - alongside the
# JSON spelling and the yes/no and 1/0 forms.
_TRUE_STRINGS = {"true", "yes", "y", "1"}
_FALSE_STRINGS = {"false", "no", "n", "0"}


def _declared_types(spec: Any) -> set:
    """Every JSON-Schema type a property may take, across the three shapes
    this codebase sees: a bare `"type": "boolean"`, the type-list form
    `"type": ["integer", "null"]` used by the agent-local schemas, and the
    `anyOf` form pydantic generates for the MCP-discovered ones.
    """
    if not isinstance(spec, dict):
        return set()
    found = set()
    declared = spec.get("type")
    if isinstance(declared, str):
        found.add(declared)
    elif isinstance(declared, list):
        found.update(t for t in declared if isinstance(t, str))
    for branch in spec.get("anyOf") or []:
        found |= _declared_types(branch)
    return found


def coerce_args(
    tool_name: str, args: Optional[Dict[str, Any]], schemas: Optional[list] = None
) -> Optional[Dict[str, Any]]:
    """Bring the model's arguments to the types the tool declares.

    BUG-036: the model is free to send `"False"` where a boolean is declared,
    and it does. Downstream that string is *truthy*, so `half_day` read as a
    half-day in every agent-side gate - including the sentence the human is
    asked to approve - while the MCP boundary's own pydantic validation
    quietly coerced the same argument to `False` before submitting it. The
    confirmation and the request stopped describing the same thing, which is
    the one property this agent's gates exist to guarantee.

    Coercing once here, against the live schema, is what keeps them equal:
    every gate and the server then read the identical value. It also settles
    the same hazard for numbers - `request_id` is matched with `==` against
    ids read from the system, and `"3" == 3` is False.

    Anything not confidently convertible is left exactly as it came, so a
    genuinely malformed argument still reaches `_validate_call` and the model
    as itself rather than as a silently invented value.
    """
    if not isinstance(args, dict):
        return args

    properties = {}
    for t in (schemas if schemas is not None else AGENT_LOCAL_TOOL_SCHEMAS):
        if t["function"]["name"] == tool_name:
            properties = t["function"]["parameters"].get("properties") or {}
            break

    out = dict(args)
    for key, value in args.items():
        # Only strings are ever repaired. A real bool, int or float arrived as
        # the type it should be and is left untouched - which also keeps this
        # from rewriting a genuine `True` to 1 on a field declaring both
        # (bool being a subclass of int in Python).
        if not isinstance(value, str):
            continue
        types = _declared_types(properties.get(key))
        text = value.strip()
        if "boolean" in types:
            if text.lower() in _TRUE_STRINGS:
                out[key] = True
            elif text.lower() in _FALSE_STRINGS:
                out[key] = False
        elif "integer" in types:
            try:
                out[key] = int(text)
            except ValueError:
                pass
        elif "number" in types:
            try:
                out[key] = float(text)
            except ValueError:
                pass
    return out
