"""Directly verifies the screenshot tool, which no prior test or live run
had actually exercised - the model never chose to call it, so this closes
a real verification gap rather than assuming the wiring works."""

import os
from pathlib import Path

import pytest

from agent.browser import AgentBrowser
from agent.events import EventEmitter
from agent import browser as browser_tools

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"


@pytest.fixture
async def authed_page():
    import asyncio

    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "screenshot_storage_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    emitter = EventEmitter("screenshot-test", SCRATCH / "traces")

    async def simulate_human_login():
        await asyncio.sleep(1.0)
        page = browser.page
        await page.get_by_test_id("login-email").fill("alice@corp.com")
        await page.get_by_test_id("login-password").fill("demo1234")
        await page.get_by_test_id("login-submit").click()

    login_task = asyncio.create_task(simulate_human_login())
    await browser.ensure_authenticated(emitter, API_URL, force=True, timeout_seconds=20)
    await login_task

    yield browser.page
    await browser.stop()


@pytest.mark.asyncio
async def test_screenshot_writes_a_real_png(authed_page, tmp_path):
    out_path = tmp_path / "shot.png"
    result = await browser_tools.screenshot(authed_page, str(out_path))

    assert result == {"ok": True, "path": str(out_path)}
    assert out_path.exists()
    assert out_path.stat().st_size > 1000  # a real rendered page, not an empty/blank file

    # PNG magic bytes - proves it's a genuine image, not a text/DOM dump.
    with open(out_path, "rb") as f:
        header = f.read(8)
    assert header == b"\x89PNG\r\n\x1a\n"
