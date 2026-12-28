"""Single sign-on: each client's users sign in through that client's own identity provider (OIDC).

ADR 0010. The flow is the authorization code flow with PKCE, state and nonce:

1. ``/sso/{tenant}/login`` stores a flow (state, nonce, PKCE verifier) server-side, bound to the
   browser by an HttpOnly cookie, and sends the user to the tenant's IdP.
2. The IdP sends the user back to ``/sso/callback`` with a code. The flow is consumed (single
   use), the code is exchanged at the IdP's token endpoint, and the ID token is verified:
   signature against the IdP's JWKS (RS256 or ES256 only), issuer, audience, expiry and nonce.
3. **The tenant comes from the issuer that signed the token**, looked up in the control plane,
   and must also be the tenant the flow started for. Nothing the browser sends picks the tenant.
4. The user must be declared in that tenant's YAML (matched on the token's email). Roles are the
   IdP groups mapped through ``sso.role_map``, intersected with the user's declared roles, so the
   IdP can narrow access but never grant more than the control plane allows. Unknown groups map
   to nothing. No roles means no sign-in.
5. The platform's normal user session is issued (``identity.issue_user_token``), so the rest of
   the app is unchanged.

The client secret is read from the environment variable the YAML names. It is never stored. Where no secret is
named, the platform signs a short statement instead, and the IdP checks it with the public key at ``/sso/keys``.

The platform's own staff sign in the same way, as ``platform`` (``staff.py``, ADR 0025).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import jwt
from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import RedirectResponse
from psycopg.types.json import Jsonb

from .config import SSOConfig, TenantConfig, check_provider_url
from .db import control_plane_tx
from .identity import issue_user_token, sign_in_key
from .settings import demo_mode, secure_cookies
from .staff import PLATFORM, StaffError, staff

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

ALLOWED_ALGORITHMS = ("RS256", "ES256")  # asymmetric only: never none, never HS*
FLOW_TTL_SECONDS = 600
CLOCK_LEEWAY_SECONDS = 30
SESSION_TTL_SECONDS = 3600
HTTP_TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 1_000_000
DISCOVERY_TTL_SECONDS = 3600
BROWSER_COOKIE = "ap_sso"
TENANT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


class SSOError(Exception):
    """The sign-in is refused. The message is safe to show the user."""

    status = 400


class SSORefused(SSOError):
    status = 403


class SSOUnavailable(SSOError):
    """Server-side configuration or IdP problem (missing secret, IdP unreachable)."""

    status = 503


# ---------------------------------------------------------------------------- IdP metadata


@dataclass(frozen=True)
class Provider:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    offers_groups: bool = False  # it has a "groups" scope, as Okta does


_lock = threading.Lock()
_providers: dict[str, tuple[Provider, float]] = {}
_jwks: dict[str, jwt.PyJWKClient] = {}


def reset_caches() -> None:
    with _lock:
        _providers.clear()
        _jwks.clear()


def _why(exc: urllib.error.HTTPError, sent: bytes) -> str:
    """The provider's own reason, for our log. Anything we sent it is taken out, in case it's repeated there."""
    try:
        doc = json.loads(exc.read(MAX_RESPONSE_BYTES))
        said = f"{doc.get('error')}: {doc.get('error_description')}"
    except (ValueError, AttributeError, OSError):
        return f"HTTP {exc.code}, no reason given"
    for _, value in urllib.parse.parse_qsl(sent.decode()):
        if len(value) >= 8:
            said = said.replace(value, "[removed]")
    return repr(said[:300])  # one line, whatever it holds


def _http_json(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310 (URL is validated)
            body = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if data is not None and 400 <= exc.code < 500:  # the token endpoint refused the code
            log.warning("%s refused the sign-in: %s", url, _why(exc, data))
            raise SSOError("the identity provider didn't accept this sign-in") from exc
        raise SSOUnavailable("the identity provider is unavailable") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise SSOUnavailable("the identity provider is unavailable") from exc
    if len(body) > MAX_RESPONSE_BYTES:
        raise SSOUnavailable("the identity provider sent an oversized response")
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise SSOUnavailable("the identity provider sent a malformed response") from exc
    if not isinstance(doc, dict):
        raise SSOUnavailable("the identity provider sent a malformed response")
    return doc


def discover(issuer: str) -> Provider:
    """The IdP's endpoints from its discovery document, cached for an hour."""
    with _lock:
        hit = _providers.get(issuer)
        if hit and time.monotonic() - hit[1] < DISCOVERY_TTL_SECONDS:
            return hit[0]
    doc = _http_json(issuer.rstrip("/") + "/.well-known/openid-configuration")
    if doc.get("issuer") != issuer:
        raise SSOUnavailable("the identity provider's discovery document names a different issuer")
    try:
        provider = Provider(issuer, *(check_provider_url(str(doc[k]), k) for k in
                                      ("authorization_endpoint", "token_endpoint", "jwks_uri")),
                            offers_groups="groups" in (doc.get("scopes_supported") or []))
    except (KeyError, ValueError) as exc:
        raise SSOUnavailable("the identity provider's discovery document is incomplete") from exc
    with _lock:
        _providers[issuer] = (provider, time.monotonic())
    return provider


def _jwks_client(jwks_uri: str) -> jwt.PyJWKClient:
    with _lock:
        if jwks_uri not in _jwks:
            _jwks[jwks_uri] = jwt.PyJWKClient(jwks_uri, cache_keys=True, lifespan=300,
                                              timeout=HTTP_TIMEOUT_SECONDS)
        return _jwks[jwks_uri]


def client_secret(sso: SSOConfig) -> str | None:
    if sso.client_secret_env is None:
        return None
    value = os.environ.get(sso.client_secret_env, "")
    if not value:
        raise SSOUnavailable(f"client secret {sso.client_secret_env} is not set")
    return value


# ---------------------------------------------------------------------------- verification


def map_roles(role_map: dict[str, list[str]], groups: object) -> set[str]:
    """IdP groups -> platform roles. Unknown groups, or a groups claim that isn't a list, grant nothing."""
    if not isinstance(groups, list):
        return set()
    return {role for g in groups if isinstance(g, str) for role in role_map.get(g, [])}


def unverified_issuer(id_token: str) -> str:
    """Only used to find which tenant's keys to verify with. Trusted after ``verify_id_token``."""
    try:
        iss = jwt.decode(id_token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError as exc:
        raise SSOError("the ID token is malformed") from exc
    if not isinstance(iss, str) or not iss:
        raise SSOError("the ID token names no issuer")
    return iss


def verify_id_token(id_token: str, sso: SSOConfig, nonce: str) -> dict:
    """Check signature (JWKS), algorithm, issuer, audience, expiry and nonce. Returns the claims."""
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise SSOError("the ID token is malformed") from exc
    alg = header.get("alg")
    if alg not in ALLOWED_ALGORITHMS:  # checked before any key lookup: none and HS* never get further
        raise SSOError("the ID token's signing algorithm isn't allowed")
    provider = discover(sso.issuer)
    try:
        signing_key = _jwks_client(provider.jwks_uri).get_signing_key_from_jwt(id_token)
    except jwt.PyJWKClientConnectionError as exc:
        raise SSOUnavailable("the identity provider's keys are unavailable") from exc
    except jwt.PyJWTError as exc:
        raise SSOError("the ID token wasn't signed by this client's identity provider") from exc
    if signing_key.algorithm_name and signing_key.algorithm_name != alg:
        raise SSOError("the ID token's algorithm doesn't match its key")
    try:
        claims = jwt.decode(
            id_token, signing_key.key, algorithms=[alg], audience=sso.client_id, issuer=sso.issuer,
            leeway=CLOCK_LEEWAY_SECONDS, options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"]})
    except jwt.ExpiredSignatureError as exc:
        raise SSOError("the ID token has expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise SSOError("the ID token is for a different application") from exc
    except jwt.InvalidIssuerError as exc:
        raise SSOError("the ID token is from a different identity provider") from exc
    except jwt.PyJWTError as exc:
        raise SSOError("the ID token isn't valid") from exc
    aud = claims["aud"]
    if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != sso.client_id:
        raise SSOError("the ID token is for a different application")
    if not isinstance(claims["nonce"], str) or not hmac.compare_digest(claims["nonce"], nonce):
        raise SSOError("the ID token doesn't belong to this sign-in")
    return claims


# ---------------------------------------------------------------------------- control plane


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _tenant_with_sso(conn, where: str, arg: str) -> TenantConfig | None:
    row = conn.execute(
        f"""SELECT config FROM platform.tenants
             WHERE coalesce(config->>'kind', 'client') = 'client' AND config ? 'sso'
               AND jsonb_typeof(config->'sso') = 'object' AND {where}""", (arg,)).fetchone()
    return TenantConfig.model_validate({**row["config"], "users": []}) if row else None


def tenant_by_id(tenant_id: str) -> TenantConfig | None:
    with control_plane_tx() as conn:
        return _tenant_with_sso(conn, "id = %s", tenant_id)


def tenant_by_issuer(issuer: str) -> TenantConfig | None:
    """The one tenant whose identity provider this is. Issuers are unique across tenants."""
    with control_plane_tx() as conn:
        return _tenant_with_sso(conn, "config->'sso'->>'issuer' = %s", issuer)


def any_tenant_has_sso() -> bool:
    with control_plane_tx() as conn:
        return conn.execute(
            """SELECT 1 FROM platform.tenants WHERE coalesce(config->>'kind', 'client') = 'client'
                 AND jsonb_typeof(config->'sso') = 'object' LIMIT 1""").fetchone() is not None


@dataclass(frozen=True)
class Flow:
    tenant_id: str
    nonce: str
    code_verifier: str
    redirect_uri: str


def _start_flow(tenant_id: str, redirect_uri: str) -> tuple[str, str, Flow]:
    state, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    flow = Flow(tenant_id, secrets.token_urlsafe(32), secrets.token_urlsafe(48), redirect_uri)
    with control_plane_tx() as conn:
        conn.execute("DELETE FROM platform.sso_flows WHERE expires_at < now()")
        conn.execute(
            """INSERT INTO platform.sso_flows
                 (state_hash, tenant_id, nonce, code_verifier, browser_hash, redirect_uri, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
            (_hash(state), tenant_id, flow.nonce, flow.code_verifier, _hash(browser), redirect_uri,
             FLOW_TTL_SECONDS))
    return state, browser, flow


def _consume_flow(state: str, browser: str | None) -> Flow:
    """Single use: the flow is deleted whether or not the rest of the sign-in succeeds."""
    with control_plane_tx() as conn:
        row = conn.execute(
            """DELETE FROM platform.sso_flows WHERE state_hash = %s
               RETURNING tenant_id, nonce, code_verifier, browser_hash, redirect_uri, expires_at > now() AS live""",
            (_hash(state),)).fetchone()
    if row is None or not row["live"]:
        raise SSOError("this sign-in link has expired or was already used; start again")
    if not browser or not hmac.compare_digest(row["browser_hash"], _hash(browser)):
        raise SSOError("this sign-in was started in a different browser; start again")
    return Flow(row["tenant_id"], row["nonce"], row["code_verifier"], row["redirect_uri"])


def _declared_user(tenant_id: str, email: str) -> dict | None:
    with control_plane_tx() as conn:
        return conn.execute(
            "SELECT id, roles FROM platform.users WHERE tenant_id = %s AND lower(email) = %s",
            (tenant_id, email.lower())).fetchone()


# ---------------------------------------------------------------------------- clients and staff


@dataclass(frozen=True)
class Party:
    """Whoever signs in through one provider: a client, or the platform's own staff."""

    id: str
    sso: SSOConfig


def _staff():
    try:
        return staff()
    except StaffError as exc:  # the start refuses this too, see serve.py
        raise SSOUnavailable("staff sign-in isn't set up correctly") from exc


def party_by_id(party_id: str) -> Party | None:
    if party_id == PLATFORM:
        ours = _staff()
        return Party(PLATFORM, ours.sso) if ours else None
    cfg = tenant_by_id(party_id)
    return Party(cfg.id, cfg.sso) if cfg and cfg.sso else None


def party_by_issuer(issuer: str) -> Party | None:
    ours, cfg = _staff(), tenant_by_issuer(issuer)
    if ours is None or ours.sso.issuer != issuer:
        return Party(cfg.id, cfg.sso) if cfg and cfg.sso else None
    if cfg is not None:  # refused when a client is added, but staff settings can change after that
        raise SSOUnavailable("a client uses the same identity provider as platform staff")
    return Party(PLATFORM, ours.sso)


def _listed_user(party_id: str, email: str) -> dict | None:
    if party_id != PLATFORM:
        return _declared_user(party_id, email)
    person = _staff().person(email)
    return {"id": person.id, "roles": person.roles} if person else None


# ---------------------------------------------------------------------------- the sign-in


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _signed_statement(provider: Provider, sso: SSOConfig) -> str:
    """Proof that this is the platform (private_key_jwt): for this provider only, once, for a minute."""
    key, public = sign_in_key()
    now = int(time.time())
    return jwt.encode({"iss": sso.client_id, "sub": sso.client_id, "aud": provider.token_endpoint, "iat": now,
                       "exp": now + 60, "jti": secrets.token_urlsafe(16)},
                      key, algorithm="ES256", headers={"kid": public["kid"]})


def _exchange_code(provider: Provider, sso: SSOConfig, code: str, flow: Flow) -> str:
    q = urllib.parse.quote
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": flow.redirect_uri,
            "code_verifier": flow.code_verifier}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    secret = client_secret(sso)
    if secret is None:
        form |= {"client_id": sso.client_id, "client_assertion": _signed_statement(provider, sso),
                 "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"}
    else:
        basic = base64.b64encode(f"{q(sso.client_id, safe='')}:{q(secret, safe='')}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    tokens = _http_json(provider.token_endpoint, urllib.parse.urlencode(form).encode(), headers)
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str):
        raise SSOError("the identity provider sent no ID token")
    return id_token


def complete_sign_in(code: str, flow: Flow) -> tuple[str, str, list[str]]:
    """Code -> verified (user_id, tenant_id, roles). Raises SSOError on any doubt."""
    started_for = party_by_id(flow.tenant_id)
    if started_for is None:
        raise SSOError("single sign-on is no longer set up for this client")
    id_token = _exchange_code(discover(started_for.sso.issuer), started_for.sso, code, flow)

    # The tenant is whichever tenant owns the issuer, verified with THAT tenant's keys and client id.
    owner = party_by_issuer(unverified_issuer(id_token))
    if owner is None:
        raise SSORefused("the ID token is from an identity provider no client uses")
    claims = verify_id_token(id_token, owner.sso, flow.nonce)
    if owner.id != started_for.id:
        raise SSORefused("the ID token was signed by a different client's identity provider")

    email = claims.get("email")
    if not isinstance(email, str) or "@" not in email:
        raise SSORefused("the identity provider didn't share an email address")
    if "email_verified" in claims and claims["email_verified"] is not True:
        raise SSORefused("the identity provider says this email address isn't verified")
    user = _listed_user(owner.id, email)
    if user is None:
        raise SSORefused("this account isn't set up for this client; ask your administrator")
    roles = set(user["roles"])
    if owner.id != PLATFORM or owner.sso.role_map:  # staff may leave groups out: they're all listed by hand
        roles &= map_roles(owner.sso.role_map, claims.get(owner.sso.groups_claim))
    if not roles:
        raise SSORefused("your identity provider groups don't grant any role here")
    return user["id"], owner.id, sorted(roles)


def callback_url(request: Request) -> str:
    base = os.environ.get("PLATFORM_PUBLIC_URL", "").rstrip("/")
    return f"{base}/sso/callback" if base else str(request.url_for("sso_callback"))


def _closed_in_demo() -> None:
    if demo_mode():  # the public demo keeps its one-click sign-in and nothing else
        raise HTTPException(404)


@router.get("/sso/keys")
def sso_keys() -> dict:
    """The platform's public key, for identity providers to check its signature with."""
    _closed_in_demo()
    return {"keys": [sign_in_key()[1]]}


@router.get("/sso/start")
def sso_start(tenant: str = ""):
    """The login page's form: company id -> that company's sign-in. Only ever redirects on-site."""
    _closed_in_demo()
    tenant = tenant.strip().lower()
    if not TENANT_ID.match(tenant):
        raise HTTPException(404, "single sign-on isn't set up for this client")
    return RedirectResponse(f"/sso/{tenant}/login", status_code=303)


@router.get("/sso/{tenant_id}/login")
def sso_login(tenant_id: str, request: Request):
    _closed_in_demo()
    try:
        cfg = party_by_id(tenant_id) if TENANT_ID.match(tenant_id) else None
        if cfg is None:  # unknown and not-configured look the same
            raise HTTPException(404, "single sign-on isn't set up for this client")
        client_secret(cfg.sso)  # fail here, before sending anyone to the IdP
        provider = discover(cfg.sso.issuer)
    except SSOUnavailable as exc:
        log.warning("sso login unavailable for %s: %s", tenant_id, exc)
        raise HTTPException(503, "sign-in through your identity provider isn't available right now") from exc
    state, browser, flow = _start_flow(cfg.id, callback_url(request))
    scopes = [*cfg.sso.scopes, *(["groups"] if provider.offers_groups and "groups" not in cfg.sso.scopes else [])]
    params = urllib.parse.urlencode({
        "response_type": "code", "client_id": cfg.sso.client_id, "redirect_uri": flow.redirect_uri,
        "scope": " ".join(scopes), "state": state, "nonce": flow.nonce,
        "code_challenge": _pkce_challenge(flow.code_verifier), "code_challenge_method": "S256"})
    sep = "&" if urllib.parse.urlsplit(provider.authorization_endpoint).query else "?"
    resp = RedirectResponse(provider.authorization_endpoint + sep + params, status_code=303)
    resp.set_cookie(BROWSER_COOKIE, browser, httponly=True, samesite="lax", path="/sso",
                    secure=secure_cookies(request.url.scheme), max_age=FLOW_TTL_SECONDS)
    return resp


def _audit_sign_in(tenant_id: str, user_id: str, allowed: bool, reason: str, roles=()) -> None:
    """Every SSO outcome for a known client goes in that client's append-only audit table. Staff have their own."""
    from .db import tenant_tx

    try:
        if tenant_id == PLATFORM:  # staff belong to no client, so they have a log of their own
            with control_plane_tx() as conn:
                conn.execute("""INSERT INTO platform.staff_sign_ins (user_id, decision, reason, roles)
                                VALUES (%s, %s, %s, %s)""", (user_id, "allow" if allowed else "deny",
                                                                reason[:300], sorted(roles)))
            return
        with tenant_tx(tenant_id) as conn:
            conn.execute(
                """INSERT INTO platform.audit_events (user_id, event_type, decision, reason, result)
                   VALUES (%s, 'sign_in', %s, %s, %s)""",
                (user_id, "allow" if allowed else "deny", reason[:300],
                 Jsonb({"method": "sso", "roles": sorted(roles)})))
    except Exception:  # never let auditing turn a refusal into a 500; it is still logged
        log.exception("could not audit sso sign-in for %s", tenant_id)


@router.get("/sso/callback", name="sso_callback")
def sso_callback(request: Request, code: str = "", state: str = "", error: str = "",
                 ap_sso: str | None = Cookie(default=None), ap_next: str | None = Cookie(default=None)):
    from .terminal import NEXT, NEXT_COOKIE
    from .web import COOKIE

    _closed_in_demo()
    flow = None
    try:
        if not state:
            raise SSOError("the sign-in response is missing its state")
        flow = _consume_flow(state, ap_sso)
        if error or not code:
            raise SSOError("your identity provider didn't complete the sign-in")
        user_id, tenant_id, roles = complete_sign_in(code, flow)
    except SSOError as exc:
        log.warning("sso sign-in refused: %s", exc)
        if flow is not None:  # the client is known once a real flow was consumed
            _audit_sign_in(flow.tenant_id, "unknown", False, str(exc))
        raise HTTPException(exc.status, str(exc)) from exc
    log.info("sso sign-in: user %s tenant %s roles %s", user_id, tenant_id, roles)
    _audit_sign_in(tenant_id, user_id, True, "signed in through their identity provider", roles)
    after = ap_next if tenant_id == PLATFORM and NEXT.match(ap_next or "") else "/"  # a terminal that's waiting
    resp = RedirectResponse(after, status_code=303)
    resp.set_cookie(COOKIE, issue_user_token(user_id, tenant_id, roles, ttl=SESSION_TTL_SECONDS),
                    httponly=True, samesite="lax", secure=secure_cookies(request.url.scheme),
                    max_age=SESSION_TTL_SECONDS)
    resp.delete_cookie(BROWSER_COOKIE, path="/sso")
    resp.delete_cookie(NEXT_COOKIE, path="/sso")
    return resp
