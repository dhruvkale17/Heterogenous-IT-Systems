"""Password hashing and signed session cookies."""

import os
import time
from typing import Optional

import bcrypt
from fastapi import Cookie, Depends, HTTPException, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlmodel import Session, select

from .models import Role, User, get_session

SECRET_KEY = os.getenv("LMS_SECRET_KEY", "dev-secret-change-me")
COOKIE_NAME = "lms_session"

# Session lifetimes, from NIST SP 800-63B's reauthentication requirements for
# AAL2 - which is the level an internal HR system sits at, because a leave
# record carries personal data (a reason like "doctor appointment" is health
# information by implication). AAL2 asks for reauthentication at least every
# 12 hours regardless of activity, and after 30 minutes of inactivity. OWASP
# ASVS V3.3 asks for the same pair, an idle timeout and an absolute one, and
# its guidance for applications of this sensitivity lands in the same place.
#
# These are not the same thing and both are needed. The absolute lifetime
# bounds how long a stolen cookie is worth anything. The idle one bounds how
# long an unattended desk is a way in.
#
# Both are overridable, because a 30-minute idle timeout is correct for a real
# deployment and miserable for a demo: set LMS_SESSION_IDLE_SECONDS=43200 to
# stop the agent asking for a login every half hour while presenting.
SESSION_ABSOLUTE_MAX_AGE = int(os.getenv("LMS_SESSION_ABSOLUTE_SECONDS", 12 * 60 * 60))
SESSION_IDLE_MAX_AGE = int(os.getenv("LMS_SESSION_IDLE_SECONDS", 30 * 60))

# Timed, not plain. The previous serializer embedded no timestamp at all, so
# `loads` could not expire anything and the 8-hour "limit" was only the
# cookie's max-age - a hint to the browser, and no obstacle whatsoever to
# anyone replaying the cookie value. The session was, in fact, eternal.
_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="lms-session")


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def verify_password(plain: str, hashed: Optional[str]) -> bool:
    if not hashed:
        # SSO-only user (see models.User.password_hash) - no password to check.
        return False
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except ValueError:
        return False


def set_session_cookie(
    response: Response, user_id: int, started_at: Optional[float] = None
) -> None:
    """Issue a session cookie.

    `started_at` carries the moment the human actually authenticated. It is
    preserved across refreshes so that sliding the idle window can never
    extend the absolute lifetime - otherwise a session touched every 29
    minutes would live forever, which is the failure mode idle timeouts are
    famous for.
    """
    token = _serializer.dumps(
        {"user_id": user_id, "started_at": started_at or time.time()}
    )
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_ABSOLUTE_MAX_AGE,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def current_user(
    response: Response,
    lms_session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
    session: Session = Depends(get_session),
) -> User:
    if not lms_session:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    try:
        # The signer's own timestamp is the last time this cookie was issued,
        # so expiring on it IS the idle timeout.
        data = _serializer.loads(lms_session, max_age=SESSION_IDLE_MAX_AGE)
    except SignatureExpired:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Session expired after inactivity - sign in again"
        )
    except BadSignature:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session")

    started_at = data.get("started_at")
    if started_at is None or time.time() - float(started_at) > SESSION_ABSOLUTE_MAX_AGE:
        # A session old enough to be reauthenticated no matter how active it
        # has been. Tokens issued before started_at existed have no birthday
        # to check, so they are treated as expired rather than trusted.
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Session expired - sign in again"
        )

    user = session.get(User, data.get("user_id"))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")

    # Slide the idle window on every authenticated request, keeping the
    # original start so the absolute limit above still bites.
    set_session_cookie(response, user.id, started_at=float(started_at))
    return user


def require_manager(user: User = Depends(current_user)) -> User:
    if user.role != Role.manager:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Manager role required")
    return user


def authenticate(session: Session, email: str, password: str) -> Optional[User]:
    user = session.exec(select(User).where(User.email == email.lower().strip())).first()
    if user and verify_password(password, user.password_hash):
        return user
    return None
