"""Per-tenant value scoreboard.

The same query serves a tenant (row-level security shows only its own rows) and the platform
admin (the control-plane connection sees every tenant side by side).
"""

from __future__ import annotations

SCOREBOARD_SQL = """
WITH r AS (
  SELECT tenant_id,
         count(*)                                         AS runs,
         count(*) FILTER (WHERE status = 'completed')     AS completed,
         count(*) FILTER (WHERE status = 'stopped_budget') AS stopped_budget,
         count(*) FILTER (WHERE status = 'needs_review')  AS needs_review,
         coalesce(sum(cost_usd), 0)                       AS cost_usd,
         avg(extract(epoch FROM ended_at - started_at))   AS avg_latency_s
    FROM platform.runs GROUP BY tenant_id
), a AS (
  SELECT tenant_id,
         count(*) FILTER (WHERE decision = 'deny')        AS blocked_actions,
         -- distinct source documents, so re-running the same document never inflates value
         count(DISTINCT input->>'source_document_id') FILTER (
           WHERE tool IN ('crm_upsert_contact', 'crm_sandbox_upsert') AND decision = 'allow'
             AND result->>'status' IN ('created', 'updated')) AS documents_processed
    FROM platform.audit_events GROUP BY tenant_id
)
SELECT t.id AS tenant, t.name,
       coalesce(r.runs, 0) AS runs, coalesce(r.completed, 0) AS completed,
       coalesce(r.stopped_budget, 0) AS stopped_budget, coalesce(r.needs_review, 0) AS needs_review,
       coalesce(a.blocked_actions, 0) AS blocked_actions,
       coalesce(a.documents_processed, 0) AS documents_processed,
       round(coalesce(r.cost_usd, 0), 4)::float AS cost_usd,
       round(coalesce(r.avg_latency_s, 0)::numeric, 3)::float AS avg_latency_s,
       (t.config->'value'->>'minutes_saved_per_document')::float AS minutes_per_document
  FROM platform.tenants t
  LEFT JOIN r ON r.tenant_id = t.id
  LEFT JOIN a ON a.tenant_id = t.id
 WHERE coalesce(t.config->>'kind', 'client') = 'client'   -- eval sandboxes never count as value
 ORDER BY t.id
"""


def scoreboard(conn) -> list[dict]:
    rows = conn.execute(SCOREBOARD_SQL).fetchall()
    for row in rows:
        row["pass_rate"] = round(row["completed"] / row["runs"], 3) if row["runs"] else None
        row["minutes_saved"] = row["documents_processed"] * (row.pop("minutes_per_document") or 0)
    return rows
