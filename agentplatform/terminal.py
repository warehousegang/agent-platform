"""Signing in from a terminal, as the engineer who is signed in to the site (ADR 0034).

``agentplatform login`` opens ``/terminal`` in the browser. The engineer signs in there as usual and agrees. A one-time
code goes back to a port on their own computer, and only the terminal that asked can trade it for a token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Cookie, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from .db import control_plane_tx
from .identity import ISSUER, Principal, _secret
from .settings import demo_mode, secure_cookies
from .staff import PLATFORM, staff

AUDIENCE = "platform-terminal"  # so a browser's session doesn't work here, and this token doesn't work there
TOKEN_SECONDS = 3600            # the same as a session in the browser
CODE_SECONDS = 120
NEXT_COOKIE = "ap_next"
NEXT = re.compile(r"/terminal\?port=[0-9]{4,5}&challenge=[A-Za-z0-9_-]{43}&state=[A-Za-z0-9_-]{16,64}\Z")

router = APIRouter()


def challenge_for(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _where(port: int, challenge: str, state: str) -> str:
    return "/terminal?" + urlencode({"port": port, "challenge": challenge, "state": state})


def _engineer(ap_session: str | None) -> Principal | None:
    from .web import _page_principal

    p = _page_principal(ap_session)
    if p is not None and not p.is_fde:
        raise HTTPException(403, "forward-deployed engineers only")
    return p


def _open(where: str, port: int) -> None:
    if demo_mode() or staff() is None:
        raise HTTPException(404, "this site has no sign-in for the command line")
    if not (NEXT.match(where) and 1024 <= port <= 65535):
        raise HTTPException(400, "start again with: agentplatform login")


@router.get("/terminal", response_class=HTMLResponse)
def ask(request: Request, port: int = 0, challenge: str = "", state: str = "",
        ap_session: str | None = Cookie(default=None)):
    from .web import _who, templates

    where = _where(port, challenge, state)
    _open(where, port)
    p = _engineer(ap_session)
    if p is None:  # sign in first, then come back here
        resp = RedirectResponse(f"/sso/{PLATFORM}/login", status_code=303)
        resp.set_cookie(NEXT_COOKIE, where, httponly=True, samesite="lax", path="/sso",
                        secure=secure_cookies(request.url.scheme), max_age=600)
        return resp
    return templates.TemplateResponse(request, "terminal.html", {
        "who": _who(p), "port": port, "challenge": challenge, "state": state})


@router.post("/terminal")
def agree(port: int = Form(...), challenge: str = Form(...), state: str = Form(...),
          ap_session: str | None = Cookie(default=None)):
    _open(_where(port, challenge, state), port)
    p = _engineer(ap_session)
    if p is None:
        raise HTTPException(401, "your sign-in ran out. Start again with: agentplatform login")
    code = secrets.token_urlsafe(32)
    with control_plane_tx() as conn:
        conn.execute("DELETE FROM platform.terminal_codes WHERE expires_at < now()")
        conn.execute("""INSERT INTO platform.terminal_codes (code_hash, challenge, user_id, expires_at)
                        VALUES (%s, %s, %s, now() + make_interval(secs => %s))""",
                     (_hash(code), challenge, p.user_id, CODE_SECONDS))
    # Always this computer, never an address someone sent along.
    return RedirectResponse(f"http://127.0.0.1:{port}/?" + urlencode({"code": code, "state": state}), status_code=303)


class Trade(BaseModel, extra="forbid"):
    code: str = Field(min_length=20, max_length=200)
    verifier: str = Field(min_length=43, max_length=128)


@router.post("/v1/terminal/token")
def trade(body: Trade) -> dict:
    with control_plane_tx() as conn:  # gone after one try, right or wrong
        row = conn.execute("""DELETE FROM platform.terminal_codes WHERE code_hash = %s
                              RETURNING challenge, user_id, expires_at > now() AS fresh""",
                           (_hash(body.code),)).fetchone()
    right = hmac.compare_digest(challenge_for(body.verifier), row["challenge"] if row else "")
    if not (row and row["fresh"] and right and _listed(row["user_id"])):
        raise HTTPException(401, "that sign-in can't be used. Start again with: agentplatform login")
    now = int(time.time())
    token = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "sub": row["user_id"], "iat": now, "exp": now + TOKEN_SECONDS},
                       _secret(), algorithm="HS256")
    with control_plane_tx() as conn:
        conn.execute("""INSERT INTO platform.staff_sign_ins (user_id, decision, reason, roles)
                        VALUES (%s, 'allow', 'signed in from a terminal', %s)""", (row["user_id"], ["fde"]))
    return {"token": token, "expires_at": now + TOKEN_SECONDS, "user": row["user_id"]}


def engineer(authorization: str = Header(default="")) -> Principal:
    """Who is calling from a terminal. The staff list is read each time, so taking someone off it works at once."""
    scheme, _, token = authorization.partition(" ")
    try:
        claims = jwt.decode(token, _secret(), algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER,
                            options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        claims = {}
    if scheme.lower() != "bearer" or demo_mode() or not _listed(claims.get("sub", "")):
        raise HTTPException(401, "sign in first with: agentplatform login")
    return Principal(claims["sub"], PLATFORM, frozenset({"fde"}))


def _listed(user_id: str) -> bool:
    ours = staff()
    return ours is not None and any(p.id == user_id and "fde" in p.roles for p in ours.people)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()
