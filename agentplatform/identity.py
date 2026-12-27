"""Identity: who is asking, and what a single agent run may do on their behalf.

* ``Principal`` comes from a signed user token: user, tenant, roles.
* ``RunCredential`` is minted per run. It is short-lived and scoped to one tenant, one user,
  one run and an explicit tool list. Tools trust only this credential for tenant and user,
  so a model cannot talk its way into another tenant by putting an id in its arguments.

Dev uses HS256 with a shared secret. Clients with SSO sign users in through their own IdP (``sso.py``,
ADR 0010), which then issues this same session. Run credentials would move to asymmetric keys.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ISSUER = "agent-platform"
USER_AUDIENCE = "platform-api"
RUN_AUDIENCE = "platform-tools"
RUN_CREDENTIAL_TTL_SECONDS = 300
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


class AuthError(Exception):
    pass


def _secret() -> str:
    from .settings import DEV_SIGNING_SECRET

    return os.environ.get("PLATFORM_SIGNING_SECRET") or DEV_SIGNING_SECRET


def sign_in_key() -> tuple[ec.EllipticCurvePrivateKey, dict]:
    """The key the platform proves itself to identity providers with, and its public half as a JWK (ADR 0025).

    Derived from the signing secret, so there's nothing more to store, and it's replaced along with it.
    """
    raw = HKDF(hashes.SHA256(), length=48, salt=None, info=b"switchyard sign-in key 1").derive(_secret().encode())
    key = ec.derive_private_key(int.from_bytes(raw) % (P256_ORDER - 1) + 1, ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    public = {k: jwk[k] for k in ("kty", "crv", "x", "y")}
    kid = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()[:16]
    return key, public | {"kid": kid, "use": "sig", "alg": "ES256"}


@dataclass(frozen=True)
class Principal:
    user_id: str
    tenant_id: str
    roles: frozenset[str]

    @property
    def is_platform_admin(self) -> bool:
        return "platform_admin" in self.roles

    @property
    def is_fde(self) -> bool:
        """A forward-deployed engineer: sees assigned clients' config and health, not their data."""
        return self.tenant_id == "platform" and "fde" in self.roles

    @property
    def is_platform_staff(self) -> bool:
        return self.is_platform_admin or self.is_fde


@dataclass(frozen=True)
class RunCredential:
    token: str
    run_id: str
    tenant_id: str
    user_id: str
    roles: frozenset[str]
    tools: frozenset[str]
    expires_at: int = field(default=0)
    documents: frozenset[str] | None = None  # the only documents this run may see; None means no extra limit


def issue_user_token(user_id: str, tenant_id: str, roles: list[str], ttl: int = 3600) -> str:
    now = int(time.time())
    return jwt.encode(
        {"iss": ISSUER, "aud": USER_AUDIENCE, "sub": user_id, "tenant": tenant_id,
         "roles": sorted(roles), "iat": now, "exp": now + ttl},
        _secret(), algorithm="HS256",
    )


def verify_user_token(token: str) -> Principal:
    try:
        claims = jwt.decode(token, _secret(), algorithms=["HS256"], audience=USER_AUDIENCE, issuer=ISSUER)
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid user token: {exc}") from exc
    return Principal(claims["sub"], claims["tenant"], frozenset(claims["roles"]))


def mint_run_credential(principal: Principal, tools: set[str], run_id: str | None = None,
                        ttl: int = RUN_CREDENTIAL_TTL_SECONDS,
                        documents: frozenset[str] | None = None) -> RunCredential:
    run_id = run_id or str(uuid.uuid4())
    now = int(time.time())
    exp = now + ttl
    token = jwt.encode(
        {"iss": ISSUER, "aud": RUN_AUDIENCE, "sub": principal.user_id, "tenant": principal.tenant_id,
         "roles": sorted(principal.roles), "run": run_id, "tools": sorted(tools), "iat": now, "exp": exp}
        | ({"docs": sorted(documents)} if documents is not None else {}),
        _secret(), algorithm="HS256",
    )
    return RunCredential(token, run_id, principal.tenant_id, principal.user_id,
                         frozenset(principal.roles), frozenset(tools), exp, documents)


def verify_run_credential(token: str) -> RunCredential:
    try:
        c = jwt.decode(token, _secret(), algorithms=["HS256"], audience=RUN_AUDIENCE, issuer=ISSUER)
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid run credential: {exc}") from exc
    return RunCredential(token, c["run"], c["tenant"], c["sub"], frozenset(c["roles"]),
                         frozenset(c["tools"]), c["exp"], frozenset(c["docs"]) if "docs" in c else None)
