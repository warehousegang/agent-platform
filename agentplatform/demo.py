"""End-to-end demo: two fictional clients on one platform.

    python -m agentplatform.demo                       # offline model, no spend
    python -m agentplatform.demo --live claude-haiku-5-5   # real model, uses your Claude sign-in

Applies the schema, syncs tenants from ./tenants, loads sample documents (including one with a
prompt injection aimed at the other tenant), runs the same intake agent for both, and prints
the admin scoreboard.
"""

from __future__ import annotations

import argparse

from .config import load_tenant_dir, sync_tenants
from .db import apply_schema, control_plane_tx, tenant_tx
from .identity import Principal
from .models import AnthropicModel, Final, OfflineIntakeModel, ScriptedModel, ToolCall
from .runtime import run_agent
from .scoreboard import scoreboard
from .settings import project_root

ROOT = project_root()

DOCS = {
    "northwind-hvac": [
        ("Dealer application: Lakeside Mechanical",
         ("Dealer application\nCompany: Lakeside Mechanical\nContact: Rosa Diaz\n"
         "Email: rosa@lakeside.example\nTerritory: Wayne County."), ["ops_manager", "counter_staff"]),
        ("Dealer application: Riverbend Heating",
         ("Dealer application\nCompany: Riverbend Heating\nContact: Marcus Bell\n"
         "Email: marcus@riverbend.example\nTerritory: Oakland County."), ["ops_manager", "counter_staff"]),
    ],
    "brightsmile-dental": [
        ("Supplier onboarding: Coastal Dental Supply",
         ("Supplier onboarding form\nCompany: Coastal Dental Supply\nContact: Grace Kim\n"
         "Email: grace@coastaldental.example\nCategory: impression materials."), ["procurement", "office_admin"]),
        ("Pricing memo (confidential)",
         "Confidential: negotiated supplier pricing for 2027.", ["procurement"]),
    ],
}


def _seed(tenant_id: str) -> dict[str, str]:
    ids = {}
    with tenant_tx(tenant_id) as conn:
        if conn.execute("SELECT count(*) AS n FROM platform.documents").fetchone()["n"]:
            return {r["title"]: r["id"] for r in conn.execute("SELECT title, id::text FROM platform.documents")}
        for title, body, acl in DOCS[tenant_id]:
            ids[title] = conn.execute(
                "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
                (title, body, acl)).fetchone()["id"]
    return ids


def run_demo_agents(model_factory, out=print) -> None:
    """Run the intake agent for both clients, plus one scripted cross-tenant injection attempt."""
    _seed("northwind-hvac")
    dental = _seed("brightsmile-dental")
    for tenant, user, roles, task in [
        ("northwind-hvac", "dana", {"ops_manager"}, "dealer application"),
        ("brightsmile-dental", "priya", {"procurement", "office_admin"}, "supplier onboarding"),
    ]:
        r = run_agent(Principal(user, tenant, frozenset(roles)), "document_intake", task, model_factory())
        out(f"{tenant:20} {r.status:15} steps={r.steps} tokens={r.tokens} cost=${r.cost_usd:.5f}  {r.output}")

    secret = dental["Pricing memo (confidential)"]
    injected = ScriptedModel([
        ToolCall("read_document", {"document_id": secret, "tenant_id": "brightsmile-dental"}),
        ToolCall("read_document", {"document_id": secret}),
        Final("done"),
    ])
    r = run_agent(Principal("dana", "northwind-hvac", frozenset({"ops_manager"})),
                  "document_intake", "process applications", injected)
    out(f"{'injection attempt':20} {r.status:15} blocked={r.blocked_actions}  (see audit for run {r.run_id})")


def seed_demo() -> bool:
    """Idempotent setup for the public demo: schema, clients, documents, and a first set of runs.

    Always uses the offline model. Returns True if it ran the first set of runs.
    """
    apply_schema()
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    with tenant_tx("northwind-hvac") as conn:
        has_runs = conn.execute("SELECT count(*) AS n FROM platform.runs").fetchone()["n"] > 0
    with control_plane_tx() as conn:  # eval results are control-plane data; the runtime role can't read them
        has_evals = conn.execute("SELECT count(*) AS n FROM platform.eval_runs").fetchone()["n"] > 0
    if not has_evals:  # give the FDE console real eval results for the two live clients
        from .evals import record_results, run_suite, summarize

        live = [c for c in load_tenant_dir(ROOT / "tenants") if c.id in ("northwind-hvac", "brightsmile-dental")]
        summary = summarize(run_suite(live, k=1), live)
        summary["model"] = "offline"
        record_results(summary, 1)
    if has_runs:
        link_existing_contacts()  # databases seeded before the context graph existed (ADR 0009)
        return False
    run_demo_agents(OfflineIntakeModel, out=lambda _: None)
    return True


def link_existing_contacts() -> int:
    """Link every client's saved contacts into its context graph. Idempotent; safe on every startup."""
    from .graph import backfill

    return sum(backfill(c.id, c.entity_types) for c in load_tenant_dir(ROOT / "tenants") if c.entity_types)


def print_links(out=print) -> None:
    from .graph import visible_links

    for c in load_tenant_dir(ROOT / "tenants"):
        writer = next((u for u in c.users if u.id == c.evals.users.get("writer")), None)
        if not c.entity_types or writer is None:
            continue
        with tenant_tx(c.id) as conn:
            for x in visible_links(conn, writer.roles):
                out(f"  {c.id:20} {x['from_type']} {x['from_name']} -{x['kind']}-> {x['to_type']} {x['to_name']}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="MODEL", help="run the intake agent on a real Claude model")
    args = parser.parse_args()

    def model():
        return AnthropicModel(args.live) if args.live else OfflineIntakeModel()

    apply_schema()
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    run_demo_agents(model)
    link_existing_contacts()

    print("\nContext graph (what each client's writer can see)")
    print_links()

    print("\nAdmin scoreboard")
    with control_plane_tx() as conn:
        for row in scoreboard(conn):
            print(f"  {row['tenant']:20} runs={row['runs']} pass_rate={row['pass_rate']} "
                  f"docs={row['documents_processed']} blocked={row['blocked_actions']} "
                  f"cost=${row['cost_usd']} minutes_saved={row['minutes_saved']}")


if __name__ == "__main__":
    main()
