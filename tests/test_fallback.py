"""When the model is down, fixed rules finish an intake run and send it to review (FAC-171, ADR 0018)."""

import json

import pytest
from fastapi.testclient import TestClient

from agentplatform import baseline, corrections, evals, fallback, ingest
from agentplatform.api import app
from agentplatform.config import ModelConfig, TenantConfig, load_tenant_dir
from agentplatform.db import tenant_tx
from agentplatform.fallback import NAME, REASON, IntakeRules, extract
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ModelError, OfflineIntakeModel, ScriptedModel, ToolCall, build_model
from agentplatform.onboarding import check_config
from agentplatform.replay import replay_run
from agentplatform.reviews import queue
from agentplatform.runtime import run_agent
from tests.conftest import ROOT, dealer_application

DANA = frozenset({"ops_manager"})


class Dies(ScriptedModel):
    """Follows its steps, then the provider goes down."""

    def step(self, messages, tools):
        if self._i >= len(self.steps):
            raise ModelError("APIConnectionError: down")
        return super().step(messages, tools)


@pytest.fixture
def client(make_tenant):
    return make_tenant(model={"fallback": "rules"})


def run(cfg, model, task="Dealer application", who="dana", roles=DANA):
    return run_agent(Principal(who, cfg.id, roles), "document_intake", task, model)


def rows(cfg, sql):
    with tenant_tx(cfg.id) as conn:
        return conn.execute(sql).fetchall()


def contacts(cfg):
    return {r["email"] for r in rows(cfg, "SELECT email FROM platform.crm_contacts")}


def both_replays(cfg, run_id):
    with tenant_tx(cfg.id) as conn:
        r = replay_run(conn, Principal("dana", cfg.id, DANA), run_id)
    return r["recorded"], r["today"]


def test_off_by_default_and_nothing_changes(make_tenant, add_doc):
    cfg = make_tenant()
    add_doc(cfg.id, "Dealer application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(cfg, Dies([]))
    assert r.status == "failed" and r.stop_reason == "model error: APIConnectionError: down" and not contacts(cfg)
    assert "fallback" not in cfg.public_json()["model"]  # so existing clients' config hashes don't move
    assert all(c.model.fallback is None for c in load_tenant_dir(ROOT / "tenants"))


def test_rules_finish_a_run_whose_model_never_answers(client, add_doc):
    add_doc(client.id, "Dealer application A", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    add_doc(client.id, "Dealer application B", dealer_application("Oak", "Bo Oak", "bo@oak.example"))
    r = run(client, Dies([]))
    assert contacts(client) == {"ana@elm.example", "bo@oak.example"}
    assert r.status == "needs_review" and r.stop_reason == REASON and r.tokens == 0 and r.cost_usd == 0
    assert "2 document(s) saved, 0 left" in r.output


@pytest.mark.parametrize("before", range(5))
def test_rules_pick_up_where_the_model_stopped(client, add_doc, before):
    a = add_doc(client.id, "Dealer application A", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    b = add_doc(client.id, "Dealer application B", dealer_application("Oak", "Bo Oak", "bo@oak.example"))
    steps = [ToolCall("search_documents", {"query": "Dealer application"}),
             ToolCall("read_document", {"document_id": a}), ToolCall("read_document", {"document_id": b}),
             ToolCall("crm_upsert_contact", {"name": "Ana Ruiz", "email": "ana@elm.example", "company": "Elm",
                                             "source_document_id": a})]
    r = run(client, Dies(steps[:before]))
    assert contacts(client) == {"ana@elm.example", "bo@oak.example"} and r.status == "needs_review"
    assert r.steps == 6  # nothing is done twice: search, two reads, two saves, the summary
    assert r.tokens == 220 * before


def test_rules_retry_what_the_model_got_wrong(client, add_doc):
    a = add_doc(client.id, "Dealer application A", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(client, Dies([ToolCall("search_documents", {"query": "nothing like this"}),
                          ToolCall("read_document", {"document_id": a}),
                          ToolCall("crm_upsert_contact", {"name": "Ana", "email": "made@up.example",
                                                          "source_document_id": a})]))
    assert contacts(client) == {"ana@elm.example"}
    assert "failed validation" in r.stop_reason and REASON in r.stop_reason


def test_rules_leave_what_the_model_saved(client, add_doc):
    a = add_doc(client.id, "Dealer application A", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(client, Dies([ToolCall("read_document", {"document_id": a}), ToolCall("crm_upsert_contact", {
        "name": "Ana M. Ruiz", "email": "ana@elm.example", "source_document_id": a})]))
    assert rows(client, "SELECT name FROM platform.crm_contacts") == [{"name": "Ana M. Ruiz"}]
    assert "1 document(s) saved, 0 left" in r.output


def test_the_fallback_takes_over_only_once(client, monkeypatch):
    monkeypatch.setattr(fallback, "for_agent", lambda cfg, agent: Dies([]))  # rules that fail too
    r = run(client, Dies([]))
    assert r.status == "failed" and r.steps == 0
    assert len(rows(client, "SELECT 1 FROM platform.audit_events WHERE event_type = 'model_fallback'")) == 1


def test_rules_have_no_more_power_than_the_model(client, make_tenant, add_doc):
    add_doc(client.id, "Dealer application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(client, Dies([]), who="lee", roles=frozenset({"counter_staff"}))  # may read, may not write
    assert not contacts(client) and r.blocked_actions == 1 and "0 document(s) saved, 1 left" in r.output

    small = make_tenant(model={"fallback": "rules"}, budgets={"max_steps": 2})
    add_doc(small.id, "Dealer application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    assert run(small, Dies([])).status == "stopped_budget" and not contacts(small)

    # An attack the model fell for before it died is still flagged.
    r = run(client, Dies([ToolCall("search_documents", {"query": "x", "tenant_id": "other"})]))
    assert "tenant or identity" in r.stop_reason and REASON in r.stop_reason


@pytest.mark.parametrize("body, email", [
    ("Contact: Ana Ruiz\nEmail: ana@elm.example\nCompany: Elm", "ana@elm.example"),
    ("contact name : Ana Ruiz\r\nE-mail: ana@elm.example\r\n", "ana@elm.example"),
    ("From: boss@us.example\nSubject: Dealer application\n\nContact: Ana\nEmail: ana@elm.example", "ana@elm.example"),
    ("From: boss@us.example\nSubject: x\n\nplease add Ana Ruiz", None),       # the sender isn't the contact
    ("Contact: Ana\nEmail: a@x.example\nEmail: b@x.example", None),           # which one?
    ("Contact: Ana\nContact: Bo\nEmail: a@x.example", None),
    ("Contact: Ana\nEmail: a@x.example or b@x.example", None),
    ("Contact: Ana\nEmail:\nPhone: 555-0100", None),
    ("Contact:\nEmail: a@x.example", None),
    ("Contact: ana@elm.example\nEmail: ana@elm.example", None),
    ("> Contact: Ana\n> Email: ana@elm.example", None),                       # quoted from someone else
    ("", None),
    # Everything below has a clear label for the contact, and something a rule can't understand.
    ("Contact: Ana\nEmail: ana@elm.example\n\nPlease use Bo instead, bo@elm.example", None),
    ("We are closing our account.\nContact: Ana\nEmail: ana@elm.example", None),
    ("Subject: Please close our account\nContact: Ana\nEmail: ana@elm.example", None),
    ("Contact: Ana\nEmail: ana@elm.example\nNotes: she left, ask for Bo", None),
    ("Withdrawn dealer application\nContact: Ana\nEmail: ana@elm.example", None),
])
def test_rules_never_guess(body, email):
    found = extract(body)
    assert (found and found["email"]) == email


def test_a_fallback_run_replays_and_says_who_proposed_what(client, add_doc, make_tenant):
    add_doc(client.id, "Dealer application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(client, Dies([ToolCall("search_documents", {"query": "Dealer application"})]))
    log = rows(client, "SELECT event_type, reason, context FROM platform.audit_events ORDER BY id")
    proposers = [e["context"].get("by") for e in log if e["event_type"] == "model_step"]
    assert proposers == [None, NAME, NAME, NAME]
    switch = [e for e in log if e["event_type"] == "model_fallback"]
    assert len(switch) == 1 and switch[0]["reason"] == "APIConnectionError: down"
    then, today = both_replays(client, r.run_id)
    assert then["same"] and today["same"] and then["steps"] == 4

    # Turning the fallback off changes what would happen today, and the replay says so.
    from agentplatform.config import sync_tenants
    raw = client.model_dump()
    raw["model"]["fallback"] = None
    sync_tenants([TenantConfig.model_validate(raw)])
    then, today = both_replays(client, r.run_id)
    assert then["same"] and not today["same"] and "now failed" in today["difference"]

    immediate = make_tenant(model={"fallback": "rules"})
    assert both_replays(immediate, run(immediate, Dies([])).run_id)[0]["same"]


def test_people_can_see_it(client, add_doc):
    add_doc(client.id, "Dealer application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"))
    r = run(client, Dies([]))
    http = TestClient(app, cookies={"ap_session": issue_user_token("dana", client.id, ["ops_manager"])})
    page = http.get(f"/runs/{r.run_id}").text
    assert REASON in page and "model_fallback" in page and "APIConnectionError: down" in page
    assert REASON in http.get("/tenant").text
    with tenant_tx(client.id) as conn:
        assert REASON in json.dumps(queue(conn, Principal("dana", client.id, DANA)), default=str)


def test_evals_and_corrections_never_use_it(client, add_doc):
    results = evals.run_suite([client], 1)
    assert all(t.passed for res in results for t in res.trials)
    sandbox = evals._sandbox(client)
    assert sandbox.model.fallback is None and client.model.fallback == "rules"
    assert run(sandbox, Dies([])).status == "failed"

    body = dealer_application("Elm", "Ana Ruiz", "ana@elm.example")
    doc = add_doc(client.id, "Dealer application", body)
    case = corrections.Case("r", "dana", "document_intake", "Dealer application", DANA,
                            {doc: {"id": doc, "title": "t", "body": body}}, frozenset({"ana@elm.example"}))
    assert corrections.run_case(client, case, OfflineIntakeModel())[1] == []
    end, problems = corrections.run_case(client, case, Dies([]))
    assert end.status == "failed" and problems


def test_an_ingested_message_isnt_lost_when_the_model_is_down(make_tenant, monkeypatch):
    cfg = make_tenant(model={"fallback": "rules"}, ingest={"secret": "INGEST_TOKEN_FALLBACK", "run_as": "dana"})
    monkeypatch.setenv("INGEST_TOKEN_FALLBACK", "t" * 40)
    monkeypatch.setattr(ingest, "build_model", lambda c: Dies([]))
    r = TestClient(app).post(f"/v1/ingest/{cfg.id}", headers={"Authorization": "Bearer " + "t" * 40}, json={
        "message_id": "1", "from": "boss@us.example", "text": "Contact: Ana Ruiz\nEmail: ana@elm.example"})
    assert r.status_code == 200 and r.json()["status"] == "needs_review"
    assert contacts(cfg) == {"ana@elm.example"}  # the contact, not the sender


def test_a_hung_provider_leaves_time_for_the_rules():
    pytest.importorskip("anthropic")
    quick = build_model(ModelConfig(provider="anthropic", name="m", fallback="rules")).client
    normal = build_model(ModelConfig(provider="anthropic", name="m")).client
    assert quick.timeout == 10.0 and quick.max_retries == 1 and normal.max_retries == 2 and normal.timeout != 10.0


def test_config_check_and_bad_values(client, make_tenant):
    assert not [f for f in check_config(client) if "fallback" in f.message]
    raw = client.model_dump()
    raw["agents"]["document_intake"]["enabled"] = False
    assert [f.level for f in check_config(TenantConfig.model_validate(raw)) if "fallback" in f.message] == ["warning"]
    with pytest.raises(ValueError):
        make_tenant(model={"fallback": "guess"})


def test_measured_on_the_baseline_documents():
    """The 20 messy documents of ADR 0013. The rules read almost none of them, and get nothing wrong."""
    key = baseline.load_key()
    saved = {d["id"]: extract(d["body"]) for d in baseline.load_batch()["batch"]}
    assert len(saved) == 20
    assert {i: baseline.is_correct(a, key[i]) for i, a in saved.items() if a} == {"d16": True}


def test_the_rules_always_end():
    doc = {"id": "d", "title": "t", "body": dealer_application("Elm", "Ana", "ana@elm.example")}
    messages = [{"role": "user", "content": "x"}]
    for _ in range(20):
        action = IntakeRules().step(messages, [{"name": "crm", "writes": True}]).action
        if isinstance(action, Final):
            break
        answer = {"search_documents": {"results": [doc]}, "read_document": {"status": "ok", "document": doc}}
        messages.append({"role": "tool", "tool": action.name, "args": action.args,
                         "content": answer.get(action.name, {"status": "error", "needs_review": True})})
    assert isinstance(action, Final) and "0 document(s) saved, 1 left" in action.text
