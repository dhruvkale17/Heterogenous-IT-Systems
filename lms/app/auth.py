"""Password hashing and signed session cookies."""

import os
from typing import Optional

import bcrypt
from fastapi import Cookie, Depends, HTTPException, Response, status
from itsdangerous import BadSignature, URLSafeSerializer
from sqlmodel import Session, select

from .models import Role, User, get_session

SECRET_KEY = os.getenv("LMS_SECRET_KEY", "dev-secret-change-me")
COOKIE_NAME = "lms_session"
SESSION_MAX_AGE = 60 * 60 * 8  # 8 hours

_serializer = URLSafeSerializer(SECRET_KEY, salt="lms-session")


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


def set_session_cookie(response: Response, user_id: int) -> None:
    token = _serializer.dumps({"user_id": user_id})
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def current_user(
    lms_session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
    session: Session = Depends(get_session),
) -> User:
    if not lms_session:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    try:
        data = _serializer.loads(lms_session)
    except BadSignature:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session")

    user = session.get(User, data.get("user_id"))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")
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
