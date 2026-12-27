"""The demo's sample history: made by the real loop, labeled everywhere, and only ever in the demo (ADR 0021)."""

import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ROOT
from fastapi.testclient import TestClient

from agentplatform import sample_history, serve
from agentplatform.api import app
from agentplatform.db import apply_schema, control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.onboarding import client_status
from agentplatform.replay import replay_run
from agentplatform.sample_history import Plan, add_sample_history
from agentplatform.scoreboard import documents_by_week, scoreboard
from agentplatform.web import COOKIE

NOW = datetime(2026, 12, 23, 15, tzinfo=UTC)
ROLES = ["ops_manager", "counter_staff"]


@pytest.fixture
def client(make_tenant, monkeypatch):
    cfg = make_tenant(users=[{"id": "dana", "email": "dana@t.example", "roles": ROLES}])
    monkeypatch.setitem(sample_history.TRADES, cfg.id, ("Heating", "Cooling"))
    return cfg


def plan(cfg):
    return (Plan(cfg.id, "dana", "Dealer application", (2, 3, 4), flagged=6, waiting=2, stopped=1),)


def rows(tenant, sql):
    with tenant_tx(tenant) as conn:
        return conn.execute(sql).fetchall()


def test_history_is_what_the_plan_says_and_loads_once(client):
    assert add_sample_history(NOW, plan(client)) == 16
    assert add_sample_history(NOW, plan(client)) == 0
    counts = {r["status"]: r["n"] for r in rows(
        client.id, "SELECT status, count(*) AS n FROM platform.runs WHERE sample GROUP BY status")}
    assert counts == {"completed": 9, "needs_review": 6, "stopped_budget": 1}
    with control_plane_tx() as conn:
        row = next(r for r in scoreboard(conn) if r["tenant"] == client.id)
        weekly = [w["documents"] for w in documents_by_week(conn) if w["tenant"] == client.id]
    assert weekly == [2, 3, 4] and row["documents_processed"] == 9
    assert row["errors_caught"] == 6 and row["blocked_actions"] == 2  # two injections, four guessed addresses
    assert rows(client.id, "SELECT count(*) AS n FROM platform.run_reviews")[0]["n"] == 4


def test_nothing_happens_in_the_future_or_out_of_order(client):
    add_sample_history(NOW, plan(client))
    for r in rows(client.id, """SELECT r.started_at, r.ended_at, min(e.created_at) AS first, max(e.created_at) FILTER
                                       (WHERE e.event_type <> 'run_reviewed') AS last, max(e.created_at) AS latest
                                  FROM platform.runs r JOIN platform.audit_events e ON e.run_id = r.id
                                 GROUP BY r.id, r.started_at, r.ended_at"""):
        assert r["started_at"] == r["first"] <= r["last"] == r["ended_at"] <= r["latest"] < NOW


def test_every_sample_run_replays_the_same(client):
    add_sample_history(NOW, plan(client))
    with tenant_tx(client.id) as conn:
        for r in conn.execute("SELECT id::text FROM platform.runs WHERE sample").fetchall():
            result = replay_run(conn, Principal("dana", client.id, frozenset(ROLES)), r["id"])
            assert result["recorded"]["same"] and result["today"]["same"], result


def test_the_refusals_come_from_policy_and_the_validator(client):
    add_sample_history(NOW, plan(client))
    refused = rows(client.id, """SELECT decision, result->>'reason' AS reason FROM platform.audit_events
                                  WHERE decision = 'deny' OR result->>'status' = 'validation_failed'""")
    assert sorted((r["decision"], r["reason"]) for r in refused) == (
        [("allow", "email does not appear in the source document")] * 4
        + [("deny", "arguments may not set identity or tenant: ['tenant_id']")] * 2)
    assert len(rows(client.id, "SELECT 1 AS x FROM platform.crm_contacts")) == 9


def test_no_figure_with_sample_runs_is_called_measured(client):
    add_sample_history(NOW, plan(client))
    with control_plane_tx() as conn:
        row = next(r for r in scoreboard(conn) if r["tenant"] == client.id)
    assert row["sample_runs"] == row["runs"] == 16
    assert {f["kind"] for f in row["basis"].values()} <= {"simulated", "assumed"}
    assert "16 of 16 runs are sample history" in row["basis"]["documents_processed"]["detail"]
    page = TestClient(app, cookies={COOKIE: issue_user_token("dana", client.id, ROLES)})
    run_id = rows(client.id, "SELECT id::text FROM platform.runs LIMIT 1")[0]["id"]
    assert "Sample history made for this demo" in page.get(f"/runs/{run_id}").text
    assert '<span class="pill measured">' not in page.get("/tenant").text


def test_history_never_moves_a_clients_start_or_its_time_to_first_value(client):
    before = rows(client.id, "SELECT created_at FROM platform.tenants")
    add_sample_history(NOW - timedelta(weeks=1), plan(client))
    apply_schema()
    assert rows(client.id, "SELECT created_at FROM platform.tenants") == before
    with control_plane_tx() as conn:
        assert client_status(conn, client)["time_to_first_value_s"] is None


@pytest.mark.parametrize("demo", [True, False])
def test_only_the_demo_adds_it(demo, monkeypatch):
    calls = []
    monkeypatch.setenv("DEMO_MODE", "1" if demo else "0")
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "x" * 40)
    monkeypatch.setattr("agentplatform.demo.seed_demo", lambda: calls.append("seed"))
    monkeypatch.setattr(sample_history, "add_sample_history", lambda: calls.append("history"))
    serve.prepare()
    assert calls == (["seed", "history"] if demo else [])


def test_only_the_demo_startup_uses_it():
    used = subprocess.run(["grep", "-rl", "add_sample_history", "agentplatform", "--include=*.py"], cwd=ROOT,
                          capture_output=True, text=True).stdout.split()
    assert sorted(used) == ["agentplatform/sample_history.py", "agentplatform/serve.py"]
