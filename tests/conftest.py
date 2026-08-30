"""Test-session defaults that no individual test should have to remember.

Currently one thing: the leave flow's Nextcloud sign-in wait.

`_ensure_calendar_for_leave` opens Nextcloud's login and holds the
conversation open for `LEAVE_CALENDAR_AUTH_TIMEOUT_SECONDS` (45 in normal
use) so a human can sign in and get the calendar entry that goes with their
leave. Under pytest there is no human: the browser-driven suites sign in to
the LMS with a password, which creates no Nextcloud session, so every
apply_leave that clears pre-flight would sit out the full wait and then time
out exactly as it was always going to. That is several minutes of dead time
across the suite and it tests nothing - the timeout path itself is covered
directly in test_leave_calendar_sync.py, without a browser.

Zero means "ask, then give up immediately". The prompt is still opened and
AWAITING_AUTH is still emitted, so the behaviour under test is unchanged;
only the waiting is skipped. A test that wants a different value overrides it
with monkeypatch.setenv, which takes precedence over this.
"""

import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def _no_human_to_wait_for():
    os.environ.setdefault("LEAVE_CALENDAR_AUTH_TIMEOUT_SECONDS", "0")
