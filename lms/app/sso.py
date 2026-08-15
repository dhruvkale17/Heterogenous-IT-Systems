"""Single sign-on: Nextcloud is the identity provider, the LMS is its OAuth2
client (Authorization Code Grant, against Nextcloud's bundled `oauth2` app -
no marketplace app needed). One Nextcloud login grants both the LMS and
Nextcloud Calendar, because the whole exchange happens in the same browser
window and passes through Nextcloud's own real login page.

Client registered via:
    occ oauth2:add-client "LMS" "http://localhost:8010/api/auth/oidc/callback"

A Nextcloud identity maps to an LMS User by email. No match -> a new
`employee`-role User is created on the spot (see models.User.password_hash:
an SSO-only user has none). This ends the same way the password login does -
`set_session_cookie` from `auth.py` - so the rest of the LMS never needs to
know which path a session came from.
"""

from __future__ import annotations

import os
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from .auth import set_session_cookie
from .models import Role, User, get_session

NEXTCLOUD_URL = os.getenv("NEXTCLOUD_URL", "http://localhost:8080").rstrip("/")
CLIENT_ID = os.getenv("NEXTCLOUD_OAUTH_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("NEXTCLOUD_OAUTH_CLIENT_SECRET", "")
LMS_API_URL = f"http://localhost:{os.getenv('LMS_API_PORT', '8010')}"
LMS_WEB_URL = os.getenv("LMS_WEB_URL", "http://localhost:5173")

CALLBACK_URL = f"{LMS_API_URL}/api/auth/oidc/callback"
STATE_COOKIE = "oidc_state"

sso_router = APIRouter(prefix="/api/auth/oidc", tags=["auth"])


@sso_router.get("/login")
def oidc_login():
    """Send the browser to Nextcloud's real login/consent page."""
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": CALLBACK_URL,
        "state": state,
    }
    redirect = RedirectResponse(f"{NEXTCLOUD_URL}/apps/oauth2/authorize?{urlencode(params)}")
    redirect.set_cookie(
        STATE_COOKIE, state, httponly=True, samesite="lax", max_age=600, path="/api/auth/oidc"
    )
    return redirect


@sso_router.get("/callback")
def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    session: Session = Depends(get_session),
):
    if error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Nextcloud sign-in failed: {error}")

    expected_state = request.cookies.get(STATE_COOKIE)
    if not state or not expected_state or state != expected_state:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid or missing OAuth state")
    if not code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing authorization code")

    token_resp = httpx.post(
        f"{NEXTCLOUD_URL}/apps/oauth2/api/v1/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "redirect_uri": CALLBACK_URL,
        },
        timeout=10,
    )
    if token_resp.status_code != 200:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"Nextcloud token exchange failed: {token_resp.text}"
        )
    access_token = token_resp.json()["access_token"]

    userinfo_resp = httpx.get(
        f"{NEXTCLOUD_URL}/ocs/v2.php/cloud/user",
        headers={
            "Authorization": f"Bearer {access_token}",
            "OCS-APIRequest": "true",
            "Accept": "application/json",
        },
        timeout=10,
    )
    if userinfo_resp.status_code != 200:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"Could not read Nextcloud user info: {userinfo_resp.text}"
        )
    ocs_data = userinfo_resp.json()["ocs"]["data"]
    email = (ocs_data.get("email") or "").strip().lower()
    display_name = ocs_data.get("display-name") or ocs_data.get("id") or email

    if not email:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Your Nextcloud account has no email address set - ask an admin to add one "
            "before using Sign in with Nextcloud.",
        )

    user = session.exec(select(User).where(User.email == email)).first()
    if user is None:
        user = User(email=email, full_name=display_name, role=Role.employee)
        session.add(user)
        session.commit()
        session.refresh(user)

    redirect = RedirectResponse(f"{LMS_WEB_URL}/dashboard")
    set_session_cookie(redirect, user.id)
    redirect.delete_cookie(STATE_COOKIE, path="/api/auth/oidc")
    return redirect
