"""A document isn't saved if its reviewer says the wrong thing was saved (FAC-174, ADR 0012)."""

import pytest
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.scoreboard import scoreboard
from agentplatform.web import COOKIE

ROLES = ["ops_manager"]
VALUE = {"minutes_saved_per_document": 12, "minutes_per_review": 5}
BODY = "Company: Elm Heating\nAccount rep: Ruth Elm, ruth@elm.example\nOrders contact: Paula Elm, paula@elm.example"


@pytest.fixture
def client(make_tenant):
    return make_tenant(value=VALUE).id


def save(tenant, *pairs):
    """One run that reads each document, then saves each (document, email) pair."""
    steps = [ToolCall("read_document", {"document_id": d}) for d in dict.fromkeys(d for d, _ in pairs)]
    steps += [ToolCall("crm_upsert_contact", {"name": "A Person", "email": e, "source_document_id": d})
              for d, e in pairs]
    run = run_agent(Principal("dana", tenant, frozenset(ROLES)), "document_intake", "x",
                    ScriptedModel([*steps, Final("ok")]))
    assert run.status == "completed"
    return run.run_id


def as_user(tenant, user="dana", roles=ROLES):
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}, follow_redirects=False)


def correct(tenant, run_id, emails="", action="save"):
    r = as_user(tenant).post(f"/runs/{run_id}/correction", data={"action": action, "emails": emails})
    assert r.status_code == 303, r.text


def board(tenant):
    with tenant_tx(tenant) as conn:
        [row] = scoreboard(conn)
    return row


def saved(tenant):
    row = board(tenant)
    return row["documents_processed"], row["documents_corrected"]


def test_a_corrected_document_is_not_a_saved_one(client, add_doc):
    good, bad = add_doc(client, "Form", BODY), add_doc(client, "Form", BODY)
    save(client, (good, "ruth@elm.example"))
    run_id = save(client, (bad, "ruth@elm.example"))
    before = board(client)
    assert (before["documents_processed"], before["net_minutes_saved"]) == (2, 24)
    assert "left out" not in before["basis"]["documents_processed"]["detail"]

    correct(client, run_id, "paula@elm.example")
    after = board(client)
    assert (after["documents_processed"], after["documents_corrected"], after["net_minutes_saved"]) == (1, 1, 12)
    assert after["cost_per_outcome_usd"] == pytest.approx(2 * before["cost_per_outcome_usd"], abs=2e-6)
    assert "1 left out because a reviewer corrected" in as_user(client).get("/tenant").text


def test_nothing_should_have_been_saved(client, add_doc):
    correct(client, save(client, (add_doc(client, "Form", BODY), "ruth@elm.example")), action="nothing")
    row = board(client)
    assert (row["documents_processed"], row["net_minutes_saved"], row["cost_per_outcome_usd"]) == (0, 0, None)


def test_an_agreeing_or_withdrawn_correction_still_counts(client, add_doc):
    doc = add_doc(client, "Form", BODY)
    run_id = save(client, (doc, "ruth@elm.example"), (doc, "Paula@elm.example"))
    correct(client, run_id, "paula@elm.example ruth@elm.example")  # what it saved, in another order and case
    assert saved(client) == (1, 0)
    correct(client, run_id, "paula@elm.example")  # one contact too many is still wrong
    assert saved(client) == (0, 1)
    correct(client, run_id, action="withdraw")
    assert saved(client) == (1, 0)


def test_a_missed_contact_is_still_wrong(client, add_doc):
    run_id = save(client, (add_doc(client, "Form", BODY), "ruth@elm.example"))
    correct(client, run_id, "ruth@elm.example paula@elm.example")
    assert saved(client) == (0, 1)


def test_a_later_good_run_counts_the_document(client, add_doc):
    doc = add_doc(client, "Form", BODY)
    correct(client, save(client, (doc, "ruth@elm.example")), "paula@elm.example")
    assert saved(client) == (0, 1)
    save(client, (doc, "paula@elm.example"))
    save(client, (doc, "paula@elm.example"))
    assert saved(client) == (1, 0)


def test_corrections_only_change_their_own_client(client, make_tenant, add_doc):
    other = make_tenant(value=VALUE).id
    runs = {t: save(t, (add_doc(t, "Form", BODY), "ruth@elm.example")) for t in (client, other)}
    correct(client, runs[client], "paula@elm.example")
    assert (saved(client), saved(other)) == ((0, 1), (1, 0))
    with control_plane_tx() as conn:
        rows = {r["tenant"]: r for r in scoreboard(conn)}
    assert (rows[client], rows[other]) == (board(client), board(other))
    admin = as_user("platform", "ops", ["platform_admin"]).get("/admin").text
    assert "elm.example" not in admin
