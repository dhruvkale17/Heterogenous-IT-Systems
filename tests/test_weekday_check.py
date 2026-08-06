"""Tests for the weekday cross-check (BUG-012).

Pure function, no browser. If the user named a weekday, the date the model
resolved has to actually fall on it - the cheapest possible check against
the model reading the wrong row out of the anchor table.
"""

import pytest

from agent.loop import _weekday_mismatch


def test_the_exact_bug_012_case_is_blocked():
    """Live failure: "next friday" resolved to 2026-08-11, a Tuesday."""
    msg = _weekday_mismatch("Casual leave, next friday, doctor appointment", "2026-08-11", "2026-08-11")
    assert msg is not None
    assert "the user said Friday" in msg
    assert "2026-08-11 is a Tuesday" in msg
    assert "Nothing has been submitted." in msg


def test_correct_weekday_passes():
    assert (
        _weekday_mismatch("Casual leave, next friday, doctor appointment", "2026-08-14", "2026-08-14")
        is None
    )


def test_multi_day_range_passes_when_any_named_weekday_is_covered():
    """"Monday to Wednesday" must not be rejected just because the range also
    contains days the user didn't name."""
    assert _weekday_mismatch("monday to wednesday please", "2026-08-10", "2026-08-12") is None


def test_multi_day_range_blocked_when_no_named_weekday_is_covered():
    msg = _weekday_mismatch("monday to wednesday please", "2026-08-13", "2026-08-14")
    assert msg is not None
    assert "Monday, Wednesday" in msg


@pytest.mark.parametrize(
    "text", ["14 august, doctor appointment", "next week sometime", "", "tomorrow"]
)
def test_no_weekday_named_means_no_opinion(text):
    """The check must stay silent unless the user actually named a weekday -
    it is a cross-check, not a date parser."""
    assert _weekday_mismatch(text, "2026-08-11", "2026-08-11") is None


def test_range_longer_than_a_week_is_not_checked():
    """A range over seven days covers every weekday, so the check cannot say
    anything useful and must not fire."""
    assert _weekday_mismatch("friday", "2026-08-10", "2026-08-25") is None


def test_weekday_names_are_matched_case_insensitively_and_whole_word():
    assert _weekday_mismatch("FRIDAY please", "2026-08-14", "2026-08-14") is None
    assert _weekday_mismatch("FRIDAY please", "2026-08-11", "2026-08-11") is not None
    # "sunday" inside another word must not count as naming a weekday.
    assert _weekday_mismatch("sundaes are nice", "2026-08-11", "2026-08-11") is None


def test_single_day_message_does_not_mention_a_second_date():
    msg = _weekday_mismatch("friday", "2026-08-11", "2026-08-11")
    assert msg is not None
    assert " and " not in msg.split(". Look up")[0]
