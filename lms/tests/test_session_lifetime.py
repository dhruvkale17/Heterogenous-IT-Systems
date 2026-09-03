"""Session lifetimes, and that they are actually enforced.

NIST SP 800-63B asks AAL2 sessions to be reauthenticated at least every 12
hours regardless of activity, and after 30 minutes of inactivity. An internal
HR system sits at that level: a leave record carries personal data, and a
reason like "doctor appointment" is health information by implication. OWASP
ASVS V3.3 asks for the same pair.

The pair matters. The absolute limit bounds how long a stolen cookie is worth
anything; the idle limit bounds how long an unattended desk is a way in. Before
this, neither existed: the serializer embedded no timestamp, so `loads` could
not expire anything and the "8 hour" limit was only the cookie's max-age - a
hint to the browser and no obstacle at all to replaying the value.
"""

import time

import pytest
from fastapi import HTTPException, Response

from lms.app import auth


def _token(user_id=2, started_at=None, issued_at=None):
    """A session token, optionally back-dated as if issued earlier."""
    payload = {"user_id": user_id, "started_at": started_at or time.time()}
    if issued_at is None:
        return auth._serializer.dumps(payload)
    # itsdangerous stamps its own timestamp at dumps(); to simulate an old
    # cookie, dump while time.time() reports the past.
    real = time.time
    try:
        time.time = lambda: issued_at
        return auth._serializer.dumps(payload)
    finally:
        time.time = real


def _current_user(token, session):
    return auth.current_user(Response(), lms_session=token, session=session)


def test_the_defaults_are_the_standard_ones():
    assert auth.SESSION_ABSOLUTE_MAX_AGE == 12 * 60 * 60, "NIST AAL2: 12 hours"
    assert auth.SESSION_IDLE_MAX_AGE == 30 * 60, "NIST AAL2: 30 minutes idle"


def test_a_fresh_session_is_accepted(db_session, alice):
    assert _current_user(_token(alice.id), db_session).id == alice.id


def test_an_idle_session_is_refused(db_session, alice):
    """The cookie was last issued 31 minutes ago and nothing has touched it."""
    stale = _token(alice.id, issued_at=time.time() - 31 * 60)
    with pytest.raises(HTTPException) as exc:
        _current_user(stale, db_session)
    assert exc.value.status_code == 401
    assert "inactivity" in exc.value.detail


def test_an_old_session_is_refused_however_active_it_has_been(db_session, alice):
    """The sliding idle window must not extend the absolute lifetime - a
    session touched every 29 minutes would otherwise live forever, which is the
    failure idle timeouts are famous for."""
    old_but_busy = _token(alice.id, started_at=time.time() - 13 * 60 * 60)
    with pytest.raises(HTTPException) as exc:
        _current_user(old_but_busy, db_session)
    assert exc.value.status_code == 401
    assert "expired" in exc.value.detail


def test_using_a_session_slides_the_idle_window_but_not_its_birthday(db_session, alice):
    started = time.time() - 60 * 60          # authenticated an hour ago
    response = Response()
    auth.current_user(
        response, lms_session=_token(alice.id, started_at=started), session=db_session
    )
    reissued = response.headers.get("set-cookie")
    assert reissued, "an authenticated request should refresh the cookie"

    value = reissued.split("lms_session=", 1)[1].split(";", 1)[0]
    data = auth._serializer.loads(value, max_age=auth.SESSION_IDLE_MAX_AGE)
    assert abs(float(data["started_at"]) - started) < 2, "the birthday must survive"


def test_a_token_with_no_birthday_is_not_trusted(db_session, alice):
    """Tokens minted before started_at existed cannot have their absolute age
    checked, so they are treated as expired rather than accepted forever."""
    legacy = auth._serializer.dumps({"user_id": alice.id})
    with pytest.raises(HTTPException) as exc:
        _current_user(legacy, db_session)
    assert exc.value.status_code == 401


def test_a_tampered_cookie_is_still_refused(db_session, alice):
    with pytest.raises(HTTPException) as exc:
        _current_user(_token(alice.id) + "x", db_session)
    assert "Invalid session" in exc.value.detail
