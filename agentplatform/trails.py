"""Who may read what a run saw and did.

A run acts with one user's roles, so its trail can hold text only those roles may read. The page
and the API both load trails here, so they apply one rule: the content of a run (task, tool inputs,
results, reasons, output) is shown only to a viewer whose current roles cover every role the run
used. Anyone else in the same client still sees that the run happened, its status and each decision.

Tenancy is separate and comes first: callers pass a ``tenant_tx`` connection, so another client's
run is simply missing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from .identity import Principal

CONTENT_FIELDS = ("reason", "input", "result")


def viewer_roles(conn, p: Principal) -> frozenset[str]:
    """Same rule as a run: declared roles from the control plane, which a session can only narrow."""
    user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (p.user_id,)).fetchone()
    return frozenset(user["roles"]) & p.roles if user else frozenset()


def covers(viewer: frozenset[str], run_roles: Iterable[str] | None) -> bool:
    """Fails closed: a run whose roles are unknown or empty shows its content to nobody."""
    return bool(run_roles) and set(run_roles) <= viewer


def hide_run_content(run: dict, viewer: frozenset[str]) -> dict:
    """Replace the run's roles with a flag, and drop its stop reason if the viewer may not read it."""
    visible = covers(viewer, run.pop("roles"))
    return {**run, "content_hidden": not visible, "stop_reason": run["stop_reason"] if visible else None}


def load_trail(conn, p: Principal, run_id: str) -> tuple[dict, list[dict]] | None:
    """One run and its audit events, or None if this client has no such run (or the id is malformed)."""
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        return None
    run = conn.execute(
        """SELECT id::text, agent, user_id, status, stop_reason, tokens_used, cost_usd::float, roles
             FROM platform.runs WHERE id = %s""", (rid,)).fetchone()
    if run is None:
        return None
    run = hide_run_content(run, viewer_roles(conn, p))
    events = conn.execute(
        """SELECT id, event_type, tool, decision, reason, input, result, tokens, cost_usd::float, created_at
             FROM platform.audit_events WHERE run_id = %s ORDER BY id""", (rid,)).fetchall()
    for e in events:
        e["content_hidden"] = run["content_hidden"]
        if run["content_hidden"]:
            e.update(dict.fromkeys(CONTENT_FIELDS))
    return run, events
