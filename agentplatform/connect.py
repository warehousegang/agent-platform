"""Connecting a client's own identity provider from the site: an engineer asks, an admin approves (ADR 0026).

Whoever decides which provider signs a client's staff in could let themselves in as that client. So an
engineer's request changes nothing until someone with the admin role approves it, and both steps go in the
client's append-only log.
"""

from __future__ import annotations

import json

import psycopg
from pydantic import ValidationError

from .config import SSOConfig, TenantConfig, _issuer_key, config_hash
from .db import control_plane_tx
from .onboarding import Refused

ADDED_HERE = """EXISTS (SELECT 1 FROM platform.audit_events a
                         WHERE a.tenant_id = t.id AND a.event_type = 'client_added')"""


def role_sets(cfg: TenantConfig) -> list[tuple[str, ...]]:
    """The combinations of roles this client's people have, widest first. Each can have a group at the provider."""
    return sorted({tuple(sorted(u.roles)) for u in cfg.users}, key=lambda r: (-len(r), r))


def field(roles: tuple[str, ...]) -> str:
    return "group:" + "+".join(roles)


def status(conn, tenant_id: str) -> dict:
    """What the client's page shows: whether this can be set up here, and the request that's waiting."""
    row = conn.execute(f"SELECT {ADDED_HERE} AS here FROM platform.tenants t WHERE id = %s", (tenant_id,)).fetchone()
    waiting = conn.execute(
        """SELECT sso, requested_by, requested_at FROM platform.sso_requests
            WHERE tenant_id = %s AND decision IS NULL""", (tenant_id,)).fetchone()
    last = conn.execute(
        """SELECT decision, decided_by FROM platform.sso_requests
            WHERE tenant_id = %s AND decision IN ('approved', 'declined') ORDER BY id DESC LIMIT 1""",
        (tenant_id,)).fetchone()
    return {"here": row["here"], "waiting": waiting, "declined_by": last["decided_by"]
            if last and last["decision"] == "declined" and not waiting else None}


def waiting(conn) -> list[dict]:
    """Every request an admin hasn't decided."""
    return conn.execute(
        """SELECT r.id, r.tenant_id, t.name, r.sso, r.requested_by, r.requested_at, t.config->'sso'->>'issuer' AS now
             FROM platform.sso_requests r JOIN platform.tenants t ON t.id = r.tenant_id
            WHERE r.decision IS NULL ORDER BY r.id""").fetchall()


def _lock(conn, tenant_id: str) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('client:' || %s, 0))", (tenant_id,))


def _check_free(conn, tenant_id: str, issuer: str) -> None:
    """The issuer decides whose session a token becomes, so it belongs to one client or to staff, never two."""
    from .staff import staff

    ours = staff()
    taken = conn.execute("""SELECT 1 FROM platform.tenants
                             WHERE id <> %s AND lower(rtrim(config->'sso'->>'issuer', '/')) = %s""",
                         (tenant_id, _issuer_key(issuer))).fetchone()
    if taken or (ours and _issuer_key(ours.sso.issuer) == _issuer_key(issuer)):
        raise Refused(["That provider address is already in use here. Each company needs its own."])


def _log(conn, tenant_id: str, user_id: str, event: str, sso: dict) -> None:
    conn.execute("INSERT INTO platform.audit_events (tenant_id, user_id, event_type, result) VALUES (%s, %s, %s, %s)",
                 (tenant_id, user_id, event, json.dumps({k: sso[k] for k in ("issuer", "client_id", "role_map")})))


def ask(cfg: TenantConfig, issuer: str, client_id: str, groups: dict[str, str], by: str) -> None:
    """Record an engineer's request. ``groups`` is the form's group name for each combination of roles."""
    from .sso import SSOError, discover

    role_map: dict[str, list[str]] = {}
    for roles in role_sets(cfg):
        if name := groups.get(field(roles), "").strip():
            role_map[name] = sorted({*role_map.get(name, []), *roles})
    problems = []
    if not client_id.strip():
        problems.append("Give the client ID that the provider shows for this app.")
    if not role_map:
        problems.append("Name at least one group. Someone in none of them can't sign in.")
    if any(len(name) > 200 for name in role_map):
        problems.append("A group name can have up to 200 characters.")
    try:
        sso = SSOConfig(issuer=issuer.strip(), client_id=client_id.strip() or "x", role_map=role_map)
    except ValidationError as exc:
        what = {"issuer": "The provider's address must start with https:// and have nothing after a ? or #.",
                "client_id": "The client ID is too long."}
        raise Refused([*problems, *(what[e["loc"][0]] for e in exc.errors())]) from exc
    if problems:
        raise Refused(problems)
    with control_plane_tx() as conn:  # before anything is fetched; approving checks it again
        if not status(conn, cfg.id)["here"]:
            raise Refused(["This client is managed by its file in tenants/. Add its sign-in there."])
        _check_free(conn, cfg.id, sso.issuer)
    try:
        discover(sso.issuer)
    except SSOError as exc:
        raise Refused([f"That address didn't work: {exc}. Copy it exactly as the provider shows it."]) from exc
    with control_plane_tx() as conn:
        _lock(conn, cfg.id)
        conn.execute("""UPDATE platform.sso_requests SET decision = 'replaced', decided_by = %s, decided_at = now()
                         WHERE tenant_id = %s AND decision IS NULL""", (by, cfg.id))
        conn.execute("INSERT INTO platform.sso_requests (tenant_id, sso, requested_by) VALUES (%s, %s, %s)",
                     (cfg.id, sso.model_dump_json(), by))
        _log(conn, cfg.id, by, "sign_in_requested", sso.model_dump())


def decide(request_id: int, approve: bool, by: str) -> str:
    """Approve or decline one request, exactly as it was shown. Returns the client's id."""
    try:
        with control_plane_tx() as conn:
            row = conn.execute("SELECT tenant_id FROM platform.sso_requests WHERE id = %s", (request_id,)).fetchone()
            if row is None:
                raise Refused(["That request doesn't exist."])
            _lock(conn, row["tenant_id"])
            done = conn.execute(
                """UPDATE platform.sso_requests SET decision = %s, decided_by = %s, decided_at = now()
                    WHERE id = %s AND decision IS NULL RETURNING tenant_id, sso""",
                ("approved" if approve else "declined", by, request_id)).fetchone()
            if done is None:
                raise Refused(["That request was already decided, or a newer one replaced it. Look again."])
            tenant_id, sso = done["tenant_id"], done["sso"]
            if approve:
                _check_free(conn, tenant_id, sso["issuer"])
                stored = conn.execute("SELECT config FROM platform.tenants WHERE id = %s", (tenant_id,)).fetchone()
                cfg = TenantConfig.model_validate({**stored["config"], "sso": sso, "users": []})
                conn.execute("""UPDATE platform.tenants SET config = %s, config_hash = %s, updated_at = now()
                                 WHERE id = %s""", (json.dumps(cfg.public_json()), config_hash(cfg), tenant_id))
            _log(conn, tenant_id, by, "sign_in_connected" if approve else "sign_in_declined", sso)
    except psycopg.errors.UniqueViolation as exc:  # another client took the provider at the same moment
        raise Refused(["That provider address is already in use here. Each company needs its own."]) from exc
    return tenant_id
