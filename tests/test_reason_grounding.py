"""Tests for reason groundedness (BUG-015).

Pure functions, no browser or LLM. BUG-011 required a reason to be present;
this requires it to be the *user's*. A reason goes onto an official leave
record, so a plausible-sounding invention is worse than an empty field -
it looks legitimate.

The two invented reasons below are verbatim from real traces.
"""

import pytest

from agent.loop import _reason_is_grounded, _significant_words


# ---------------------------------------------------------------- rejected


def test_the_two_real_invented_reasons_are_rejected():
    assert not _reason_is_grounded(
        "Family gathering", ["apply for annual leave on 16 september"]
    )
    assert not _reason_is_grounded(
        "Personal reasons", ["i want to apply leave on 15 september"]
    )


def test_a_reason_that_adds_unsaid_detail_is_rejected():
    """Half-grounded is still invented - the model must not embellish."""
    assert not _reason_is_grounded("doctor appointment in Berlin", ["doctor appointment"])


@pytest.mark.parametrize("reason", ["", "   ", "reason", "reasons", "leave"])
def test_empty_or_filler_only_reasons_are_rejected(reason):
    assert not _reason_is_grounded(reason, ["doctor appointment"])


def test_nothing_said_by_the_user_grounds_nothing():
    assert not _reason_is_grounded("doctor appointment", [])


# ---------------------------------------------------------------- accepted


def test_the_users_own_words_are_accepted():
    assert _reason_is_grounded("doctor appointment", ["apply leave", "doctor appointment"])


def test_case_and_punctuation_do_not_matter():
    assert _reason_is_grounded(
        "Doctor appointment.", ["casual leave, next friday, doctor appointment"]
    )


def test_possessives_and_plurals_still_match():
    assert _reason_is_grounded("doctor appointment", ["i have a doctor's appointment"])
    assert _reason_is_grounded("family gathering", ["some family gatherings next week"])


def test_a_reason_given_in_the_original_request_is_accepted():
    """The user often states the reason up front - that must count, without
    forcing a pointless extra question."""
    assert _reason_is_grounded(
        "family gathering", ["apply leave for family gathering on friday"]
    )


def test_filler_words_in_the_reason_do_not_need_grounding():
    """"Personal reasons" fails on "personal", not on "reasons" - structural
    words must not be what makes a genuine reason fail."""
    assert _reason_is_grounded("personal reasons", ["it is personal"])


def test_reason_may_be_grounded_by_any_earlier_message():
    """Groundedness is checked against everything the user has said this run,
    not just their most recent message."""
    assert _reason_is_grounded(
        "dentist", ["apply casual leave", "dentist", "next friday please"]
    )


# ---------------------------------------------------------------- tokeniser


def test_significant_words_drops_filler_and_short_tokens():
    assert _significant_words("I need the day off for a doctor appointment") == {
        "doctor",
        "appointment",
    }


def test_significant_words_is_empty_for_pure_filler():
    assert _significant_words("the reason for leave") == set()
