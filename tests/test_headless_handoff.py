"""A window only while someone is typing a password.

The agent's browser used to be headed for the whole of every task, because the
sign-in handshake needs a human to see a login form. But that is the only part
that does: once they have signed in, the session is cookies and localStorage,
and the work itself neither needs watching nor needs to occupy the screen.

So the browser starts headless, both sessions are checked with nothing drawn,
and a window appears only if one of them needs a person - then closes again.
Verified live before this was written: a Nextcloud session established in a
headed browser still reports OC.currentUser and opens the event editor in a
fresh headless one.

These tests drive a real Chromium (both modes) but no LMS and no Nextcloud -
they are about the handoff, not about either application.
"""

from pathlib import Path

import pytest

from agent.browser import AgentBrowser

SCRATCH = Path(__file__).parent / "_scratch"


@pytest.fixture
async def browser():
    SCRATCH.mkdir(exist_ok=True)
    state = SCRATCH / "handoff_state.json"
    state.unlink(missing_ok=True)
    b = AgentBrowser("http://localhost:5173", state, headless=True)
    await b.start()
    yield b
    await b.stop()
    state.unlink(missing_ok=True)


async def _seed(b, value):
    await b.page.goto("about:blank")
    await b.context.add_cookies(
        [{"name": "sess", "value": value, "domain": "localhost", "path": "/"}]
    )


async def _read_cookie(b):
    return {c["name"]: c["value"] for c in await b.context.cookies()}.get("sess")


@pytest.mark.asyncio
async def test_it_starts_headless(browser):
    assert browser.headless is True


@pytest.mark.asyncio
async def test_a_session_survives_the_trip_to_a_visible_window_and_back(browser):
    """The whole premise. If this fails, signing in would have to happen on
    every task because nothing carried over."""
    await _seed(browser, "session-token-abc")

    await browser.relaunch(headless=False)
    assert browser.headless is False
    assert await _read_cookie(browser) == "session-token-abc", "lost on the way out"

    await browser.relaunch(headless=True)
    assert browser.headless is True
    assert await _read_cookie(browser) == "session-token-abc", "lost on the way back"


@pytest.mark.asyncio
async def test_relaunching_into_the_mode_it_is_already_in_is_a_no_op(browser):
    """Called once per task, so it must not tear down a working browser for
    nothing - the common case is 'already headless, stay headless'."""
    await _seed(browser, "keep-me")
    page_before, ctx_before = browser.page, browser.context

    await browser.relaunch(headless=True)

    assert browser.page is page_before, "the page was replaced needlessly"
    assert browser.context is ctx_before
    assert await _read_cookie(browser) == "keep-me"


@pytest.mark.asyncio
async def test_the_page_is_replaced_when_the_mode_really_changes(browser):
    """The counterpart to the test above, and the reason auth has to be
    resolved before the MCP servers bind: they capture `page`, and after a real
    swap that object belongs to a browser that no longer exists."""
    page_before = browser.page
    await browser.relaunch(headless=False)

    assert browser.page is not page_before
    assert browser.page is not None


@pytest.mark.asyncio
async def test_the_saved_state_is_written_where_the_next_run_will_look(browser):
    await _seed(browser, "persisted")
    await browser.save_state()

    assert browser.storage_state_path.exists()
    import json

    names = [c["name"] for c in json.loads(browser.storage_state_path.read_text())["cookies"]]
    assert "sess" in names


@pytest.mark.asyncio
async def test_a_fresh_browser_picks_up_the_saved_state(browser):
    """What makes the SECOND task headless: the previous one left a session
    behind, so nobody has to sign in again."""
    await _seed(browser, "from-a-previous-run")
    await browser.save_state()

    other = AgentBrowser("http://localhost:5173", browser.storage_state_path, headless=True)
    await other.start()
    try:
        assert await _read_cookie(other) == "from-a-previous-run"
    finally:
        await other.stop()
