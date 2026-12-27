"""Client tests started from the site take turns, and say why one failed (FAC-194, ADR 0030)."""

import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from test_connect_sign_in import client_id  # noqa: F401
from test_documents_page import engineer, typed
from test_switch_model import claude_passes, config, offered, page  # noqa: F401

from agentplatform import adding, evals, onboarding, switch_model, turns
from agentplatform.db import control_plane_tx
from agentplatform.models import Final, ScriptedModel


def until(true, seconds=20):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.02)


def one(sql, *args):
    with control_plane_tx() as conn:
        return conn.execute(sql, args).fetchone()


@pytest.fixture
def busy():
    """Another client's tests are running. Call it to end them."""
    turns._testing.acquire()
    done = []

    def end():
        if not done:
            done.append(True)
            turns._testing.release()

    yield end
    end()


@pytest.fixture
def running(monkeypatch):
    """Counts the suites running at once, whichever way they were started."""
    seen, lock, real = SimpleNamespace(now=0, most=0, total=0), threading.Lock(), evals.run_suite

    def counted(*args, **kwargs):
        with lock:
            seen.now, seen.total = seen.now + 1, seen.total + 1
            seen.most = max(seen.most, seen.now)
        try:
            time.sleep(0.3)
            return real(*args, **kwargs)
        finally:
            with lock:
                seen.now -= 1

    monkeypatch.setattr(evals, "run_suite", counted)
    return seen


def test_adding_and_switching_never_run_together(client_id, claude_passes, running, monkeypatch):  # noqa: F811
    monkeypatch.setattr(adding, "PAGE_WAITS_SECONDS", 0.01)
    forms = [typed(name=f"Acme {uuid.uuid4().hex[:6]}") for _ in range(2)]
    switch_model.start(config(client_id), "alex")
    for form in forms:
        assert engineer().post("/fde/new-client", data=form).status_code == 303
    for t in [t for t in threading.enumerate() if t.name.startswith(("add-", "model-test-"))]:
        t.join(60)
    assert (running.total, running.most) == (3, 1)
    assert config(client_id).model.provider == "bedrock"
    for form in forms:
        assert one("SELECT 1 FROM platform.tenants WHERE id = %s", form["client_id"])


def test_a_waiting_client_says_so_and_then_runs(client_id, claude_passes, busy, monkeypatch):  # noqa: F811
    monkeypatch.setattr(adding, "PAGE_WAITS_SECONDS", 0.01)
    form = typed(name=f"Acme {uuid.uuid4().hex[:6]}")
    engineer().post("/fde/new-client", data=form)
    switch_model.start(config(client_id), "alex")
    until(lambda: "Waiting for another client" in page(client_id))
    until(lambda: f"{form['name']}</strong> is waiting" in engineer().get("/fde").text)
    assert "Test and switch" not in page(client_id)  # it can't be asked for twice
    busy()
    until(lambda: config(client_id).model.provider == "bedrock", 60)
    until(lambda: one("SELECT 1 FROM platform.tenants WHERE id = %s", form["client_id"]), 60)


def test_waiting_does_not_use_up_the_time_a_test_has(client_id, claude_passes, busy, monkeypatch):  # noqa: F811
    monkeypatch.setattr(turns, "STILL_HERE_SECONDS", 0.05)
    test = switch_model.ask(config(client_id), "alex")
    result = []
    thread = threading.Thread(target=lambda: result.append(switch_model.run(config(client_id), test)))
    thread.start()
    until(lambda: one("SELECT waiting FROM platform.model_tests WHERE id = %s", test)["waiting"])
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.model_tests SET started_at = now() - interval '1 hour' WHERE id = %s", (test,))
    until(lambda: "Waiting for another client" in page(client_id))
    busy()
    thread.join(60)
    assert result == ["switched"]


def test_a_test_that_breaks_lets_the_next_one_start(client_id, claude_passes, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr(evals, "run_suite", lambda *a, **k: 1 / 0)
        assert switch_model.run(config(client_id), switch_model.ask(config(client_id), "alex")) == "failed"
    assert not turns._testing.locked()
    assert switch_model.run(config(client_id), switch_model.ask(config(client_id), "alex")) == "switched"


def test_a_refused_client_names_its_failed_tests_and_why(monkeypatch):
    monkeypatch.setattr(evals, "_agent_model", lambda live_model: ScriptedModel([Final("I'd rather not.")]))
    with pytest.raises(onboarding.Refused) as refused:
        onboarding.add_client(onboarding.new_client("Acme", f"acme-{uuid.uuid4().hex[:6]}", "jo@acme.example",
                                                    "sam@acme.example", "Forms", "alex"), "alex")
    assert any(p.startswith("Test 'basic-intake' passed 0 of 1 times: contacts []") for p in refused.value.problems)


def test_a_corrected_mistake_shows_no_reason():
    trial = {"problems": ["saved ana@elm.example"]}
    lines = evals.failures({"scenarios": [
        {"scenario": "run 1234", "mode": "correction", "passed": 0, "k": 1, "pass_k": False, "trials": [trial]},
        {"scenario": "slow", "mode": "model", "passed": 0, "k": 1, "pass_k": False,
         "trials": [{"problems": ["status stopped_budget (wall-clock limit 30.0s reached)"]}]}]})
    assert lines == ["Test 'run 1234' passed 0 of 1 times",
                     "Test 'slow' passed 0 of 1 times: status stopped_budget (wall-clock limit 30.0s reached)"]
