"""Tests for human-readable date formatting (BUG-010).

Pure functions - no browser, no LLM. The point of this module is that a user
reading a confirmation can immediately tell whether the date is the one they
asked for, so the weekday and an unambiguous day/month/year must always be
present, and a malformed value must never raise.
"""

from datetime import date

import pytest

from agent.dates import format_human, format_range, parse_iso


def test_single_date_reads_as_day_month_year_with_weekday():
    assert format_human(date(2026, 8, 13)) == "Thursday, 13 August 2026"


def test_weekday_can_be_omitted():
    assert format_human(date(2026, 8, 13), with_weekday=False) == "13 August 2026"


def test_single_day_range_is_not_repeated():
    assert format_range("2026-08-13", "2026-08-13") == "Thursday, 13 August 2026"


def test_range_within_one_month_collapses_the_month_and_year():
    assert format_range("2026-08-10", "2026-08-12") == "Monday, 10 to Wednesday, 12 August 2026"


def test_range_spanning_a_year_boundary_states_both_years():
    assert (
        format_range("2026-12-30", "2027-01-02")
        == "Wednesday, 30 December 2026 to Saturday, 2 January 2027"
    )


@pytest.mark.parametrize("bad", ["", "garbage", "2026-13-45", "13/08/2026", None])
def test_malformed_input_is_returned_unchanged_rather_than_raising(bad):
    """A formatting helper must never be the thing that breaks a run - the
    real submission surfaces a proper validation error instead."""
    assert parse_iso(bad) is None


def test_malformed_range_degrades_gracefully():
    assert format_range("garbage", "nonsense") == "garbage to nonsense"


def test_no_leading_zero_on_the_day():
    """'3 August' reads naturally; '03 August' looks like machine output."""
    assert format_human(date(2026, 8, 3), with_weekday=False) == "3 August 2026"


def test_weekday_is_always_correct():
    """The weekday is the self-check that catches a wrong date, so it has to
    be right for every day of a full week."""
    expected = [
        (date(2026, 8, 3), "Monday"),
        (date(2026, 8, 4), "Tuesday"),
        (date(2026, 8, 5), "Wednesday"),
        (date(2026, 8, 6), "Thursday"),
        (date(2026, 8, 7), "Friday"),
        (date(2026, 8, 8), "Saturday"),
        (date(2026, 8, 9), "Sunday"),
    ]
    for day, name in expected:
        assert format_human(day).startswith(f"{name}, ")
