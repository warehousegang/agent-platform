"""Sign-in without an identity provider: an admin's invite link, then a passkey (ADR 0029).

For clients too small to run a provider. An admin makes a link for one person the client lists. Opening it
makes a passkey on that person's device, and from then on the passkey signs them in.

* **The client comes from the stored passkey**, never from anything the browser says. The passkey belongs to the one
  person the link was made for.
* The roles are the ones that person is listed with now. Someone who's no longer listed can't sign in.
* A client with its own provider signs in there and nowhere else: its links and passkeys stop working.
* The link's secret part comes after a #, which browsers don't send, so it's in no server's request log.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import urllib.parse

import psycopg
from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement

from .db import control_plane_tx
from .identity import issue_user_token
from .settings import demo_mode, secure_cookies

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

LINK_DAYS = 7
CHALLENGE_SECONDS = 600
SESSION_SECONDS = 3600
BROWSER_COOKIE = "ap_passkey"
NOT_YOURS = "That didn't work. Ask your administrator for a new link."

# Everyone a client lists, unless the client has its own provider.
PEOPLE = """platform.users u JOIN platform.tenants t ON t.id = u.tenant_id
             AND coalesce(t.config->>'kind', 'client') = 'client'
             AND coalesce(jsonb_typeof(t.config->'sso'), 'null') <> 'object'"""


class PasskeyError(Exception):
    """Why someone can't sign in, in words they may see."""


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def origin(request: Request) -> str:
    """This site's address. A passkey works only at the address it was made at."""
    return (os.environ.get("PLATFORM_PUBLIC_URL") or str(request.base_url)).rstrip("/")


def _site(at: str) -> str:
    return urllib.parse.urlsplit(at).hostname or ""


def _log(conn, tenant_id: str, user_id: str, event: str, reason: str, allowed: bool = True, **result) -> None:
    conn.execute(
        """INSERT INTO platform.audit_events (tenant_id, user_id, event_type, decision, reason, result)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (tenant_id, user_id, event, "allow" if allowed else "deny", reason, json.dumps(result)))


# ---------------------------------------------------------------------------- what an admin does


def people(conn, tenant_id: str) -> list[dict]:
    """Everyone the client lists, and where each one's sign-in stands."""
    return conn.execute(
        f"""SELECT u.id, u.email, u.roles, k.created_at AS passkey_since, k.last_used_at, i.expires_at AS link_until
              FROM {PEOPLE}
              LEFT JOIN platform.passkeys k
                     ON k.tenant_id = u.tenant_id AND k.user_id = u.id AND k.email = lower(u.email)
              LEFT JOIN platform.passkey_invites i
                     ON i.tenant_id = u.tenant_id AND i.user_id = u.id AND i.email = lower(u.email)
                    AND i.ended_at IS NULL AND i.expires_at > now()
             WHERE u.tenant_id = %s ORDER BY u.id""", (tenant_id,)).fetchall()


def _person(conn, tenant_id: str, user_id: str) -> dict:
    row = conn.execute(f"SELECT lower(u.email) AS email FROM {PEOPLE} WHERE u.tenant_id = %s AND u.id = %s",
                       (tenant_id, user_id)).fetchone()
    if row is None:
        raise PasskeyError("This company doesn't list that person, or it signs in through its own provider.")
    return row


def _stop(conn, tenant_id: str, user_id: str) -> int:
    """End this person's open link and passkey."""
    at = (tenant_id, user_id)
    links = conn.execute("""UPDATE platform.passkey_invites SET ended_at = now()
                             WHERE tenant_id = %s AND user_id = %s AND ended_at IS NULL""", at).rowcount
    return links + conn.execute("DELETE FROM platform.passkeys WHERE tenant_id = %s AND user_id = %s", at).rowcount


def invite(tenant_id: str, user_id: str, by: str) -> str:
    """A new link's secret part. It ends the person's old link and passkey, so a lost phone is locked out at once."""
    token = secrets.token_urlsafe(32)
    try:
        with control_plane_tx() as conn:
            person = _person(conn, tenant_id, user_id)
            ended = _stop(conn, tenant_id, user_id)
            conn.execute(
                """INSERT INTO platform.passkey_invites (tenant_id, user_id, email, token_hash, made_by, expires_at)
                   VALUES (%s, %s, %s, %s, %s, now() + make_interval(days => %s))""",
                (tenant_id, user_id, person["email"], _hash(token), by, LINK_DAYS))
            _log(conn, tenant_id, by, "sign_in_link_made", "an admin made a sign-in link", person=user_id,
                 replaced=ended > 0)
    except psycopg.errors.UniqueViolation as exc:
        raise PasskeyError("Someone else just made a link for this person. Try again.") from exc
    return token


def stop(tenant_id: str, user_id: str, by: str) -> None:
    with control_plane_tx() as conn:
        _person(conn, tenant_id, user_id)
        if _stop(conn, tenant_id, user_id):
            _log(conn, tenant_id, by, "sign_in_stopped", "an admin ended this person's link and passkey",
                 person=user_id)


# ---------------------------------------------------------------------------- what the person's browser does


def _ask(conn, challenge: bytes, invite_id: int | None) -> str:
    browser = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM platform.passkey_challenges WHERE expires_at < now()")
    conn.execute("""INSERT INTO platform.passkey_challenges (browser_hash, challenge, invite_id, expires_at)
                    VALUES (%s, %s, %s, now() + make_interval(secs => %s))""",
                 (_hash(browser), challenge, invite_id, CHALLENGE_SECONDS))
    return browser


def _answered(browser: str | None) -> dict:
    """The question this browser was asked. Deleted first, so an answer counts once, right or wrong."""
    with control_plane_tx() as conn:
        row = conn.execute("""DELETE FROM platform.passkey_challenges WHERE browser_hash = %s
                              RETURNING challenge, invite_id, expires_at > now() AS live""",
                           (_hash(browser or ""),)).fetchone()
    if row is None or not row["live"]:
        raise PasskeyError("That took too long, or it was already used. Try again.")
    return row


def _open_invite(conn, where: str, arg) -> dict:
    row = conn.execute(
        f"""SELECT i.id, i.tenant_id, i.user_id, i.email, t.name AS company, u.roles
              FROM {PEOPLE} JOIN platform.passkey_invites i
                ON i.tenant_id = u.tenant_id AND i.user_id = u.id AND i.email = lower(u.email)
             WHERE {where} AND i.ended_at IS NULL AND i.expires_at > now() FOR UPDATE OF i""", (arg,)).fetchone()
    if row is None:
        raise PasskeyError("This link has expired or was already used. Ask your administrator for a new one.")
    return row


def begin_join(token: str, at: str) -> tuple[str, dict]:
    """Whose link this is, and what the browser needs to make a passkey. Opening a link doesn't use it up."""
    with control_plane_tx() as conn:
        who = _open_invite(conn, "i.token_hash = %s", _hash(token))
        options = generate_registration_options(
            rp_id=_site(at), rp_name="Switchyard", user_name=f"{who['email']} ({who['company']})",
            user_id=hashlib.sha256(json.dumps([who["tenant_id"], who["user_id"], who["email"]]).encode()).digest(),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED))
        browser = _ask(conn, options.challenge, who["id"])
    return browser, {"email": who["email"], "company": who["company"], "options": json.loads(options_to_json(options))}


def finish_join(browser: str | None, credential: dict, at: str) -> tuple[str, str, list[str]]:
    asked = _answered(browser)
    if asked["invite_id"] is None:
        raise PasskeyError(NOT_YOURS)
    try:
        made = verify_registration_response(
            credential=credential, expected_challenge=asked["challenge"], expected_rp_id=_site(at),
            expected_origin=at, require_user_verification=True)
    except (WebAuthnException, ValueError, LookupError, TypeError) as exc:
        log.warning("a new passkey was refused: %s", exc)
        raise PasskeyError("Your device's answer couldn't be checked. Open the link again.") from exc
    try:
        with control_plane_tx() as conn:
            who = _open_invite(conn, "i.id = %s", asked["invite_id"])
            _stop(conn, who["tenant_id"], who["user_id"])  # the link is used up
            conn.execute(
                """INSERT INTO platform.passkeys (credential_id, tenant_id, user_id, email, public_key, sign_count,
                                                  last_used_at) VALUES (%s, %s, %s, %s, %s, %s, now())""",
                (made.credential_id, who["tenant_id"], who["user_id"], who["email"], made.credential_public_key,
                 made.sign_count))
            _log(conn, who["tenant_id"], who["user_id"], "passkey_added", "made a passkey from their link")
            _log(conn, who["tenant_id"], who["user_id"], "sign_in", "signed in with their new passkey",
                 method="passkey", roles=sorted(who["roles"]))
    except psycopg.errors.UniqueViolation as exc:  # another client's passkey can't be claimed
        raise PasskeyError(NOT_YOURS) from exc
    return who["user_id"], who["tenant_id"], who["roles"]


def begin_sign_in(at: str) -> tuple[str, dict]:
    options = generate_authentication_options(rp_id=_site(at), user_verification=UserVerificationRequirement.REQUIRED)
    with control_plane_tx() as conn:
        browser = _ask(conn, options.challenge, None)
    return browser, {"options": json.loads(options_to_json(options))}


def finish_sign_in(browser: str | None, credential: dict, at: str) -> tuple[str, str, list[str]]:
    asked = _answered(browser)
    try:
        credential_id = base64url_to_bytes(credential["id"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise PasskeyError(NOT_YOURS) from exc
    refused = None
    with control_plane_tx() as conn:
        key = conn.execute("SELECT * FROM platform.passkeys WHERE credential_id = %s FOR UPDATE",
                           (credential_id,)).fetchone()
        if key is None or asked["invite_id"] is not None:
            raise PasskeyError("This passkey doesn't work here any more. Ask your administrator for a new link.")
        person = conn.execute(f"""SELECT u.roles FROM {PEOPLE}
                                   WHERE u.tenant_id = %s AND u.id = %s AND lower(u.email) = %s""",
                              (key["tenant_id"], key["user_id"], key["email"])).fetchone()
        try:
            used = verify_authentication_response(
                credential=credential, expected_challenge=asked["challenge"], expected_rp_id=_site(at),
                expected_origin=at, credential_public_key=bytes(key["public_key"]),
                credential_current_sign_count=key["sign_count"], require_user_verification=True)
        except (WebAuthnException, ValueError, LookupError, TypeError) as exc:
            log.warning("a passkey sign-in was refused: %s", exc)
            refused = "the passkey's answer couldn't be checked"
        if refused is None and person is None:
            refused = "no longer listed, or the company now signs in through its own provider"
        if refused:
            _log(conn, key["tenant_id"], key["user_id"], "sign_in", refused, allowed=False, method="passkey")
        else:
            conn.execute("UPDATE platform.passkeys SET sign_count = %s, last_used_at = now() WHERE credential_id = %s",
                         (used.new_sign_count, credential_id))
            _log(conn, key["tenant_id"], key["user_id"], "sign_in", "signed in with a passkey", method="passkey",
                 roles=sorted(person["roles"]))
    if refused:  # raised out here, so the log entry is kept
        raise PasskeyError("You can't sign in with this passkey. Ask your administrator.")
    return key["user_id"], key["tenant_id"], person["roles"]


# ---------------------------------------------------------------------------- the pages


class Token(BaseModel, extra="forbid"):
    token: str = Field(min_length=20, max_length=200)


class Answer(BaseModel, extra="forbid"):
    credential: dict


def _open_here() -> None:
    if demo_mode():  # the public demo keeps its one-click sign-in and nothing else
        raise HTTPException(404)


def _question(request: Request, browser: str, body: dict) -> JSONResponse:
    resp = JSONResponse(body, headers={"Cache-Control": "no-store"})
    resp.set_cookie(BROWSER_COOKIE, browser, httponly=True, samesite="strict", path="/passkeys",
                    secure=secure_cookies(request.url.scheme), max_age=CHALLENGE_SECONDS)
    return resp


def _signed_in(request: Request, user_id: str, tenant_id: str, roles: list[str]) -> JSONResponse:
    from .web import COOKIE

    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, issue_user_token(user_id, tenant_id, roles, ttl=SESSION_SECONDS), httponly=True,
                    samesite="lax", secure=secure_cookies(request.url.scheme), max_age=SESSION_SECONDS)
    resp.delete_cookie(BROWSER_COOKIE, path="/passkeys")
    return resp


@router.get("/join", response_class=HTMLResponse)
def join_page(request: Request):
    from .web import templates

    _open_here()
    return templates.TemplateResponse(request, "join.html", {"who": None})


@router.post("/passkeys/join")
def join(body: Token, request: Request):
    _open_here()
    try:
        return _question(request, *begin_join(body.token, origin(request)))
    except PasskeyError as exc:
        raise HTTPException(403, str(exc)) from exc


@router.post("/passkeys/new")
def new_passkey(body: Answer, request: Request, ap_passkey: str | None = Cookie(default=None)):
    _open_here()
    try:
        return _signed_in(request, *finish_join(ap_passkey, body.credential, origin(request)))
    except PasskeyError as exc:
        raise HTTPException(403, str(exc)) from exc


@router.post("/passkeys/start")
def start_sign_in(request: Request):
    _open_here()
    return _question(request, *begin_sign_in(origin(request)))


@router.post("/passkeys/sign-in")
def sign_in(body: Answer, request: Request, ap_passkey: str | None = Cookie(default=None)):
    _open_here()
    try:
        return _signed_in(request, *finish_sign_in(ap_passkey, body.credential, origin(request)))
    except PasskeyError as exc:
        raise HTTPException(403, str(exc)) from exc
