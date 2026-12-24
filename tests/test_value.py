"""The value scoreboard: net of review time, and honest about what each figure rests on (ADR 0012)."""

import copy

import pytest
from conftest import dealer_application
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.config import load_tenant_dir, sync_tenants
from agentplatform.db import apply_schema, control_plane_tx, tenant_tx
from agentplatform.demo import ROOT
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.onboarding import check_config
from agentplatform.runtime import run_agent
from agentplatform.scoreboard import scoreboard
from agentplatform.web import COOKIE

VALUE = {"minutes_saved_per_document": 12, "minutes_per_review": 5, "baseline_source": "timed with the client"}
DANA = frozenset({"ops_manager"})


@pytest.fixture
def client(make_tenant):
    return make_tenant(value=VALUE)


def board(tenant):
    with tenant_tx(tenant) as conn:
        [row] = scoreboard(conn)
    return row


def save_document(tenant, add_doc, n=1, model=None):
    """Save ``n`` new documents' contacts, one run each."""
    for i in range(n):
        name = f"Firm{i}"
        doc = add_doc(tenant, "Dealer application", dealer_application(name, "Jo Park", f"jo@{name.lower()}.example"))
        save = ToolCall("crm_upsert_contact", {"name": "Jo Park", "company": name, "source_document_id": doc,
                                               "email": f"jo@{name.lower()}.example"})
        scripted = model or ScriptedModel([save, Final("ok")])
        assert run_agent(Principal("dana", tenant, DANA), "document_intake", "x", scripted).status == "completed"


def flag_run(tenant, add_doc):
    """A run with one refused write and one blocked action."""
    doc = add_doc(tenant, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    run = run_agent(Principal("dana", tenant, DANA), "document_intake", "x", ScriptedModel([
        ToolCall("crm_upsert_contact", {"name": "Jo", "email": "invented@acme.example", "source_document_id": doc}),
        ToolCall("read_document", {"document_id": doc, "tenant_id": "other"}), Final("done")]))
    assert run.status == "needs_review"
    return run.run_id


def as_user(tenant, user="dana", roles=("ops_manager",)):
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, list(roles))}, follow_redirects=False)


def review(tenant, run_id, minutes="", decision="approved"):
    form = {"decision": decision, "note": "Checked.", "minutes": minutes}
    return as_user(tenant).post(f"/reviews/{run_id}", data=form)


def test_net_hours_subtract_review_time(client, add_doc):
    save_document(client.id, add_doc, n=2)
    assert board(client.id)["net_minutes_saved"] == 24
    assert review(client.id, flag_run(client.id, add_doc), "7.5").status_code == 303
    row = board(client.id)
    assert (row["minutes_saved"], row["review_minutes"], row["net_minutes_saved"]) == (24, 7.5, 16.5)
    assert row["basis"]["review_minutes"]["kind"] == "entered"

    review(client.id, flag_run(client.id, add_doc), "60")
    assert board(client.id)["net_minutes_saved"] == -43.5  # costs more than it saves, and says so
    assert "-0.7" in as_user(client.id).get("/tenant").text
    for bad in ("0", "-3", "nan", "inf", "481", "soon"):
        assert review(client.id, flag_run(client.id, add_doc), bad).status_code == 400, bad


def test_unreviewed_runs_still_cost_time(client, add_doc):
    save_document(client.id, add_doc)
    run_id = flag_run(client.id, add_doc)
    waiting = board(client.id)
    assert waiting["review_minutes"] == 5 and waiting["net_minutes_saved"] == 7
    assert waiting["basis"]["review_minutes"]["kind"] == "assumed"
    review(client.id, run_id)  # decided, but no time given
    assert board(client.id) == waiting


def test_errors_caught_come_from_the_audit_log(client, add_doc):
    save_document(client.id, add_doc)
    assert board(client.id)["errors_caught"] == 0
    flag_run(client.id, add_doc)
    row = board(client.id)
    assert (row["refused_writes"], row["blocked_actions"], row["errors_caught"]) == (1, 1, 2)
    with tenant_tx(client.id) as conn:
        logged = conn.execute("""SELECT count(*) AS n FROM platform.audit_events
                                  WHERE decision = 'deny' OR result->>'status' = 'validation_failed'""").fetchone()["n"]
    assert logged == 2 and row["basis"]["errors_caught"]["kind"] == "measured"


def test_cost_per_outcome_includes_failed_runs(client, add_doc):
    flag_run(client.id, add_doc)
    row = board(client.id)
    assert row["cost_usd"] > 0 and row["cost_per_outcome_usd"] is None
    assert '<div class="v">—</div>' in as_user(client.id).get("/tenant").text

    save_document(client.id, add_doc, n=2)
    with tenant_tx(client.id) as conn:
        total = conn.execute("SELECT sum(cost_usd)::float AS c FROM platform.runs").fetchone()["c"]
        saved = conn.execute("SELECT sum(cost_usd)::float AS c FROM platform.runs WHERE status = 'completed'"
                             ).fetchone()["c"]
    assert board(client.id)["cost_per_outcome_usd"] == pytest.approx(total / 2, abs=1e-6)
    assert total > saved


def test_every_figure_shows_its_basis(client, add_doc):
    save_document(client.id, add_doc)
    flag_run(client.id, add_doc)
    basis = board(client.id)["basis"]
    assert {b["kind"] for b in basis.values()} <= {"measured", "entered", "assumed", "simulated"}
    assert basis["net_minutes_saved"]["kind"] == "assumed"
    assert "12 min per document (timed with the client)" in basis["net_minutes_saved"]["detail"]
    page = as_user(client.id).get("/tenant").text
    admin = as_user("platform", "ops", ["platform_admin"]).get("/admin").text
    for b in basis.values():
        assert b["detail"] in page and f'class="pill {b["kind"]}"' in page
    for figure in ("net_minutes_saved", "review_minutes", "cost_usd"):
        assert basis[figure]["detail"] in admin


def test_a_client_with_no_runs_claims_nothing(client):
    basis = board(client.id)["basis"]
    assert basis["cost_usd"]["detail"] == "no runs yet" and "no runs yet" in basis["cost_per_outcome_usd"]["detail"]
    assert basis["review_minutes"]["detail"] == "no flagged runs"


def test_a_client_whose_minutes_have_no_source_is_told(make_tenant):
    cfg = make_tenant(value={"baseline_source": ""})
    assert "no source stated" in board(cfg.id)["basis"]["net_minutes_saved"]["detail"]
    assert any("no stated source" in f.message for f in check_config(cfg))


def test_simulated_costs_are_labeled(client, add_doc):
    class LiveModel(ScriptedModel):
        name = "claude-test"

    save_document(client.id, add_doc)
    assert board(client.id)["basis"]["cost_per_outcome_usd"]["kind"] == "simulated"
    live = copy.deepcopy(client)
    live.id = client.id + "-live"
    sync_tenants([live])
    run_agent(Principal("dana", live.id, DANA), "document_intake", "x", LiveModel([Final("ok")]))
    assert board(live.id)["basis"]["cost_usd"]["kind"] == "measured"
    run_agent(Principal("dana", live.id, DANA), "document_intake", "x", OfflineIntakeModel())
    mixed = board(live.id)["basis"]["cost_usd"]  # one simulated run is enough to lose the label
    assert mixed["kind"] == "simulated" and "1 of 2 runs" in mixed["detail"]

    shipped = load_tenant_dir(ROOT / "tenants")
    assert shipped and all("(fictional)" in c.name and "fictional" in c.value.baseline_source for c in shipped)


def test_reruns_and_approvals_never_inflate_value(client, add_doc):
    add_doc(client.id, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    for _ in range(3):
        run_agent(Principal("dana", client.id, DANA), "document_intake", "dealer application", OfflineIntakeModel())
    row = board(client.id)
    assert row["documents_processed"] == 1 and row["net_minutes_saved"] == 12

    first, second = flag_run(client.id, add_doc), flag_run(client.id, add_doc)
    before = board(client.id)
    review(client.id, first, decision="approved")
    assert board(client.id) == before
    review(client.id, second, decision="rejected")
    assert board(client.id) == before


def test_value_figures_are_isolated(client, make_tenant, add_doc):
    other = make_tenant(value=VALUE)
    save_document(client.id, add_doc)
    review(client.id, flag_run(client.id, add_doc), "3")
    save_document(other.id, add_doc, n=2)
    review(other.id, flag_run(other.id, add_doc), "9")
    assert (board(client.id)["net_minutes_saved"], board(other.id)["net_minutes_saved"]) == (9, 15)
    api = TestClient(app).get("/v1/scoreboard", headers={
        "Authorization": f"Bearer {issue_user_token('dana', client.id, ['ops_manager'])}"}).json()
    assert [r["tenant"] for r in api] == [client.id] and api[0]["net_minutes_saved"] == 9
    admin = as_user("platform", "ops", ["platform_admin"]).get("/admin").text
    assert client.id in admin and other.id in admin
    assert "jo@" not in admin and "Jo Park" not in admin and "Checked." not in admin
    with control_plane_tx() as conn:
        rows = {r["tenant"]: r["net_minutes_saved"] for r in scoreboard(conn)}
    assert (rows[client.id], rows[other.id]) == (9, 15)


def test_upgrade_keeps_scoreboard_history(client, add_doc):
    """Start on the schema and stored config from before this change, with runs and a review in place."""
    save_document(client.id, add_doc)
    review(client.id, flag_run(client.id, add_doc))
    before = board(client.id)
    with control_plane_tx() as conn:
        conn.execute("ALTER TABLE platform.runs DROP COLUMN model")
        conn.execute("ALTER TABLE platform.run_reviews DROP COLUMN minutes")
        conn.execute("""UPDATE platform.tenants
                           SET config = config #- '{value,minutes_per_review}' #- '{value,baseline_source}'
                         WHERE id = %s""", (client.id,))
    apply_schema()
    apply_schema()
    after = board(client.id)
    for figure in ("runs", "documents_processed", "minutes_saved", "net_minutes_saved", "errors_caught", "cost_usd"):
        assert after[figure] == before[figure], figure
    assert after["basis"]["cost_usd"]["kind"] == "simulated"  # an old run is never presented as measured
    assert review(client.id, flag_run(client.id, add_doc), "2").status_code == 303


def test_a_small_loss_does_not_show_as_minus_zero(make_tenant, add_doc):
    cfg = make_tenant(value={**VALUE, "minutes_saved_per_document": 2})
    save_document(cfg.id, add_doc, n=2)
    flag_run(cfg.id, add_doc)
    assert board(cfg.id)["net_minutes_saved"] == -1  # 2 x 2 minutes, less 5 of review
    pages = [as_user(cfg.id).get("/tenant").text, as_user("platform", "ops", ("platform_admin",)).get("/admin").text]
    for page in pages:
        assert "-0.0" not in page and "minus 5 min of review" in page
