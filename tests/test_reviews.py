"""The review queue: client staff decide flagged runs, and a decision never does anything else (ADR 0011)."""

from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from conftest import dealer_application
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.config import load_tenant_dir, sync_tenants
from agentplatform.db import apply_schema, control_plane_tx, tenant_tx
from agentplatform.demo import ROOT
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ScriptedModel, ToolCall
from agentplatform.onboarding import check_config
from agentplatform.runtime import run_agent
from agentplatform.scoreboard import scoreboard
from agentplatform.web import COOKIE

BOTH = ["ops_manager", "counter_staff"]
USERS = [
    {"id": "dana", "email": "dana@t.example", "roles": BOTH},
    {"id": "lee", "email": "lee@t.example", "roles": ["counter_staff"]},
    {"id": "omar", "email": "omar@t.example", "roles": ["ops_manager"]},  # a reviewer who lacks counter_staff
]
REASON = "a proposed write failed validation"


def as_user(tenant, user="dana", roles=BOTH):
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}, follow_redirects=False)


def flagged_run(cfg, add_doc):
    """The model invents an email, so the validator refuses the write and the run is flagged."""
    doc = add_doc(cfg.id, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    run = run_agent(Principal("dana", cfg.id, frozenset(BOTH)), "document_intake", "dealer application", ScriptedModel([
        ToolCall("read_document", {"document_id": doc}),
        ToolCall("crm_upsert_contact", {"name": "Jo Park", "company": "Acme", "email": "invented@acme.example",
                                        "source_document_id": doc}), Final("done")]))
    assert run.status == "needs_review"
    return run.run_id


def post(client, run_id, decision="approved", note="Checked the form."):
    return client.post(f"/reviews/{run_id}", data={"decision": decision, "note": note})


def rows(tenant, sql, *args):
    with tenant_tx(tenant) as conn:
        return conn.execute(sql, args).fetchall()


@pytest.fixture
def client_a(make_tenant):
    return make_tenant(users=USERS)


def test_queue_lists_only_own_flagged_runs(client_a, make_tenant, add_doc):
    b = make_tenant(users=USERS)
    mine, theirs = flagged_run(client_a, add_doc), flagged_run(b, add_doc)
    ok = run_agent(Principal("dana", client_a.id, frozenset(BOTH)), "document_intake", "x",
                   ScriptedModel([Final("ok")]))
    page = as_user(client_a.id).get("/reviews")
    assert page.status_code == 200 and mine in page.text and REASON in page.text
    assert theirs not in page.text and ok.run_id not in page.text
    assert post(as_user(client_a.id), theirs).status_code == 404
    assert post(as_user(client_a.id), ok.run_id).status_code == 409  # not flagged, so nothing to decide
    assert as_user("platform", "ops", ["platform_admin"]).get("/reviews").status_code == 403
    assert as_user("platform", "alex", ["fde"]).get("/reviews").status_code == 403


def test_review_requires_role(client_a, add_doc):
    run_id = flagged_run(client_a, add_doc)
    refused = [("lee", ["counter_staff"]),  # no review role
               ("lee", BOTH),               # a token can't add one
               ("omar", ["ops_manager"]),   # reviewer, but can't read this run in full
               ("dana", ["counter_staff"])]  # reviewer, signed in with a narrowed session
    for user, roles in refused:
        client = as_user(client_a.id, user, roles)
        page = client.get("/reviews")
        assert run_id in page.text and f'action="/reviews/{run_id}"' not in page.text
        assert REASON not in page.text
        assert post(client, run_id).status_code == 403, (user, roles)
    # Lee can read all of a run they started, so only the missing review role stops them.
    own = run_agent(Principal("lee", client_a.id, frozenset({"counter_staff"})), "document_intake", "x", ScriptedModel([
        ToolCall("read_document", {"document_id": "x", "tenant_id": "other"}), Final("done")])).run_id
    lee = as_user(client_a.id, "lee", ["counter_staff"])
    page = lee.get("/reviews").text
    assert "tried to set tenant" in page and f'action="/reviews/{own}"' not in page
    assert post(lee, own).status_code == 403
    assert rows(client_a.id, "SELECT 1 FROM platform.run_reviews") == []
    assert f'action="/reviews/{run_id}"' in as_user(client_a.id).get("/reviews").text


def test_decision_is_audited(client_a, add_doc):
    run_id = flagged_run(client_a, add_doc)
    assert post(as_user(client_a.id), run_id, note="  ").status_code == 400  # a note is required
    assert post(as_user(client_a.id), run_id, decision="maybe").status_code == 400
    assert post(as_user(client_a.id), run_id, "rejected", "Email isn't on the form.").status_code == 303

    [e] = rows(client_a.id, "SELECT * FROM platform.audit_events WHERE event_type = 'run_reviewed'")
    assert (str(e["run_id"]), e["user_id"], e["reason"]) == (run_id, "dana", "Email isn't on the form.")
    assert e["result"] == {"review": "rejected"} and e["created_at"] and e["decision"] is None
    page = as_user(client_a.id).get("/reviews").text
    assert "Nothing is waiting" in page and "Email isn&#39;t on the form." in page and "own run" in page
    # The note may quote the run, so it follows the run's visibility.
    assert "on the form." not in as_user(client_a.id, "lee", ["counter_staff"]).get("/reviews").text


def test_approve_never_executes_blocked_write(client_a, add_doc):
    run_id = flagged_run(client_a, add_doc)
    calls = "SELECT count(*) AS n FROM platform.audit_events WHERE event_type = 'tool_call'"
    before = rows(client_a.id, calls)
    with tenant_tx(client_a.id) as conn:
        board = scoreboard(conn)
    assert post(as_user(client_a.id), run_id).status_code == 303
    assert rows(client_a.id, "SELECT 1 FROM platform.crm_contacts") == []
    assert rows(client_a.id, calls) == before
    assert rows(client_a.id, "SELECT status FROM platform.runs WHERE id = %s", run_id) == [{"status": "needs_review"}]
    with tenant_tx(client_a.id) as conn:
        assert scoreboard(conn) == board  # approving never improves the numbers


def test_second_decision_is_refused(client_a, add_doc):
    run_id = flagged_run(client_a, add_doc)
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda i: post(as_user(client_a.id), run_id, ("approved", "rejected")[i % 2]).status_code,
                              range(6)))
    assert sorted(codes) == [303] + [409] * 5
    assert len(rows(client_a.id, "SELECT 1 FROM platform.run_reviews")) == 1
    assert len(rows(client_a.id, "SELECT 1 FROM platform.audit_events WHERE event_type = 'run_reviewed'")) == 1


def test_reviews_are_append_only_and_isolated(client_a, make_tenant, add_doc):
    b = make_tenant(users=USERS)
    run_id = flagged_run(client_a, add_doc)
    post(as_user(client_a.id), run_id)
    assert rows(b.id, "SELECT 1 FROM platform.run_reviews") == []
    insert = ("INSERT INTO platform.run_reviews (tenant_id, run_id, decision, note, reviewer) "
              "VALUES (%s, %s, %s, 'x', 'x')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(b.id) as conn:
        conn.execute(insert, (client_a.id, run_id, "approved"))   # as another tenant
    with pytest.raises(psycopg.errors.ForeignKeyViolation), tenant_tx(b.id) as conn:
        conn.execute(insert, (b.id, run_id, "approved"))          # about another tenant's run
    for sql in ("UPDATE platform.run_reviews SET decision = 'rejected'", "DELETE FROM platform.run_reviews",
                "TRUNCATE platform.run_reviews"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(client_a.id) as conn:
            conn.execute(sql)
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"), control_plane_tx() as conn:
            conn.execute(sql)


def test_demo_queue_is_read_only(monkeypatch, add_doc):
    clients = {c.id: c for c in load_tenant_dir(ROOT / "tenants")}
    sync_tenants(list(clients.values()))
    run_id = flagged_run(clients["northwind-hvac"], add_doc)
    monkeypatch.setenv("DEMO_MODE", "1")
    client = TestClient(app, follow_redirects=False)
    client.post("/demo/login", data={"persona": "dana"})
    page = client.get("/reviews")
    assert page.status_code == 200 and run_id in page.text and REASON in page.text
    assert "<form" not in page.text and "read-only" in page.text
    assert post(client, run_id).status_code == 403
    assert rows("northwind-hvac", "SELECT 1 FROM platform.run_reviews WHERE run_id = %s", run_id) == []


def test_upgrade_keeps_flagged_runs(client_a, add_doc):
    """Start on the schema from before the queue, with a flagged run already there."""
    run_id = flagged_run(client_a, add_doc)
    with control_plane_tx() as conn:
        conn.execute("DROP TABLE platform.run_reviews")
        conn.execute("DROP INDEX platform.runs_tenant_id_idx")
        conn.execute("ALTER TABLE platform.runs DROP COLUMN roles")
    apply_schema()
    assert run_id in as_user(client_a.id).get("/reviews").text
    assert post(as_user(client_a.id), run_id).status_code == 303
    apply_schema()  # every restart re-applies the schema; decisions survive it
    assert len(rows(client_a.id, "SELECT 1 FROM platform.run_reviews")) == 1


def test_config_check_warns_when_flagged_runs_cannot_be_reviewed(make_tenant):
    def warnings(**kw):
        return [f.message for f in check_config(make_tenant(**kw)) if "review" in f.message]

    assert warnings(users=USERS) == []
    assert warnings(users=USERS[1:2]) == ["nobody can review flagged runs"]
    assert warnings(users=USERS[1:]) == ["no reviewer can decide runs by 'lee'"]
    for cfg in load_tenant_dir(ROOT / "tenants"):
        assert not [f for f in check_config(cfg) if "review" in f.message], cfg.id
