"""Verifies the auth handshake gives up cleanly if nobody signs in - one of
the explicit failure paths called out in the plan's verification section.
Uses a short timeout so this doesn't sit around for the real 180s default.
"""

import os
from pathlib import Path

import pytest

from agent.browser import AgentBrowser, AuthTimeoutError
from agent.events import EventEmitter

WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")
API_URL = os.getenv("LMS_API_URL", "http://localhost:8010")
SCRATCH = Path(__file__).parent / "_scratch"


@pytest.mark.asyncio
async def test_auth_handshake_times_out_if_nobody_signs_in():
    SCRATCH.mkdir(exist_ok=True)
    storage_path = SCRATCH / "timeout_storage_state.json"
    storage_path.unlink(missing_ok=True)

    browser = AgentBrowser(WEB_URL, storage_path)
    await browser.start()
    emitter = EventEmitter("timeout-test", SCRATCH / "traces")
    try:
        with pytest.raises(AuthTimeoutError):
            # Nobody fills in the login form - should give up quickly.
            await browser.ensure_authenticated(emitter, API_URL, force=True, timeout_seconds=2)
    finally:
        await browser.stop()
