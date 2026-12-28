"""Production entrypoint (Railway, or anything that sets $PORT).

    python -m agentplatform.serve

Refuses to start unless the deployment is safe:

* The signing secret is set, isn't the dev default, and is at least 32 characters.
* The runtime database role is not a superuser and cannot bypass row-level security. Pointing
  DATABASE_URL at the owner account by mistake would silently turn tenancy off, so this is
  checked against the live database, not assumed.
* If staff sign-in is set up, its settings are complete and no client uses the same identity provider.

If DATABASE_URL isn't set, the runtime connection is derived from OWNER_DATABASE_URL with the
``app_runtime`` role and APP_RUNTIME_PASSWORD, and that password is applied to the role.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
from psycopg import sql

from .settings import DEV_SIGNING_SECRET, demo_mode


class UnsafeConfig(RuntimeError):
    pass


def check_signing_secret() -> None:
    secret = os.environ.get("PLATFORM_SIGNING_SECRET", "")
    if not secret or secret == DEV_SIGNING_SECRET or len(secret) < 32:
        raise UnsafeConfig("PLATFORM_SIGNING_SECRET must be set to a random value of at least 32 characters")


def check_staff() -> None:
    from .sso import SSOError, party_by_issuer
    from .staff import StaffError, staff

    try:
        if ours := staff():
            party_by_issuer(ours.sso.issuer)
    except (StaffError, SSOError) as exc:
        raise UnsafeConfig(str(exc)) from exc


def check_runtime_role(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        user, superuser, bypass = conn.execute(
            "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
    if superuser or bypass:
        raise UnsafeConfig(f"runtime role '{user}' can bypass row-level security; "
                           "DATABASE_URL must use the app_runtime role, not the owner")


def runtime_dsn_from_owner(owner_dsn: str, password: str, role: str = "app_runtime") -> str:
    parts = urlsplit(owner_dsn)
    host = parts.netloc.rsplit("@", 1)[-1] if "@" in parts.netloc else ""  # host may live in ?host=
    return urlunsplit(parts._replace(netloc=f"{role}:{quote(password, safe='')}@{host}"))


@contextmanager
def _one_at_a_time(owner: str) -> Iterator[None]:
    """Copies of the app that start together take turns, or all but one fail on the same schema change (ADR 0031).

    Postgres lets go of the lock when its connection ends, so a copy that dies here doesn't hold up the next.
    """
    with psycopg.connect(owner, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(hashtextextended('switchyard start', 0))")
        yield


def prepare() -> None:
    check_signing_secret()
    owner = os.environ.get("OWNER_DATABASE_URL")
    if not owner:
        raise UnsafeConfig("OWNER_DATABASE_URL is not set")
    with _one_at_a_time(owner):
        _prepare_database(owner)


def _prepare_database(owner: str) -> None:
    from .db import apply_schema

    apply_schema()
    if not os.environ.get("DATABASE_URL"):
        password = os.environ.get("APP_RUNTIME_PASSWORD", "")
        if len(password) < 16:
            raise UnsafeConfig("set APP_RUNTIME_PASSWORD (16+ characters) or DATABASE_URL")
        with psycopg.connect(owner, autocommit=True) as conn:
            conn.execute(sql.SQL("ALTER ROLE app_runtime PASSWORD {}").format(sql.Literal(password)))
        os.environ["DATABASE_URL"] = runtime_dsn_from_owner(owner, password)
    check_runtime_role(os.environ["DATABASE_URL"])
    check_staff()
    if demo_mode():
        from .demo import seed_demo
        from .sample_history import add_sample_history

        seed_demo()
        add_sample_history()


def main() -> int:
    import uvicorn

    try:
        prepare()
    except UnsafeConfig as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        return 1
    uvicorn.run("agentplatform.api:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips="*")
    return 0


if __name__ == "__main__":
    sys.exit(main())
