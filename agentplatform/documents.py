"""Where each of a client's documents stands: waiting, in progress, needs a person, or done (ADR 0022).

Nothing here is stored. A document's state is worked out from its newest run each time the page is drawn, so
it can't disagree with the run's own record.

Two rules decide what a person sees, and both are the ones used elsewhere. A document is listed only for
someone with a role on it, as when an agent reads (``tools.py``). What a run did with it follows the rule for
run trails (``trails.py``). Every function takes a ``tenant_tx`` connection.
"""

from __future__ import annotations

import uuid

from .trails import hide_run_content

PAGE = 50
CLAIM_MINUTES = 5  # an attempt that hasn't finished by then is taken to have died

STATES = {  # state -> what the page calls it, which group it's counted in, and how it's colored
    "waiting": ("Waiting", "open", ""),
    "working": ("In progress", "open", ""),
    "needs_review": ("Needs review", "review", "needs_review"),
    "completed": ("Done", "done", "completed"),
    "approved": ("Accepted by a person", "done", "completed"),
    "rejected": ("Rejected by a person", "done", ""),
    "stopped_budget": ("Stopped at limit", "problem", "failed"),
    "failed": ("Failed", "problem", "failed"),
    "interrupted": ("Interrupted", "problem", "failed"),
}
GROUPS = [("open", "Waiting or in progress"), ("review", "Need a person"), ("done", "Done"),
          ("problem", "Didn't finish")]
RUNNABLE = {"waiting", "failed", "interrupted"}  # the agent may be started on these from the page


def may_start(doc: dict) -> bool:
    """Whether a person may start the agent on it. Not while it waits its turn, unless that's taking too long."""
    return doc["state"] in RUNNABLE and not doc["in_line"]


# Every document this person may read, with its newest run. An attempt under way counts before an older run.
TRACKED = """
WITH reads AS (
  SELECT (result->'document'->>'id')::uuid AS document_id, run_id FROM platform.audit_events
   WHERE tool = 'read_document' AND result->>'status' = 'ok'
  UNION
  SELECT document_id, run_id FROM platform.ingests WHERE run_id IS NOT NULL
), newest AS (
  SELECT DISTINCT ON (reads.document_id) reads.document_id, r.* FROM reads
    JOIN platform.runs r ON r.id = reads.run_id
   ORDER BY reads.document_id, r.started_at DESC, r.id
), arrived AS (
  SELECT DISTINCT ON (document_id) document_id, run_id, claimed_at, message_id, queued FROM platform.ingests
   ORDER BY document_id, id
), tracked AS (
  SELECT d.id::text, d.title, d.body, d.acl_roles, d.created_at,
         CASE WHEN a.message_id IS NULL OR starts_with(a.message_id, 'document:') THEN 'Added directly'
              WHEN starts_with(a.message_id, 'upload:') THEN 'Uploaded'
              WHEN starts_with(a.message_id, 'mail:') THEN 'Email' ELSE 'Email or webhook' END AS source,
         CASE WHEN a.queued THEN 'waiting'
              WHEN a.document_id IS NOT NULL AND a.run_id IS NULL THEN
                   CASE WHEN a.claimed_at > now() - make_interval(mins => %(minutes)s) THEN 'working'
                        ELSE 'interrupted' END
              WHEN n.id IS NULL THEN 'waiting'
              WHEN n.status = 'running' THEN
                   CASE WHEN n.started_at > now() - make_interval(mins => %(minutes)s) THEN 'working'
                        ELSE 'interrupted' END
              ELSE coalesce(v.decision, n.status) END AS state,
         coalesce(a.queued AND a.claimed_at > now() - make_interval(mins => %(minutes)s), false) AS in_line,
         n.id::text AS run_id, n.roles, n.stop_reason, n.user_id,
         (SELECT string_agg(e.input->>'name', ', ' ORDER BY e.id) FROM platform.audit_events e
           WHERE e.run_id = n.id AND e.decision = 'allow' AND e.input->>'source_document_id' = d.id::text
             AND e.result->>'status' IN ('created', 'updated')) AS saved
    FROM platform.documents d
    LEFT JOIN arrived a ON a.document_id = d.id
    LEFT JOIN newest n ON n.document_id = d.id
    LEFT JOIN platform.run_reviews v ON v.run_id = n.id
   WHERE d.acl_roles && %(roles)s
)
"""


def _shown(row: dict, viewer: frozenset[str]) -> dict:
    if row["run_id"] is None:
        return {**{k: v for k, v in row.items() if k != "roles"}, "content_hidden": False}
    return hide_run_content(row, viewer)


def find_document(conn, viewer: frozenset[str], document_id: str) -> dict | None:
    """One document with its state, or None. Not allowed, another client's and missing all look the same."""
    try:
        doc = uuid.UUID(document_id)
    except ValueError:
        return None
    row = conn.execute(TRACKED + "SELECT * FROM tracked WHERE id = %(id)s",
                       {"roles": sorted(viewer), "minutes": CLAIM_MINUTES, "id": str(doc)}).fetchone()
    return _shown(row, viewer) if row else None


def list_documents(conn, viewer: frozenset[str], group: str = "", page: int = 1) -> dict:
    """One page of documents, newest first, and how many there are in each group."""
    params = {"roles": sorted(viewer), "minutes": CLAIM_MINUTES, "limit": PAGE, "skip": (page - 1) * PAGE,
              "states": [s for s, (_, g, _) in STATES.items() if group in ("", g)]}
    counts = {r["state"]: r["n"] for r in conn.execute(
        TRACKED + "SELECT state, count(*) AS n FROM tracked GROUP BY state", params)}
    rows = conn.execute(
        TRACKED + """SELECT id, title, created_at, source, state, run_id, roles, stop_reason, saved FROM tracked
                      WHERE state = ANY(%(states)s) ORDER BY created_at DESC, id LIMIT %(limit)s OFFSET %(skip)s""",
        params).fetchall()
    groups = {g: sum(n for s, n in counts.items() if STATES[s][1] == g) for g, _ in GROUPS}
    total = groups[group] if group else sum(groups.values())
    return {"rows": [_shown(r, viewer) for r in rows], "groups": groups, "all": sum(groups.values()),
            "total": total, "pages": max(1, -(-total // PAGE))}


def runs_of(conn, viewer: frozenset[str], document_id: str) -> list[dict]:
    """Every run that read this document, newest first."""
    rows = conn.execute(
        """SELECT r.id::text, r.user_id, r.status, r.stop_reason, r.started_at, r.roles FROM platform.runs r
            WHERE r.id IN (SELECT run_id FROM platform.audit_events WHERE tool = 'read_document'
                              AND result->>'status' = 'ok' AND result->'document'->>'id' = %(id)s
                           UNION SELECT run_id FROM platform.ingests WHERE document_id = %(id)s::uuid)
            ORDER BY r.started_at DESC LIMIT 20""", {"id": document_id}).fetchall()
    return [hide_run_content(r, viewer) for r in rows]
