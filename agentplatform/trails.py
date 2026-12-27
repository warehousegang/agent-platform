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
# The title of the first document a run read, for a query over ``platform.runs r``. Content: pass the row
# through ``hide_run_content``.
DOCUMENT_READ = """(SELECT e.result->'document'->>'title' FROM platform.audit_events e
                    WHERE e.run_id = r.id AND e.tool = 'read_document' AND e.result->>'status' = 'ok'
                    ORDER BY e.id LIMIT 1)"""


def viewer_roles(conn, p: Principal) -> frozenset[str]:
    """Same rule as a run: declared roles from the control plane, which a session can only narrow."""
    user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (p.user_id,)).fetchone()
    return frozenset(user["roles"]) & p.roles if user else frozenset()


def covers(viewer: frozenset[str], run_roles: Iterable[str] | None) -> bool:
    """Fails closed: a run whose roles are unknown or empty shows its content to nobody."""
    return bool(run_roles) and set(run_roles) <= viewer


def hide_run_content(run: dict, viewer: frozenset[str]) -> dict:
    """Replace the run's roles with a flag, and drop what came from its content if the viewer may not read it."""
    visible = covers(viewer, run.pop("roles"))
    hidden = {} if visible else {k: None for k in ("stop_reason", "document", "saved") if k in run}
    return {**run, **hidden, "content_hidden": not visible}


def load_trail(conn, p: Principal, run_id: str) -> tuple[dict, list[dict]] | None:
    """One run and its audit events, or None if this client has no such run (or the id is malformed)."""
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        return None
    run = conn.execute(
        """SELECT id::text, agent, user_id, status, stop_reason, tokens_used, cost_usd::float, roles,
                  sample, started_at, extract(epoch FROM ended_at - started_at)::float AS duration_s
             FROM platform.runs WHERE id = %s""", (rid,)).fetchone()
    if run is None:
        return None
    run = hide_run_content(run, viewer_roles(conn, p))
    events = conn.execute(
        """SELECT id, user_id, event_type, tool, decision, reason, input, result, tokens, cost_usd::float, created_at
             FROM platform.audit_events WHERE run_id = %s ORDER BY id""", (rid,)).fetchall()
    for e in events:
        e["content_hidden"] = run["content_hidden"]
        if run["content_hidden"]:
            e.update(dict.fromkeys(CONTENT_FIELDS))
    return run, events


def recent_runs(conn, viewer: frozenset[str], limit: int = 20) -> list[dict]:
    """A client's newest runs, with the document each one read and the contact it saved.

    Both come from the run's log, so they follow the same rule as the rest of its content.
    """
    rows = conn.execute(
        f"""SELECT r.id::text, r.agent, r.user_id, r.status, r.stop_reason, r.tokens_used, r.cost_usd::float,
                  r.started_at, r.roles, extract(epoch FROM r.ended_at - r.started_at)::float AS duration_s,
                  {DOCUMENT_READ} AS document,
                  (SELECT string_agg(e.input->>'name', ', ' ORDER BY e.id) FROM platform.audit_events e
                    WHERE e.run_id = r.id AND e.decision = 'allow'
                      AND e.result->>'status' IN ('created', 'updated')) AS saved
             FROM platform.runs r ORDER BY r.started_at DESC LIMIT %s""", (limit,)).fetchall()
    return [hide_run_content(r, viewer) for r in rows]


def evidence(events: list[dict]) -> dict:
    """For a reviewer: the document a run read and the contact it proposed, from an already filtered trail."""
    document = proposed = None
    for e in events:
        result, args = e["result"] or {}, e["input"] or {}
        if e["event_type"] != "tool_call":
            continue
        if e["tool"] == "read_document" and result.get("status") == "ok":
            document = result["document"]
        elif "email" in args:
            proposed = {k: args.get(k) for k in ("company", "name", "email")}
    return {"document": document, "proposed": proposed}
