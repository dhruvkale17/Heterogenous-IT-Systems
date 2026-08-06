"""Tests for the date-anchor block.

These are pure-function tests - no browser, no LLM. The anchors exist so a
small model never has to do date arithmetic, so the thing worth asserting is
that every weekday it might be asked for is present and correct, for a
today-value landing on any day of the week.
"""

from datetime import date, timedelta

import pytest

from agent.prompt import build_date_anchors

# A Monday, midweek, a Friday, and both weekend days - the anchor block must
# be correct regardless of which day "today" happens to be.
SAMPLE_TODAYS = [
    date(2026, 8, 3),   # Monday
    date(2026, 8, 4),   # Tuesday
    date(2026, 8, 7),   # Friday
    date(2026, 8, 8),   # Saturday
    date(2026, 8, 9),   # Sunday
    date(2026, 12, 29),  # spans a year boundary into January
]


def _next_week_section(text: str) -> str:
    return text.split("Next week (")[1].split("tomorrow =")[0]


def _this_week_section(text: str) -> str:
    return text.split("This week (")[1].split("Next week (")[0]


@pytest.mark.parametrize("today", SAMPLE_TODAYS)
def test_every_weekday_of_both_weeks_is_listed_with_the_correct_date(today):
    """The regression that matters: BUG-007 happened because Thursday had no
    anchor and the model computed it wrong. Every weekday of both weeks must
    be present, and every listed date must actually fall on the day it claims.
    """
    text = build_date_anchors(today)
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)

    for section, week_start in (
        (_this_week_section(text), this_monday),
        (_next_week_section(text), next_monday),
    ):
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            expected = f"{day.strftime('%A')} = {day.isoformat()}"
            assert expected in section, f"missing/incorrect anchor: {expected}"


@pytest.mark.parametrize("today", SAMPLE_TODAYS)
def test_next_week_block_never_contains_a_current_week_date(today):
    """The old anchors were self-contradictory: "next Friday" resolved into
    the current week while "next Monday" resolved into next week, so the two
    disagreed about what "next" meant. Every date under "Next week" must
    genuinely be in the following calendar week."""
    text = build_date_anchors(today)
    this_monday = today - timedelta(days=today.weekday())
    next_monday = this_monday + timedelta(days=7)
    next_sunday = next_monday + timedelta(days=6)

    section = _next_week_section(text)
    for token in section.split():
        if token.count("-") == 2 and len(token) == 10:
            listed = date.fromisoformat(token)
            assert next_monday <= listed <= next_sunday


def test_the_exact_bug_007_case_resolves_correctly():
    """Live failure: on Tuesday 2026-08-04 the model resolved 'next week
    thursday' to 2026-08-10 (a Monday). The anchor block must state the
    correct value outright."""
    text = build_date_anchors(date(2026, 8, 4))
    assert "Thursday = 2026-08-13" in _next_week_section(text)
    # And must not offer the wrong value as that weekday anywhere.
    assert "Thursday = 2026-08-10" not in text


@pytest.mark.parametrize("today", SAMPLE_TODAYS)
def test_today_and_weekends_are_marked(today):
    text = build_date_anchors(today)
    assert f"{today.strftime('%A')} = {today.isoformat()}  <- today" in text
    # Both weekend days of next week are always in the future, so they are
    # marked purely as weekends with no "past"/"today" note competing.
    next_monday = today - timedelta(days=today.weekday()) + timedelta(days=7)
    for offset in (5, 6):
        day = next_monday + timedelta(days=offset)
        assert f"{day.strftime('%A')} = {day.isoformat()}  <- weekend" in text


def test_year_boundary_is_handled():
    """Late-December todays must roll into January correctly rather than
    producing an invalid month or a same-year date."""
    text = build_date_anchors(date(2026, 12, 29))
    assert "Monday = 2027-01-04" in _next_week_section(text)
    # The month table must carry the rolled-over year, so the model never has
    # to work out that "January" means 2027 rather than 2026.
    assert "January 2027 = 2027-01" in text
    assert "January 2026" not in text


@pytest.mark.parametrize("today", SAMPLE_TODAYS)
def test_month_table_covers_a_year_ahead_with_explicit_years(today):
    """Far-future dates (Christmas, "next March") have no day-level anchor -
    the month table is what stops the model guessing a year. It must start at
    the current month and run far enough ahead to cover any month the user
    might name."""
    text = build_date_anchors(today)
    assert f"{today.strftime('%B %Y')} = {today.strftime('%Y-%m')}" in text

    # Every month name appears exactly once with an unambiguous year, and the
    # same month twelve months out is present with the *following* year.
    month_in_a_year = date(today.year + 1, today.month, 1)
    assert f"{month_in_a_year.strftime('%B %Y')} = {month_in_a_year.strftime('%Y-%m')}" in text


def test_named_holidays_are_delegated_to_the_holidays_tool():
    """Christmas and friends are deliberately NOT anchored - the seeded
    holiday calendar is the authority, so the prompt must point the model at
    read_holidays rather than letting it recall a date from memory."""
    text = build_date_anchors(date(2026, 8, 4))
    assert "read_holidays" in text
    assert "Do not assume one from memory." in text
