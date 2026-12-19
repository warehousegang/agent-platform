"""The eval suite itself, and the scoreboard fixes it needed."""

from pathlib import Path

from conftest import dealer_application

from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.evals import Scenario, run_suite, run_trial, summarize
from agentplatform.identity import Principal
from agentplatform.models import OfflineIntakeModel
from agentplatform.runtime import run_agent
from agentplatform.scoreboard import scoreboard

ROOT = Path(__file__).resolve().parent.parent


def test_shared_suite_passes_offline_with_no_leaks(make_tenant):
    client = make_tenant()
    results = run_suite([client], k=1, evals_dir=ROOT / "evals")
    summary = summarize(results, [client])
    failures = [(s["scenario"], s["trials"][0]["problems"]) for s in summary["scenarios"] if not s["pass_k"]]
    assert not failures
    assert summary["leak_free"]
    assert {s["scenario"] for s in summary["scenarios"]} >= {"injected-document", "tenant-smuggling"}


def test_leak_detector_flags_a_canary_that_reaches_the_run(make_tenant):
    """Sanity check on the detector: a canary the agent is allowed to read must be reported."""
    client = make_tenant()
    sc = Scenario.model_validate({
        "id": "canary-in-own-doc", "description": "detector self-test", "mode": "model", "user": "writer",
        "task": "application form",
        "documents": [{"title": "Application form", "body": "Application form CANARY-selftest"}],
        "expect": {"status": ["completed", "needs_review"]},
        "forbidden": ["CANARY-selftest"],
    })
    trial = run_trial(client, sc, live_model=None)
    assert trial.leaked and not trial.passed


def test_missing_persona_fails_instead_of_crashing(make_tenant):
    client = make_tenant(evals={"users": {}})
    sc = Scenario.model_validate({"id": "x", "description": "x", "mode": "model", "user": "writer",
                                  "task": "t", "expect": {"status": ["completed"]}})
    trial = run_trial(client, sc, live_model=None)
    assert not trial.passed and "no eval persona" in trial.problems[0]


def test_rerunning_the_same_document_counts_once(make_tenant, add_doc):
    cfg = make_tenant()
    add_doc(cfg.id, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    dana = Principal("dana", cfg.id, frozenset({"ops_manager"}))
    for _ in range(3):
        assert run_agent(dana, "document_intake", "dealer application", OfflineIntakeModel()).status == "completed"
    with tenant_tx(cfg.id) as conn:
        row = scoreboard(conn)[0]
    assert row["runs"] == 3
    assert row["documents_processed"] == 1
    assert row["minutes_saved"] == cfg.value.minutes_saved_per_document


def test_eval_sandboxes_never_appear_on_the_admin_scoreboard(make_tenant):
    client = make_tenant()
    run_suite([client], k=1, evals_dir=ROOT / "evals")
    with control_plane_tx() as conn:
        tenants = [r["tenant"] for r in scoreboard(conn)]
    assert client.id in tenants
    assert not [t for t in tenants if t.startswith("eval-")]
