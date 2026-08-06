"""Tests for the user-facing failure explanation (BUG-014).

Pure function, no browser or LLM. The whole point of building this text in
code is that the specifics survive - "there is a conflict" is useless, and
the model demonstrably will not carry the detail through on its own. These
tests assert the detail is always there.
"""

from agent.loop import AgentLoop

explain = AgentLoop._explain_validation_errors


def _overlap_error(conflicts):
    return {
        "code": "OVERLAP",
        "field": "start_date",
        "message": "These dates overlap existing leave request(s).",
        "context": {"conflicts": conflicts},
    }


CONFLICT_A = {
    "request_id": 3,
    "leave_type": "Casual Leave",
    "start_date": "2026-08-19",
    "end_date": "2026-08-19",
    "status": "pending",
}
CONFLICT_B = {
    "request_id": 7,
    "leave_type": "Annual Leave",
    "start_date": "2026-08-24",
    "end_date": "2026-08-26",
    "status": "approved",
}


def test_overlap_names_the_request_type_dates_and_status():
    text = explain(None, [_overlap_error([CONFLICT_A])], "ANNUAL", "2026-08-10", "2026-08-28")
    assert "#3" in text
    assert "Casual Leave" in text
    assert "Wednesday, 19 August 2026" in text  # human format, not ISO
    assert "pending" in text
    assert "2026-08-19" not in text  # no raw ISO in user-facing text


def test_every_conflict_is_listed():
    text = explain(
        None, [_overlap_error([CONFLICT_A, CONFLICT_B])], "ANNUAL", "2026-08-10", "2026-08-28"
    )
    assert "#3" in text and "#7" in text
    assert "Casual Leave" in text and "Annual Leave" in text
    # The multi-day conflict keeps both ends of its range.
    assert "24 to Wednesday, 26 August 2026" in text


def test_it_always_says_nothing_was_submitted_and_asks_what_to_do():
    text = explain(None, [_overlap_error([CONFLICT_A])], "ANNUAL", "2026-08-10", "2026-08-28")
    assert "Nothing has been submitted." in text
    assert "What would you like to do" in text


def test_insufficient_balance_includes_the_actual_numbers():
    err = {
        "code": "INSUFFICIENT_BALANCE",
        "field": "leave_type",
        "message": "…",
        "context": {
            "leave_type": "Casual Leave",
            "requested_days": 5,
            "available_days": 2,
            "used_days": 4,
            "pending_days": 2,
            "allocated_days": 8,
        },
    }
    text = explain(None, [err], "CASUAL", "2026-09-07", "2026-09-11")
    assert "needs 5 day(s)" in text
    assert "only 2 are available" in text
    assert "4 used" in text and "2 pending" in text and "8 allocated" in text


def test_unrecognised_error_still_shows_its_message():
    """A code with no bespoke wording must still reach the user in full,
    rather than being dropped because the formatter did not know it."""
    err = {
        "code": "SOMETHING_NEW",
        "field": "start_date",
        "message": "Start date cannot be in the past.",
        "context": {},
    }
    text = explain(None, [err], "ANNUAL", "2026-01-01", "2026-01-02")
    assert "Start date cannot be in the past." in text


def test_multiple_different_errors_are_all_reported():
    errors = [
        _overlap_error([CONFLICT_A]),
        {
            "code": "TOO_LONG",
            "field": "end_date",
            "message": "A single request cannot exceed 30 calendar days.",
            "context": {},
        },
    ]
    text = explain(None, errors, "ANNUAL", "2026-08-10", "2026-10-28")
    assert "#3" in text
    assert "cannot exceed 30 calendar days" in text


def test_the_requested_period_is_stated_up_front():
    text = explain(None, [_overlap_error([CONFLICT_A])], "ANNUAL", "2026-08-10", "2026-08-28")
    first_line = text.splitlines()[0]
    assert "ANNUAL" in first_line
    assert "Monday, 10 to Friday, 28 August 2026" in first_line
