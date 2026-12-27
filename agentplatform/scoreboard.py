"""Per-tenant value scoreboard (ADR 0012).

The same query serves a tenant (row-level security shows only its own rows) and the platform
admin (the control-plane connection sees every tenant side by side).

Every value figure carries a basis: measured, entered by a person, assumed, or simulated. A figure
built from several inputs takes the weakest one, so an assumption never reads as a measurement.

A run its reviewer corrected saved the wrong thing, so its documents aren't counted as saved.
"""

from __future__ import annotations

from .config import ValueConfig
from .models import OFFLINE

# What each run saved, and the runs a reviewer corrected. The totals and the weekly figures share it.
SAVED_SQL = """
s AS (
  SELECT tenant_id, run_id, input->>'source_document_id' AS document, lower(input->>'email') AS email, created_at
    FROM platform.audit_events
   WHERE tool IN ('crm_upsert_contact', 'crm_sandbox_upsert') AND decision = 'allow'
     AND result->>'status' IN ('created', 'updated')
), k AS (  -- the newest correction for each run; no answer means it was withdrawn (ADR 0015)
  SELECT DISTINCT ON (tenant_id, run_id) tenant_id, run_id, expected
    FROM platform.run_corrections ORDER BY tenant_id, run_id, id DESC
), w AS (  -- runs that saved something other than what the reviewer said, compared as sets
  SELECT k.tenant_id, k.run_id
    FROM k JOIN s ON s.tenant_id = k.tenant_id AND s.run_id = k.run_id
   WHERE k.expected IS NOT NULL GROUP BY k.tenant_id, k.run_id, k.expected
  HAVING NOT (jsonb_agg(s.email) @> k.expected AND jsonb_agg(s.email) <@ k.expected)
)"""

SCOREBOARD_SQL = """
WITH r AS (
  SELECT tenant_id,
         count(*)                                         AS runs,
         count(*) FILTER (WHERE status = 'completed')     AS completed,
         count(*) FILTER (WHERE status = 'stopped_budget') AS stopped_budget,
         count(*) FILTER (WHERE status = 'needs_review')  AS needs_review,
         count(*) FILTER (WHERE model IS NULL OR model = %(offline)s) AS simulated_runs,
         count(*) FILTER (WHERE sample)                   AS sample_runs,
         coalesce(sum(cost_usd), 0)                       AS cost_usd,
         avg(extract(epoch FROM ended_at - started_at))   AS avg_latency_s
    FROM platform.runs GROUP BY tenant_id
), a AS (
  SELECT tenant_id,
         count(*) FILTER (WHERE decision = 'deny')        AS blocked_actions,
         count(*) FILTER (WHERE decision = 'allow' AND result->>'status' = 'validation_failed') AS refused_writes
    FROM platform.audit_events GROUP BY tenant_id
), """ + SAVED_SQL + """, d AS (  -- distinct source documents, so re-running the same document never inflates value
  SELECT s.tenant_id,
         count(DISTINCT s.document) FILTER (WHERE w.run_id IS NULL) AS documents_processed,
         count(DISTINCT s.document)                       AS documents_touched
    FROM s LEFT JOIN w ON w.tenant_id = s.tenant_id AND w.run_id = s.run_id GROUP BY s.tenant_id
), v AS (
  -- Every flagged run costs someone's time: what the reviewer entered, or the client's assumption when
  -- they left it blank or nobody has looked yet. An ignored queue must not look like savings.
  SELECT f.tenant_id,
         coalesce(sum(w.minutes), 0)                      AS review_minutes_entered,
         count(*) FILTER (WHERE w.minutes IS NOT NULL)    AS reviews_timed,
         count(*) FILTER (WHERE w.minutes IS NULL)        AS reviews_assumed
    FROM platform.runs f LEFT JOIN platform.run_reviews w ON w.tenant_id = f.tenant_id AND w.run_id = f.id
   WHERE f.status = 'needs_review' GROUP BY f.tenant_id
)
SELECT t.id AS tenant, t.name,
       coalesce(r.runs, 0) AS runs, coalesce(r.completed, 0) AS completed,
       coalesce(r.stopped_budget, 0) AS stopped_budget, coalesce(r.needs_review, 0) AS needs_review,
       coalesce(r.simulated_runs, 0) AS simulated_runs, coalesce(r.sample_runs, 0) AS sample_runs,
       coalesce(a.blocked_actions, 0) AS blocked_actions,
       coalesce(a.refused_writes, 0) AS refused_writes,
       coalesce(d.documents_processed, 0) AS documents_processed,
       coalesce(d.documents_touched - d.documents_processed, 0) AS documents_corrected,
       coalesce(v.review_minutes_entered, 0)::float AS review_minutes_entered,
       coalesce(v.reviews_timed, 0) AS reviews_timed, coalesce(v.reviews_assumed, 0) AS reviews_assumed,
       coalesce(r.cost_usd, 0)::float AS exact_cost_usd,
       round(coalesce(r.cost_usd, 0), 4)::float AS cost_usd,
       round(coalesce(r.avg_latency_s, 0)::numeric, 3)::float AS avg_latency_s,
       t.config->'value' AS value
  FROM platform.tenants t
  LEFT JOIN r ON r.tenant_id = t.id
  LEFT JOIN a ON a.tenant_id = t.id
  LEFT JOIN d ON d.tenant_id = t.id
  LEFT JOIN v ON v.tenant_id = t.id
 WHERE coalesce(t.config->>'kind', 'client') = 'client'   -- eval sandboxes never count as value
 ORDER BY t.id
"""


def scoreboard(conn) -> list[dict]:
    return [_with_value(row) for row in conn.execute(SCOREBOARD_SQL, {"offline": OFFLINE}).fetchall()]


WEEKLY_SQL = "WITH " + SAVED_SQL + """
, d AS (  -- each document counts once, in the week it was first saved
  SELECT s.tenant_id, s.document, date_trunc('week', min(s.created_at) AT TIME ZONE 'UTC')::date AS week
    FROM s JOIN platform.tenants t ON t.id = s.tenant_id AND coalesce(t.config->>'kind', 'client') = 'client'
   WHERE NOT EXISTS (SELECT 1 FROM w WHERE w.tenant_id = s.tenant_id AND w.run_id = s.run_id)
   GROUP BY s.tenant_id, s.document
)
SELECT tenant_id AS tenant, week, count(*) AS documents FROM d GROUP BY tenant_id, week ORDER BY week, tenant_id
"""


def documents_by_week(conn) -> list[dict]:
    """Documents saved per client and week (Monday, UTC). Adds up to the scoreboard's ``documents_processed``."""
    return conn.execute(WEEKLY_SQL).fetchall()


def _with_value(row: dict) -> dict:
    value = ValueConfig.model_validate(row.pop("value") or {})  # configs synced before a field existed get its default
    exact_cost, timed, assumed = row.pop("exact_cost_usd"), row.pop("reviews_timed"), row.pop("reviews_assumed")
    entered, docs = row.pop("review_minutes_entered"), row["documents_processed"]

    row["pass_rate"] = round(row["completed"] / row["runs"], 3) if row["runs"] else None
    row["minutes_saved"] = docs * value.minutes_saved_per_document
    row["review_minutes"] = round(entered + assumed * value.minutes_per_review, 1)
    row["net_minutes_saved"] = round(row["minutes_saved"] - row["review_minutes"], 1)
    row["errors_caught"] = row["refused_writes"] + row["blocked_actions"]
    row["cost_per_outcome_usd"] = round(exact_cost / docs, 6) if docs else None

    source = value.baseline_source.strip() or "no source stated"
    if not row["runs"]:
        cost = ("measured", "no runs yet")
    elif row["simulated_runs"] == 0:
        cost = ("measured", "real token counts at the client's configured prices")
    elif row["simulated_runs"] == row["runs"]:
        cost = ("simulated", "offline stand-in model, no real spend")
    else:
        cost = ("simulated", f"{row['simulated_runs']} of {row['runs']} runs used the offline stand-in model")
    if assumed:
        review = ("assumed", f"{assumed} flagged run(s) at {value.minutes_per_review:g} min each ({source}); "
                             f"{timed} timed by the reviewer")
    elif not timed:
        review = ("measured", "no flagged runs")
    else:
        review = ("entered", f"{timed} flagged run(s), timed by the reviewer")
    row["basis"] = {name: {"kind": kind, "detail": detail} for name, (kind, detail) in {
        "documents_processed": ("measured", "unique documents with a saved contact" + (
            f"; {row['documents_corrected']} left out because a reviewer corrected what was saved"
            if row["documents_corrected"] else "")),
        "net_minutes_saved": ("assumed", f"{value.minutes_saved_per_document:g} min per document ({source}), "
                                         f"minus {row['review_minutes']:g} min of review"),
        "review_minutes": review,
        "errors_caught": ("measured", f"{row['refused_writes']} write(s) refused by a validator, "
                                      f"{row['blocked_actions']} action(s) blocked by policy"),
        "cost_usd": cost,
        "cost_per_outcome_usd": (cost[0], f"all model spend, failed runs included, per saved document; {cost[1]}"),
    }.items()}
    if row["sample_runs"]:  # invented history counts, so nothing it feeds may claim to be measured
        note = f"; {row['sample_runs']} of {row['runs']} runs are sample history made for this demo"
        for figure in row["basis"].values():
            if figure["kind"] in ("measured", "entered"):
                figure.update(kind="simulated", detail=figure["detail"] + note)
    return row
