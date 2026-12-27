"""Moving a client from the practice model to Claude, from the site (FAC-187, ADR 0027)."""

from types import SimpleNamespace

import pytest
from conftest import dealer_application
from fastapi.testclient import TestClient
from test_bedrock import HAIKU, bedrock  # noqa: F401
from test_connect_sign_in import client_id  # noqa: F401
from test_documents_page import engineer, rows, signed_in

from agentplatform import baseline, evals, models, switch_model
from agentplatform.api import app
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal
from agentplatform.models import Final, OfflineIntakeModel, ScriptedModel, build_model
from agentplatform.runtime import run_agent
from agentplatform.web import _assigned_configs


@pytest.fixture(autouse=True)
def offered(monkeypatch):
    monkeypatch.setenv("CLIENT_MODEL", HAIKU)


@pytest.fixture
def claude_passes(monkeypatch):
    """Claude answers, and does as well on the tests as the practice model. No request leaves this machine."""
    monkeypatch.setattr(models, "build_model", lambda cfg: ScriptedModel([Final("ok")]))
    monkeypatch.setattr(evals, "_agent_model", lambda live_model: OfflineIntakeModel())


@pytest.fixture
def wait(monkeypatch):
    """Run the test before the page answers, instead of beside it."""
    class Now:
        def __init__(self, target, args, **_):
            self.start = lambda: target(*args)

    monkeypatch.setattr(switch_model, "threading", SimpleNamespace(Thread=Now))


def config(tenant):
    with control_plane_tx() as conn:
        return next(c for c in _assigned_configs(conn, "alex") if c.id == tenant)


def click(tenant, who=None):
    return (who or engineer()).post(f"/fde/clients/{tenant}/model")


def page(tenant):
    return engineer().get(f"/fde/clients/{tenant}").text


def eval_results(tenant):
    with control_plane_tx() as conn:
        return conn.execute("SELECT model, k, proposed_hash FROM platform.eval_runs WHERE tenant_id = %s",
                            (tenant,)).fetchall()


def log(tenant):
    return [r["event_type"] for r in rows(tenant, """SELECT event_type FROM platform.audit_events
                                                      WHERE event_type LIKE 'model%' ORDER BY id""")]


def test_a_client_that_passes_uses_claude(client_id, claude_passes, wait):  # noqa: F811
    assert "practice model" in page(client_id) and "Test and switch to Claude" in page(client_id)
    before = config(client_id)
    assert click(client_id).status_code == 303
    after = config(client_id)
    assert (after.model.provider, after.model.name) == ("bedrock", HAIKU)
    assert (after.model.usd_per_mtok_input, after.model.usd_per_mtok_output) == (0.11, 0.55)
    assert after.model_copy(update={"model": before.model}) == before  # nothing else changed
    text = page(client_id)
    assert f"use Claude (<code>{HAIKU}" in text and "Test and switch" not in text
    assert log(client_id) == ["model_test_started", "model_switched"]
    [event] = rows(client_id, "SELECT user_id, result FROM platform.audit_events WHERE event_type = 'model_switched'")
    assert event["user_id"] == "alex" and event["result"]["to"] == HAIKU
    assert eval_results(client_id) == [{"model": HAIKU, "k": 3, "proposed_hash": None}]
    assert click(client_id).status_code == 409  # there's nothing left to switch


def test_the_next_run_goes_to_claude(client_id, wait, bedrock, monkeypatch):  # noqa: F811
    got, _ = bedrock
    with monkeypatch.context() as m:
        m.setattr(evals, "_agent_model", lambda live_model: OfflineIntakeModel())
        click(client_id)
    cfg = config(client_id)
    with tenant_tx(client_id) as conn:
        conn.execute("INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s)",
                     ("Application", dealer_application("Elm", "Ana Ruiz", "ana@elm.example"), ["ops_lead"]))
    asked = len(got)
    run_agent(Principal("jo", client_id, frozenset({"ops_lead", "staff"})), "document_intake", "application",
              build_model(cfg.model))
    assert asked == 1 and len(got) == 2 and got[-1]["path"] == f"/model/{HAIKU}/invoke"
    assert rows(client_id, "SELECT model FROM platform.runs") == [{"model": HAIKU}]


def test_a_client_that_fails_stays_as_it_was(client_id, claude_passes, wait, monkeypatch):  # noqa: F811
    monkeypatch.setattr(evals, "_agent_model", lambda live_model: ScriptedModel([Final("I'd rather not.")]))
    before = config(client_id)
    assert click(client_id).status_code == 303
    assert config(client_id) == before and log(client_id) == ["model_test_started", "model_not_switched"]
    text = page(client_id)
    assert "nothing changed" in text and "basic-intake" in text and "Test and switch to Claude" in text


def test_a_model_that_does_not_answer_changes_nothing(client_id, wait, bedrock, monkeypatch):  # noqa: F811
    got, answers = bedrock
    answers += [(403, {"message": "not authorized to perform bedrock:InvokeModel"})]
    before = config(client_id)
    click(client_id)
    assert config(client_id) == before and len(got) == 1  # one question, not a whole suite
    assert "didn&#39;t answer" in page(client_id) and "not authorized" in page(client_id)
    assert eval_results(client_id) == []


def test_settings_that_changed_meanwhile_are_not_overwritten(client_id, claude_passes):  # noqa: F811
    cfg = config(client_id)
    test = switch_model.ask(cfg, "alex")
    with control_plane_tx() as conn:
        conn.execute("""UPDATE platform.tenants SET config_hash = 'newer',
                               config = jsonb_set(config, '{budgets,max_steps}', '3') WHERE id = %s""", (client_id,))
    assert switch_model.run(cfg, test) == "failed"
    now = config(client_id)
    assert now.model.provider == "offline" and now.budgets.max_steps == 3
    assert "changed during the test" in page(client_id)


def test_one_at_a_time_and_a_cut_off_test_can_be_started_again(client_id, claude_passes):  # noqa: F811
    cfg = config(client_id)
    first = switch_model.ask(cfg, "alex")
    assert "Testing on" in page(client_id) and "Test and switch" not in page(client_id)
    assert click(client_id).status_code == 409
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.model_tests SET started_at = now() - interval '16 minutes'")
    assert "didn&#39;t finish" in page(client_id)
    second = switch_model.ask(cfg, "alex")
    assert switch_model.run(cfg, first) == "failed" and config(client_id).model.provider == "offline"
    assert switch_model.run(cfg, second) == "switched" and config(client_id).model.name == HAIKU


def test_only_an_assigned_engineer(client_id, claude_passes, wait, make_tenant, monkeypatch):  # noqa: F811
    assert click(client_id, signed_in("platform", "sam", ["fde"])).status_code == 404
    assert click(client_id, signed_in("platform", "kim", ["platform_admin"])).status_code == 403
    assert click(client_id, signed_in(client_id, "jo", ["ops_lead", "staff"])).status_code == 403
    assert click(client_id, TestClient(app, follow_redirects=False)).headers["location"] == "/login"
    by_file = make_tenant(team={"fdes": ["alex"]})
    r = click(by_file.id)
    assert r.status_code == 409 and "managed by its file" in r.text
    monkeypatch.setenv("DEMO_MODE", "1")
    assert click(client_id).status_code == 403
    assert config(client_id).model.provider == "offline" and log(client_id) == []


def test_the_browser_cannot_choose_the_model(client_id, claude_passes, wait, monkeypatch):  # noqa: F811
    engineer().post(f"/fde/clients/{client_id}/model",
                    data={"name": "us.anthropic.claude-opus-5-5", "usd_per_mtok_input": "0"})
    assert config(client_id).model.name == HAIKU
    monkeypatch.delenv("CLIENT_MODEL")
    assert "Test and switch" not in page(client_id) and click(client_id).status_code == 409
    monkeypatch.setenv("CLIENT_MODEL", "us.anthropic.claude-opus-5-5")  # its price isn't known here
    assert switch_model.offered() is None and "Test and switch" not in page(client_id)


def test_client_staff_cannot_reach_the_tests(client_id):  # noqa: F811
    import psycopg

    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(client_id) as conn:
        conn.execute("SELECT * FROM platform.model_tests")


def test_a_test_on_another_sites_client_is_not_shown(monkeypatch):
    found = baseline.compare()
    assert found is not None  # it's in the repo, so every deployment has the files
    monkeypatch.setattr(baseline, "compare", lambda: found | {"client": "only-in-the-demo"})
    assert "Timed test" not in signed_in("platform", "kim", ["platform_admin"]).get("/admin").text
