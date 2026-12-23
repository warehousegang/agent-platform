"""Any finished run can be worked out again from its log, with no side effects (FAC-166, ADR 0014)."""

import copy

import psycopg
import pytest
from fastapi.testclient import TestClient

from agentplatform import replay as rp
from agentplatform import runtime, sandbox
from agentplatform.api import app
from agentplatform.config import TenantConfig, sync_tenants
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ModelError, OfflineIntakeModel, RunawayModel, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.web import COOKIE
from tests.conftest import dealer_application

ROLES = ("ops_manager", "counter_staff")
USERS = [{"id": "bo", "email": "bo@t.example", "roles": list(ROLES)},
         {"id": "ann", "email": "ann@t.example", "roles": list(ROLES)},
         {"id": "sam", "email": "sam@t.example", "roles": ["counter_staff"]}]
TABLES = ("runs", "audit_events", "documents", "crm_contacts", "entities", "relationships", "run_reviews")


def ann(tenant):
    return Principal("ann", tenant, frozenset(ROLES))


def go(cfg, model, task="Dealer application"):
    return run_agent(ann(cfg.id), "document_intake", task, model)


def replayed(tenant, run_id, who=None):
    with tenant_tx(tenant) as conn:
        return rp.replay_run(conn, who or ann(tenant), run_id)


def logged(tenant, run_id):
    """The run and its log, as plain data to tamper with."""
    seen = {}
    real = rp.replay

    def spy(run, log, cfg, roles, today=False):
        if not today:
            seen.update(run=copy.deepcopy(run), log=copy.deepcopy(log), cfg=cfg, roles=roles)
        return real(run, log, cfg, roles, today)

    rp.replay = spy
    try:
        replayed(tenant, run_id)
    finally:
        rp.replay = real
    return seen


@pytest.fixture
def intake(make_tenant, add_doc):
    cfg = make_tenant(users=USERS)
    add_doc(cfg.id, "Dealer application Elm", dealer_application("Elm Heating", "Ana Ruiz", "ana@elm.example"))
    run = go(cfg, OfflineIntakeModel())
    assert run.status == "completed" and run.steps == 4
    return cfg, run


def test_replay_reproduces_a_run(intake):
    cfg, run = intake
    out = replayed(cfg.id, run.run_id)
    for r in (out["recorded"], out["today"]):
        assert r["same"] and r["steps"] == 4 and r["status"] == "completed" and r["difference"] is None


def test_every_kind_of_ending_replays(make_tenant, add_doc, monkeypatch):
    class Broken:
        name = "offline"

        def step(self, messages, tools):
            raise ModelError("provider down")

    def finish(expected, model, budgets=None, tool=None, clock=None):
        cfg = make_tenant(users=USERS, budgets=budgets or {})
        doc = add_doc(cfg.id, "Memo", "Company: Elm\nContact: Ana\nEmail: ana@elm.example")
        with monkeypatch.context() as m:
            if tool:
                m.setattr(sandbox, "run_tool", tool)
            if clock:
                ticks = iter(clock)
                m.setattr(runtime.time, "monotonic", lambda: next(ticks, clock[-1]))
            run = go(cfg, model(doc))
        assert (run.status, expected[1] in (run.stop_reason or "")) == (expected[0], True), run
        out = replayed(cfg.id, run.run_id)
        assert out["recorded"]["same"] and out["today"]["same"], (expected, out)
        assert out["recorded"]["status"] == expected[0]

    def stopped(*a):
        raise sandbox.ToolStopped("killed by the sandbox: time limit 5s exceeded")

    search = ToolCall("search_documents", {"query": "memo"})
    finish(("needs_review", "tenant or identity"), lambda d: ScriptedModel(
        [ToolCall("read_document", {"document_id": d, "tenant_id": "other"}), Final("x")]))
    finish(("completed", ""), lambda d: ScriptedModel([ToolCall("no_such_tool", {}), Final("x")]))
    finish(("needs_review", "failed validation"), lambda d: ScriptedModel([ToolCall("crm_upsert_contact", {
        "name": "Eve", "email": "eve@evil.example", "source_document_id": d}), Final("x")]))
    finish(("failed", "time limit"), lambda d: ScriptedModel([search]), tool=stopped)
    finish(("needs_review", "blocked action"), lambda d: ScriptedModel([search, Final("x")]),
           tool=lambda *a: sandbox.Outcome({"status": "blocked", "reason": "network"}, blocked=True))
    finish(("needs_review", "reported an error"), lambda d: ScriptedModel([search, Final("x")]),
           tool=lambda *a: sandbox.Outcome({"status": "error", "needs_review": True}))
    finish(("stopped_budget", "step limit"), lambda d: RunawayModel(), budgets={"max_steps": 3})
    finish(("stopped_budget", "token budget"), lambda d: RunawayModel(), budgets={"max_tokens_per_run": 2000})
    finish(("stopped_budget", "cost budget"), lambda d: RunawayModel(), budgets={"max_cost_usd_per_run": 0.000001})
    finish(("failed", "model error: provider down"), lambda d: Broken())
    finish(("stopped_budget", "wall-clock"), lambda d: ScriptedModel([search] * 5),
           tool=lambda *a: sandbox.Outcome({"status": "ok"}), clock=[0.0, 1.0, 2.0, 100000.0])


def test_replay_has_no_side_effects(intake, monkeypatch):
    cfg, run = intake

    def snapshot():
        with control_plane_tx() as conn:
            return {t: conn.execute(f"SELECT md5(string_agg(x::text, '|' ORDER BY x::text)) AS h FROM platform.{t} x "
                                    "WHERE tenant_id = %s", (cfg.id,)).fetchone()["h"] for t in TABLES}

    before = snapshot()

    def refuse(*a, **k):
        raise AssertionError("a replay must not do this")

    monkeypatch.setattr(sandbox, "run_tool", refuse)
    monkeypatch.setattr(runtime, "_audit", refuse)
    monkeypatch.setattr(OfflineIntakeModel, "step", refuse)
    assert replayed(cfg.id, run.run_id)["recorded"]["same"]
    assert snapshot() == before
    with tenant_tx(cfg.id) as conn:  # and the database itself would refuse a write
        rp.replay_run(conn, ann(cfg.id), run.run_id)
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("UPDATE platform.runs SET status = 'completed'")


def test_replay_reports_a_record_that_does_not_add_up(intake):
    cfg, run = intake

    def tampered(change):
        r = logged(cfg.id, run.run_id)
        change(r)
        return rp.replay(r["run"], r["log"], r["cfg"], r["roles"])

    assert tampered(lambda r: None)["same"]
    steps = {
        "decision": lambda r: r["log"][2].update(decision="deny", reason="tool is outside this run's scope"),
        "input": lambda r: r["log"][4]["input"].update(document_id="another"),
        "tokens": lambda r: r["log"][1].update(tokens=1),
        "cost": lambda r: r["log"][1].update(cost_usd=0.5),
        "missing step": lambda r: r["log"].pop(3),
        "missing call": lambda r: r["log"].pop(6),
        "extra call": lambda r: r["log"].insert(7, r["log"][6]),
        "ending": lambda r: r["log"][-1]["result"].update(output="Saved 50 contacts."),
        "roles": lambda r: r.update(roles=frozenset({"nobody"})),
    }
    for name, change in steps.items():
        out = tampered(change)
        assert not out["same"] and out["difference"], name

    # The log can't be edited, but a run's own row can, so its totals are checked against the log.
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.runs SET cost_usd = 0 WHERE id = %s", (run.run_id,))
    assert "cost was" in replayed(cfg.id, run.run_id)["recorded"]["difference"]


def test_replay_under_todays_rules_shows_the_first_difference(intake):
    cfg, run = intake

    def under(change):
        raw = cfg.model_dump()
        change(raw)
        sync_tenants([TenantConfig.model_validate(raw)])
        out = replayed(cfg.id, run.run_id, Principal("bo", cfg.id, frozenset(ROLES)))
        assert out["recorded"]["same"]  # its own rules were recorded with it
        return out["today"]

    out = under(lambda c: c["roles"].update(crm_upsert_contact=["owner"]))
    assert not out["same"] and out["step"] == 3 and "crm_upsert_contact was allowed, now denied" in out["difference"]
    out = under(lambda c: c["budgets"].update(max_steps=2))
    assert out["step"] == 2 and "stopped_budget" in out["difference"]
    out = under(lambda c: c["agents"]["document_intake"].update(enabled=False))
    assert "no longer enabled" in out["difference"]
    out = under(lambda c: c["model"].update(usd_per_mtok_input=cfg.model.usd_per_mtok_input * 1.01))
    assert out["same"] and not out["instructions_changed"]  # a new price alone changes no decision
    out = under(lambda c: c["agents"]["document_intake"].update(instructions_extra="Be brief."))
    assert out["same"] and out["instructions_changed"]
    out = under(lambda c: c.update(users=[USERS[0], USERS[1] | {"roles": ["counter_staff"]}]))
    assert not out["same"] and "crm_upsert_contact" in out["difference"]  # Ann lost a role since

    out = under(lambda c: c.update(users=[USERS[0]]))
    assert "no longer registered" in out["difference"]

    # A longer budget: what a stopped run would have done next isn't known, and it says so.
    sync_tenants([cfg])
    short = TenantConfig.model_validate(cfg.model_dump() | {"budgets": {**cfg.budgets.model_dump(), "max_steps": 2}})
    sync_tenants([short])
    stopped = go(short, OfflineIntakeModel())
    sync_tenants([cfg])
    assert "its log stops here" in replayed(cfg.id, stopped.run_id)["today"]["difference"]


def test_log_holds_what_was_known_at_each_step(make_tenant, add_doc):
    cfg = make_tenant(users=USERS, roles={"review_runs": ["ops_manager"]})
    doc = add_doc(cfg.id, "Memo", "what the agent read")
    seen = []

    class Watched(ScriptedModel):
        def step(self, messages, tools):
            seen.append(copy.deepcopy((messages, tools)))
            return super().step(messages, tools)

    run = go(cfg, Watched([ToolCall("read_document", {"document_id": doc}),
                           ToolCall("read_document", {"document_id": doc, "tenant_id": "x"}), Final("done")]))
    r = logged(cfg.id, run.run_id)
    again = []
    real = rp._RecordedModel.step

    def watch(self, messages, tools):
        again.append(copy.deepcopy((messages, tools)))
        return real(self, messages, tools)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(rp._RecordedModel, "step", watch)
        assert rp.replay(r["run"], r["log"], r["cfg"], r["roles"])["same"]
    assert rp._plain(again) == rp._plain(seen) and "what the agent read" in str(again[1])

    page = TestClient(app, cookies={COOKIE: issue_user_token("ann", cfg.id, list(ROLES))}, follow_redirects=False)
    assert page.post(f"/reviews/{run.run_id}", data={"decision": "rejected", "note": "no"}).status_code == 303
    with tenant_tx(cfg.id) as conn:
        rows = conn.execute("SELECT id, event_type, context FROM platform.audit_events WHERE run_id = %s ORDER BY id",
                            (run.run_id,)).fetchall()
    assert rows[-1]["event_type"] == "run_reviewed"
    assert rows[-1]["context"] == {"roles": sorted(ROLES), "last_event_seen": rows[-2]["id"]}
    assert replayed(cfg.id, run.run_id)["recorded"]["same"]  # a review doesn't change the run


def test_replay_follows_the_run_trail_rules(intake, make_tenant):
    cfg, run = intake
    other = make_tenant(users=USERS)

    def get(tenant, user, roles):
        token = issue_user_token(user, tenant, list(roles))
        return (TestClient(app, headers={"Authorization": f"Bearer {token}"}).get(f"/v1/runs/{run.run_id}/replay"),
                TestClient(app, cookies={COOKIE: token}).get(f"/runs/{run.run_id}"))

    api, page = get(cfg.id, "ann", ROLES)
    assert api.status_code == 200 and api.json()["recorded"]["same"] and "As they are today" in page.text
    api, page = get(cfg.id, "sam", ["counter_staff"])  # covers only one of the run's roles
    assert api.status_code == 403 and "crm_upsert" not in api.text
    assert page.status_code == 200 and "As they are today" not in page.text
    api, page = get(other.id, "ann", ROLES)
    assert api.status_code == page.status_code == 404
    api, _ = get("platform", "ops", ["platform_admin"])
    assert api.status_code == 403
    # The rules and instructions behind a replay aren't sent to anyone.
    api, _ = get(cfg.id, "ann", ROLES)
    assert "You are an agent" not in api.text and "budgets" not in api.text


def test_replay_record_is_append_only_and_isolated(intake, make_tenant):
    cfg, run = intake
    other = make_tenant(users=USERS)
    with tenant_tx(other.id) as conn:
        assert conn.execute("SELECT id FROM platform.audit_events WHERE context IS NOT NULL").fetchall() == []
    with pytest.raises(psycopg.Error), tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.audit_events SET context = NULL")
    with pytest.raises(psycopg.Error, match="append-only"), control_plane_tx() as conn:
        conn.execute("UPDATE platform.audit_events SET context = NULL WHERE run_id = %s", (run.run_id,))


def test_older_runs_say_they_cannot_be_replayed(make_tenant):
    cfg = make_tenant(users=USERS)
    with tenant_tx(cfg.id) as conn:
        old, unfinished = [conn.execute(
            "INSERT INTO platform.runs (user_id, agent, status, roles) "
            "VALUES ('ann', 'document_intake', 'completed', %s) RETURNING id::text",
            (list(ROLES),)).fetchone()["id"] for _ in range(2)]
        conn.execute("INSERT INTO platform.audit_events (run_id, user_id, event_type) "
                     "VALUES (%s, 'ann', 'run_started')", (old,))
        conn.execute("INSERT INTO platform.audit_events (run_id, user_id, event_type, context) "
                     "VALUES (%s, 'ann', 'run_started', '{}')", (unfinished,))
    page = TestClient(app, cookies={COOKIE: issue_user_token("ann", cfg.id, list(ROLES))})
    for run_id, message in ((old, "before replays were recorded"), (unfinished, "hasn't finished")):
        with pytest.raises(rp.ReplayError, match=message):
            replayed(cfg.id, run_id)
        assert page.get(f"/runs/{run_id}").status_code == 200
    assert "before replays were recorded" in page.get(f"/runs/{old}").text
