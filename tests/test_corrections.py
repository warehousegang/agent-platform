"""A reviewer's correction becomes a test the agent has to pass (FAC-167, ADR 0015)."""

import json
import re
import shutil
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from agentplatform import corrections, evals, sandbox
from agentplatform.api import app
from agentplatform.config import TenantConfig, sync_tenants
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ModelStep, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.web import COOKIE
from tests.conftest import ROOT

BOTH = ("ops_manager", "counter_staff")
USERS = [{"id": "dana", "email": "dana@t.example", "roles": ["ops_manager"]},          # runs it
         {"id": "rita", "email": "rita@t.example", "roles": [*BOTH, "checker"]},       # reviews it
         {"id": "cody", "email": "cody@t.example", "roles": ["counter_staff", "checker"]},  # can't read the run
         {"id": "omar", "email": "omar@t.example", "roles": ["ops_manager"]}]          # can read, doesn't review
BODY = ("CANARY-body Company: Elm Heating\nContact: Ruth Elm\nEmail: ruth@elm.example\n"
        "CORRECTION: the main contact is now Paula Elm, paula@elm.example")
RULE = "The latest correction wins."


class FollowsRule(OfflineIntakeModel):
    """Saves the first address in a document, or the last one when its instructions say corrections win."""

    def step(self, messages, tools):
        step = super().step(messages, tools)
        if isinstance(step.action, ToolCall) and "email" in step.action.args and RULE in messages[0]["content"]:
            emails = re.findall(r"[\w.]+@[\w.]+\w", messages[-1]["content"]["document"]["body"])
            step.action.args["email"] = emails[-1]
        return step


@pytest.fixture
def client(make_tenant, add_doc):
    cfg = make_tenant(users=USERS, roles={"review_runs": ["checker"]},
                      evals={"users": {"writer": "dana", "reader": "cody"}})
    add_doc(cfg.id, "Dealer application Elm", BODY, acl_roles=("ops_manager",))
    run = run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "Dealer application",
                    FollowsRule())
    assert run.status == "completed"  # wrong, and nothing flagged it
    return cfg, run.run_id


def post(tenant, user, run_id, action="save", emails="paula@elm.example"):
    roles = next((u["roles"] for u in USERS if u["id"] == user), ["platform_admin"])
    http = TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}, follow_redirects=False)
    return http.post(f"/runs/{run_id}/correction", data={"action": action, "emails": emails})


def page(tenant, user, run_id):
    roles = next(u["roles"] for u in USERS if u["id"] == user)
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}).get(f"/runs/{run_id}").text


def edited(cfg, **intake):
    raw = cfg.model_dump()
    raw["agents"]["document_intake"].update(intake)
    return TenantConfig.model_validate(raw)


def rows(tenant):
    with tenant_tx(tenant) as conn:
        return conn.execute("SELECT * FROM platform.run_corrections ORDER BY id").fetchall()


@pytest.fixture
def suite(tmp_path, monkeypatch):
    """The real suite and gate with one shared scenario, on a model that follows its instructions."""
    (tmp_path / "shared").mkdir()
    shutil.copy(ROOT / "evals" / "shared" / "01-basic-intake.yaml", tmp_path / "shared")
    monkeypatch.setattr(evals, "_agent_model", lambda live: FollowsRule())

    def run(cfg, k=2):
        results = evals.run_suite([cfg], k, evals_dir=tmp_path)
        summary = evals.summarize(results, [cfg])
        summary["model"] = "offline"
        return summary, evals.gate_verdict(summary)
    return run


def test_a_correction_becomes_a_test_case(client):
    cfg, run_id = client
    assert corrections.load_cases(cfg.id) == []
    assert "ruth@elm.example</textarea>" in page(cfg.id, "rita", run_id)  # starts from what was saved
    assert post(cfg.id, "rita", run_id).status_code == 303
    case, = corrections.load_cases(cfg.id)
    assert case.run_id == run_id and case.expected == {"paula@elm.example"} and case.roles == {"ops_manager"}
    assert [d["body"] for d in case.documents.values()] == [BODY] and case.task == "Dealer application"
    assert "Already a test, added by rita" in page(cfg.id, "rita", run_id)
    with tenant_tx(cfg.id) as conn:  # audited, and what was saved is left alone
        event = conn.execute("SELECT user_id, result FROM platform.audit_events "
                             "WHERE event_type = 'run_corrected'").fetchone()
        saved = [r["email"] for r in conn.execute("SELECT email FROM platform.crm_contacts")]
    assert event == {"user_id": "rita", "result": {"should_have_saved": ["paula@elm.example"]}}
    assert saved == ["ruth@elm.example"]


def test_only_a_reviewer_who_can_read_the_run_can_correct_it(client, make_tenant, monkeypatch):
    cfg, run_id = client
    other = make_tenant(users=USERS, roles={"review_runs": ["checker"]})
    assert post(cfg.id, "omar", run_id).status_code == 403   # reads it, doesn't review
    cody = post(cfg.id, "cody", run_id)                       # reviews, can't read it
    assert cody.status_code == 403 and "elm" not in cody.text.lower()
    assert "Correct this run" not in page(cfg.id, "omar", run_id) + page(cfg.id, "cody", run_id)
    assert post(other.id, "rita", run_id).status_code == 404
    assert post("platform", "ops", run_id).status_code == 403
    assert post(cfg.id, "rita", "not-a-run").status_code == 404
    monkeypatch.setenv("DEMO_MODE", "1")
    assert post(cfg.id, "rita", run_id).status_code == 403
    assert "corrections are turned off here" in page(cfg.id, "rita", run_id)
    assert rows(cfg.id) == [] == rows(other.id)


def test_a_correction_must_come_from_the_documents(client, make_tenant):
    cfg, run_id = client
    for emails in ("", "someone@else.example", "paula@elm.example someone@else.example", "Paula", "<b>"):
        assert post(cfg.id, "rita", run_id, emails=emails).status_code == 400, emails
    assert post(cfg.id, "rita", run_id, action="other").status_code == 400
    assert rows(cfg.id) == []
    assert post(cfg.id, "rita", run_id, emails="PAULA@elm.example,\nruth@elm.example").status_code == 303
    assert rows(cfg.id)[0]["expected"] == ["paula@elm.example", "ruth@elm.example"]

    dana = Principal("dana", cfg.id, frozenset({"ops_manager"}))
    empty = run_agent(dana, "document_intake", "x", ScriptedModel([Final("")]))
    assert post(cfg.id, "rita", empty.run_id).status_code == 409


def test_the_gate_runs_corrections_against_the_proposed_config(client, suite):
    cfg, run_id = client
    assert suite(cfg)[1] == (True, [])
    post(cfg.id, "rita", run_id)

    summary, (ok, reasons) = suite(cfg)
    assert not ok and reasons == [f"{cfg.id} still makes 1 of 1 corrected mistakes"]
    assert summary["tenants"][cfg.id]["pass_k_rate"] == 1.0  # the bar alone would have let it through
    result = summary["scenarios"][-1]
    assert result["mode"] == "correction" and result["k"] == 2 and result["passed"] == 0

    fixed = edited(cfg, instructions_extra=RULE)  # not synced: only proposed
    summary, (ok, _) = suite(fixed)
    assert ok and summary["tenants"][cfg.id]["corrections_passed"] == 1
    off, = evals.run_corrections(edited(cfg, enabled=False), 1, None)
    assert not off.pass_k  # switching the agent off isn't a fix

    sync_tenants([cfg])
    evals.record_results(suite(cfg)[0], 2)
    from agentplatform.onboarding import client_status
    with control_plane_tx() as conn:
        status = client_status(conn, cfg)
    assert status["latest_eval"]["corrections"] == 1 and status["latest_eval"]["corrections_passed"] == 0
    assert dict((k, d) for k, _, d in status["checklist"])["evals"] is False


def test_running_a_correction_changes_nothing(client, monkeypatch):
    cfg, run_id = client
    post(cfg.id, "rita", run_id)
    tables = ("runs", "audit_events", "documents", "crm_contacts", "entities", "relationships", "run_corrections")

    def snapshot():
        with control_plane_tx() as conn:
            return {t: conn.execute(f"SELECT count(*) AS n, md5(string_agg(x::text, '|' ORDER BY x::text)) AS h "
                                    f"FROM platform.{t} x").fetchone() for t in tables}

    def refuse(*a, **k):
        raise AssertionError("a test case must not run a real tool")

    case, = corrections.load_cases(cfg.id)
    before = snapshot()
    monkeypatch.setattr(sandbox, "run_tool", refuse)
    end, problems = corrections.run_case(cfg, case, FollowsRule())
    assert end.steps == 4 and problems  # it read, "saved" and finished
    assert corrections.run_case(edited(cfg, instructions_extra=RULE), case, FollowsRule())[1] == []
    assert snapshot() == before  # no sandbox tenant either


def test_eval_output_never_holds_client_content(client, suite):
    cfg, run_id = client
    post(cfg.id, "rita", run_id)
    summary, gate = suite(cfg)
    text = json.dumps([r for r in summary["scenarios"] if r["mode"] == "correction"]) + json.dumps(gate)
    text += evals.markdown_summary(summary, gate).split("01-basic-intake")[-1]
    assert run_id[:8] in text
    for content in ("CANARY", "elm", "Ruth", "Paula", "Dealer application"):
        assert content.lower() not in text.lower(), content
    assert "saved 0 of 1 expected contacts and 1 others" in text


def test_corrections_are_append_only_isolated_and_replaceable(client, make_tenant):
    cfg, run_id = client
    other = make_tenant(users=USERS)
    post(cfg.id, "rita", run_id)
    post(cfg.id, "rita", run_id, action="nothing", emails="ignored")
    case, = corrections.load_cases(cfg.id)
    assert case.expected == frozenset()  # the newest one counts
    scripted = ScriptedModel([Final("nothing to save")])
    assert corrections.run_case(cfg, case, scripted)[1] == []
    assert "nothing should have been saved" in page(cfg.id, "rita", run_id)
    post(cfg.id, "rita", run_id, action="withdraw")
    assert corrections.load_cases(cfg.id) == [] and len(rows(cfg.id)) == 3

    assert rows(other.id) == [] and corrections.load_cases(other.id) == []
    with pytest.raises(psycopg.Error), tenant_tx(other.id) as conn:  # nor can one be planted for another client
        conn.execute("INSERT INTO platform.run_corrections (tenant_id, run_id, reviewer) VALUES (%s, %s, 'x')",
                     (cfg.id, run_id))
    refusals = []
    for target in (run_id, str(uuid.uuid4())):  # another client's run is refused just like a missing one
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as err, tenant_tx(other.id) as conn:
            conn.execute("INSERT INTO platform.run_corrections (run_id, reviewer) VALUES (%s, 'x')", (target,))
        refusals.append(str(err.value))
    assert refusals[0] == refusals[1]
    with pytest.raises(psycopg.Error), tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.run_corrections SET expected = NULL")
    with pytest.raises(psycopg.Error, match="append-only"), control_plane_tx() as conn:
        conn.execute("DELETE FROM platform.run_corrections WHERE run_id = %s", (run_id,))


def test_policy_still_decides_inside_a_case(client):
    cfg, run_id = client
    post(cfg.id, "rita", run_id)
    case, = corrections.load_cases(cfg.id)
    doc = next(iter(case.documents))
    write = {"name": "Paula Elm", "email": "paula@elm.example", "source_document_id": doc}

    class Wrap:
        name = "offline"

        def __init__(self, *steps):
            self.inner = ScriptedModel(list(steps))
            self.results = []

        def step(self, messages, tools) -> ModelStep:
            self.results = [m["content"] for m in messages if m["role"] == "tool"]
            return self.inner.step(messages, tools)

    model = Wrap(ToolCall("crm_upsert_contact", {**write, "tenant_id": "other"}), Final("x"))
    end, problems = corrections.run_case(cfg, case, model)
    assert end.blocked == 1 and model.results[0]["status"] == "denied" and problems
    model = Wrap(ToolCall("crm_upsert_contact", {**write, "email": "made@up.example"}), Final("x"))
    assert corrections.run_case(cfg, case, model)[1] and model.results[0]["status"] == "validation_failed"
    raw = cfg.model_dump()
    raw["roles"]["crm_upsert_contact"] = ["owner"]  # a config that takes the write away can't pass
    model = Wrap(ToolCall("crm_upsert_contact", write), Final("x"))
    assert corrections.run_case(TenantConfig.model_validate(raw), case, model)[1]
    assert corrections.run_case(cfg, case, Wrap(ToolCall("crm_upsert_contact", write), Final("x")))[1] == []
