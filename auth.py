"""
Hermes - owner authentication for the dashboard and business APIs.

Single-owner design: one password (DASHBOARD_PASSWORD env on the server),
HMAC-signed session cookie for browser use. Login sets an httponly cookie
that carries an expiry timestamp + signature; verification is constant-time.

Webhook/health endpoints are handled separately in main.py - they stay open
because Twilio and ElevenLabs must reach them without a session.
"""

import hashlib
import hmac
import logging
import os
import secrets
import time

from fastapi import Request, Response

log = logging.getLogger("hermes.auth")

COOKIE_NAME = "hermes_session"
SESSION_DAYS = 7


def _secret() -> bytes:
    """Signing secret derived from the dashboard password (no extra env)."""
    pwd = os.getenv("DASHBOARD_PASSWORD", "")
    return hashlib.sha256(("hermes-auth-v1:" + pwd).encode()).digest()


def password_configured() -> bool:
    """True when the owner has set a dashboard password."""
    return bool(os.getenv("DASHBOARD_PASSWORD", ""))


def _sign(payload: str) -> str:
    return hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()


def make_session_token(days: int = SESSION_DAYS) -> str:
    """Signed cookie value: `expiry_ts.signature`."""
    expiry = int(time.time()) + days * 86400
    return f"{expiry}.{_sign(str(expiry))}"


def verify_session_token(token: str) -> bool:
    """Constant-time check of expiry + signature."""
    if not token or "." not in token:
        return False
    try:
        expiry_str, sig = token.split(".", 1)
        expiry = int(expiry_str)
    except (ValueError, TypeError):
        return False
    if expiry < time.time():
        return False
    expected = _sign(expiry_str)
    return hmac.compare_digest(sig, expected)


def check_password(candidate: str) -> bool:
    """Constant-time comparison against the env password."""
    pwd = os.getenv("DASHBOARD_PASSWORD", "")
    if not pwd:
        return False
    return hmac.compare_digest(candidate.encode(), pwd.encode())


def is_authenticated(request: Request) -> bool:
    return verify_session_token(request.cookies.get(COOKIE_NAME, ""))


def has_valid_auth(request: Request) -> bool:
    """Owner session cookie present and valid."""
    return is_authenticated(request)


def set_session_cookie(response: Response) -> Response:
    response.set_cookie(
        COOKIE_NAME,
        make_session_token(),
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=False,   # Render serves https in production; keep lax for local http
)
    return response


def clear_session_cookie(response: Response) -> Response:
    response.delete_cookie(COOKIE_NAME)
    return response


# Paths that must remain public (Twilio webhooks, health, login itself,
# technician app - which has its own PIN auth).
PUBLIC_PREFIXES = (
    "/webhook/",
    "/api/calls/incoming",
    "/api/calls/recording",
    "/health",
    "/static/",
    "/login",
    "/api/auth/login",
    "/tech",              # technician app page
    "/api/tech/",         # technician API (PIN-token auth, not owner cookie)
    "/wheel",             # client-facing sales diagram (public by design)
    "/owner-map",         # editable owner's-view mind map (public by design)
    "/intake",            # client onboarding questionnaire (public by design)
    "/api/intake/",       # intake submit (public — client's first touch)
    "/invoices/",         # invoice pages (route checks view-token vs owner)
    "/pay/",              # customer payment page (token-gated)
    "/api/invoices/",     # invoice API (route checks owner vs token)
    "/api/parts/",       # parts search (route checks owner vs tech token)
)


def is_public_path(path: str) -> bool:
    if path == "/" or path == "/favicon.ico":
        return True
    return path.startswith(PUBLIC_PREFIXES)
