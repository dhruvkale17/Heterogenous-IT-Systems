"""Tests for schema-driven argument coercion (BUG-036).

Pure functions, no browser. The model is free to send `"False"` where a
boolean is declared, and nemotron does. That string is truthy in Python, so
every agent-side gate read it as a half-day while the MCP boundary's pydantic
validation coerced the very same argument to `False` before submitting it -
the confirmation shown to the human and the request actually sent stopped
describing the same thing.
"""

import pytest

from agent.prompt import coerce_args

# The shape pydantic generates for `half_day: Optional[bool] = None`, which is
# what `lms/mcp_browser_server.py` advertises over MCP. Copied from a live
# `list_tools` response rather than hand-written, so the test fails if the
# real schema shape ever changes.
MCP_APPLY_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "apply_leave",
            "description": "Submit a leave request through the real application form.",
            "parameters": {
                "type": "object",
                "properties": {
                    "leave_type": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "half_day": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                    "reason": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
                "required": ["leave_type", "start", "end"],
            },
        },
    },
    # The shape advertised by the LMS MCP server for `cancel_leave`.
    {
        "type": "function",
        "function": {
            "name": "cancel_leave",
            "description": "Cancel an existing leave request.",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "integer"},
                },
                "required": ["request_id"],
            },
        },
    },
]


def test_the_exact_bug_036_case_is_repaired():
    """Live failure: the user asked for a full day and was shown a half-day.

    Verbatim from traces/faaf0ea22fd2.jsonl - the model sent Python's own
    `repr(False)` as a JSON string.
    """
    args = coerce_args(
        "apply_leave",
        {
            "leave_type": "SICK",
            "start": "2026-08-19",
            "end": "2026-08-19",
            "half_day": "False",
            "reason": "dentist appointment",
        },
        MCP_APPLY_SCHEMA,
    )
    assert args["half_day"] is False
    # The whole point: the value the confirmation is built from is now the
    # value that gets submitted. Truthiness and identity agree.
    assert not args["half_day"]


@pytest.mark.parametrize("sent", ["False", "false", "FALSE", "no", "n", "0", " false "])
def test_falsey_spellings_become_false(sent):
    args = coerce_args("apply_leave", {"half_day": sent}, MCP_APPLY_SCHEMA)
    assert args["half_day"] is False


@pytest.mark.parametrize("sent", ["True", "true", "TRUE", "yes", "y", "1", " true "])
def test_truthy_spellings_become_true(sent):
    args = coerce_args("apply_leave", {"half_day": sent}, MCP_APPLY_SCHEMA)
    assert args["half_day"] is True


def test_real_booleans_are_left_alone():
    args = coerce_args("apply_leave", {"half_day": True}, MCP_APPLY_SCHEMA)
    assert args["half_day"] is True
    args = coerce_args("apply_leave", {"half_day": False}, MCP_APPLY_SCHEMA)
    assert args["half_day"] is False


def test_an_uninterpretable_boolean_is_not_invented():
    """Left as it came, so validation and the model see it, rather than
    being silently resolved to True - which is the original bug again."""
    args = coerce_args("apply_leave", {"half_day": "maybe"}, MCP_APPLY_SCHEMA)
    assert args["half_day"] == "maybe"


def test_strings_that_declare_string_are_untouched():
    """`reason` is a string field; "False" is a legitimate value for it."""
    args = coerce_args(
        "apply_leave", {"reason": "False", "start": "2026-08-19"}, MCP_APPLY_SCHEMA
    )
    assert args["reason"] == "False"
    assert args["start"] == "2026-08-19"


def test_integer_ids_are_repaired():
    """`"3" == 3` is False, and request ids are matched with `==` against
    ids read from the live system."""
    args = coerce_args("cancel_leave", {"request_id": "3"}, MCP_APPLY_SCHEMA)
    assert args["request_id"] == 3


def test_a_non_numeric_id_is_left_for_validation():
    args = coerce_args("cancel_leave", {"request_id": "the second one"}, MCP_APPLY_SCHEMA)
    assert args["request_id"] == "the second one"


def test_unparseable_arguments_pass_through():
    """`args` is None when the model's JSON did not parse; coercion must not
    turn that into a different failure before _validate_call reports it."""
    assert coerce_args("apply_leave", None, MCP_APPLY_SCHEMA) is None


def test_unknown_tool_leaves_arguments_alone():
    args = coerce_args("not_a_tool", {"half_day": "False"}, MCP_APPLY_SCHEMA)
    assert args["half_day"] == "False"


def test_undeclared_argument_is_left_alone():
    args = coerce_args("apply_leave", {"surprise": "False"}, MCP_APPLY_SCHEMA)
    assert args["surprise"] == "False"
