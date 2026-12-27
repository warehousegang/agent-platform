"""The review queue: a client's own staff look at flagged runs and record a decision (ADR 0011).

A decision is a record, not an action. Approving never runs the blocked tool call, repeats a refused
write or changes the run's status, so no human click can get past the policy engine or a validator.

Every function takes a ``tenant_tx`` connection, so a client only ever sees its own runs.
"""

from __future__ import annotations

import json
import uuid

from .identity import Principal
from .trails import DOCUMENT_READ, covers, hide_run_content, viewer_roles

CAPABILITY = "review_runs"
DECISIONS = ("approved", "rejected")
MAX_NOTE = 1000
MAX_MINUTES = 480


class ReviewError(Exception):
    """A refused decision, with the HTTP status that describes it."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def is_reviewer(conn, viewer: frozenset[str]) -> bool:
    row = conn.execute("SELECT config->'roles'->%s AS r FROM platform.tenants", (CAPABILITY,)).fetchone()
    return bool(viewer & set((row or {}).get("r") or []))


def queue(conn, p: Principal, limit: int = 100) -> dict:
    """Runs waiting for a decision (oldest first) and the latest decisions."""
    viewer = viewer_roles(conn, p)
    reviewer = is_reviewer(conn, viewer)
    waiting = conn.execute(
        f"""SELECT r.id::text, r.agent, r.user_id, r.started_at, r.stop_reason, r.roles, {DOCUMENT_READ} AS document
              FROM platform.runs r
            WHERE r.status = 'needs_review'
              AND NOT EXISTS (SELECT 1 FROM platform.run_reviews v WHERE v.run_id = r.id)
            ORDER BY r.started_at LIMIT %s""", (limit,)).fetchall()
    decided = conn.execute(
        """SELECT r.id::text, r.agent, r.user_id, r.stop_reason, r.roles,
                  v.decision, v.reviewer, v.note, v.created_at
             FROM platform.run_reviews v JOIN platform.runs r ON r.id = v.run_id
            ORDER BY v.created_at DESC LIMIT 20""").fetchall()
    waiting = [hide_run_content(r, viewer) for r in waiting]
    for r in waiting:
        r["can_decide"] = reviewer and not r["content_hidden"]
    decided = [_hide_note(hide_run_content(r, viewer)) for r in decided]
    return {"waiting": waiting, "decided": decided, "reviewer": reviewer}


def count_waiting(conn) -> int:
    return conn.execute(
        """SELECT count(*) AS n FROM platform.runs r WHERE r.status = 'needs_review'
              AND NOT EXISTS (SELECT 1 FROM platform.run_reviews v WHERE v.run_id = r.id)""").fetchone()["n"]


def _hide_note(row: dict) -> dict:
    return {**row, "note": None} if row["content_hidden"] else row  # a note may quote the run


def _minutes(text: str) -> float | None:
    """Time the reviewer says they spent. Blank is allowed; the scoreboard then uses the client's assumption."""
    if not text.strip():
        return None
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not 0.1 <= value <= MAX_MINUTES:  # also refuses nan
        raise ReviewError(400, f"minutes must be a number from 0.1 to {MAX_MINUTES}, or blank")
    return round(value, 1)


def decide(conn, p: Principal, run_id: str, decision: str, note: str, minutes: str = "") -> None:
    """Record one decision and its audit event in the caller's transaction, or raise ReviewError."""
    note = note.strip()
    if decision not in DECISIONS:
        raise ReviewError(400, "choose approve or reject")
    if not note or len(note) > MAX_NOTE:
        raise ReviewError(400, f"add a note of 1 to {MAX_NOTE} characters")
    spent = _minutes(minutes)
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        raise ReviewError(404, "run not found") from None
    run = conn.execute("SELECT status, agent, roles FROM platform.runs WHERE id = %s", (rid,)).fetchone()
    if run is None:  # another tenant's run looks exactly like a missing one
        raise ReviewError(404, "run not found")
    viewer = viewer_roles(conn, p)
    if not is_reviewer(conn, viewer):
        raise ReviewError(403, "your role may not review runs")
    if not covers(viewer, run["roles"]):
        raise ReviewError(403, "this run used roles you don't have, so you can't review it")
    if run["status"] != "needs_review":
        raise ReviewError(409, "this run isn't waiting for review")
    row = conn.execute(  # the unique key settles a race: the second insert waits, then does nothing
        """INSERT INTO platform.run_reviews (run_id, decision, note, reviewer, minutes) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, run_id) DO NOTHING RETURNING id""",
        (rid, decision, note, p.user_id, spent)).fetchone()
    if row is None:
        raise ReviewError(409, "this run has already been reviewed")
    # The audit log's own ``decision`` column means policy allow/deny and feeds the scoreboard, so the
    # reviewer's decision goes in ``result``.
    # ``context`` is what the reviewer had to go on: their roles, and the run's log up to that event.
    seen = conn.execute("SELECT max(id) AS id FROM platform.audit_events WHERE run_id = %s", (rid,)).fetchone()["id"]
    conn.execute(
        """INSERT INTO platform.audit_events (run_id, user_id, agent, event_type, reason, result, context)
           VALUES (%s, %s, %s, 'run_reviewed', %s, %s, %s)""",
        (rid, p.user_id, run["agent"], note, json.dumps({"review": decision} | ({"minutes": spent} if spent else {})),
         json.dumps({"roles": sorted(viewer), "last_event_seen": seen})))
