"""Connecting a client's identity provider from the site: an engineer asks, an admin approves (FAC-186, ADR 0026)."""

import pytest
from fake_idp import FakeIdP
from fastapi.testclient import TestClient
from test_documents_page import engineer, rows, signed_in, typed
from test_sso import idps, sso_tenant  # noqa: F401
from test_staff_sign_in import OktaLike, okta, refused, session_of, sign_in  # noqa: F401

from agentplatform import onboarding, sso
from agentplatform.api import app
from agentplatform.config import sync_tenants
from agentplatform.connect import decide
from agentplatform.db import control_plane_tx

MANAGERS, STAFF = "group:ops_lead+staff", "group:staff"


@pytest.fixture
def client_id():
    """A client added from the console by alex. The tests it has to pass first are test_documents_page's subject."""
    cfg = onboarding.new_client(**typed(), fde="alex")
    sync_tenants([cfg], added_by="alex")
    return cfg.id


def admin(user="kim"):
    return signed_in("platform", user, ["platform_admin"])


def ask(tenant, idp, who=None, **changes):
    form = {"issuer": idp.issuer, "client_id": idp.client_id, MANAGERS: "Managers", STAFF: "Everyone"} | changes
    return (who or engineer()).post(f"/fde/clients/{tenant}/sign-in", data=form)


def request_of(client_id):
    with control_plane_tx() as conn:
        return conn.execute("SELECT * FROM platform.sso_requests WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
                            (client_id,)).fetchone()


def answer(client_id, who, decision="approve"):
    return who.post(f"/admin/sign-in/{request_of(client_id)['id']}", data={"decision": decision})


def connected(client_id):
    [row] = rows(client_id, "SELECT config->'sso'->>'issuer' AS issuer FROM platform.tenants")
    return row["issuer"]


def test_ask_approve_sign_in(okta, client_id):  # noqa: F811
    idp = okta(staff=False)
    assert ask(client_id, idp).status_code == 303
    assert "Waiting for an admin" in engineer().get(f"/fde/clients/{client_id}").text
    page = admin().get("/admin").text
    assert idp.issuer in page and "Managers" in page and "Asked for by alex" in page
    assert answer(client_id, admin()).status_code == 303 and idp.issuer not in admin().get("/admin").text

    jo = session_of(sign_in(TestClient(app), client_id, idp, email="jo@acme.example", groups=["Managers"]))
    assert (jo.user_id, jo.tenant_id, jo.roles) == ("jo", client_id, {"ops_lead", "staff"})
    sam = session_of(sign_in(TestClient(app), client_id, idp, email="sam@acme.example",
                             groups=["Managers", "Everyone"]))
    assert sam.roles == {"staff"}  # a group never adds to what the person was listed with
    refused(sign_in(TestClient(app), client_id, idp, email="new@acme.example", groups=["Managers"]), 403)
    status = engineer().get(f"/fde/clients/{client_id}").text
    assert f"Connected to <strong>{idp.issuer}" in status


def test_an_engineer_cannot_approve(okta, client_id):  # noqa: F811
    ask(client_id, okta(staff=False))
    for who in (engineer(), signed_in(client_id, "jo", ["ops_lead", "staff"]),
                signed_in(client_id, "jo", ["fde"])):
        assert answer(client_id, who).status_code == 403
    assert answer(client_id, TestClient(app, follow_redirects=False)).headers["location"] == "/login"
    assert connected(client_id) is None and request_of(client_id)["decision"] is None


def test_nothing_changes_until_it_is_approved(okta, client_id):  # noqa: F811
    before = rows(client_id, "SELECT config, config_hash FROM platform.tenants")
    ask(client_id, okta(staff=False))
    assert TestClient(app).get(f"/sso/{client_id}/login").status_code == 404
    assert answer(client_id, admin(), "decline").status_code == 303
    assert rows(client_id, "SELECT config, config_hash FROM platform.tenants") == before
    assert "declined by kim" in engineer().get(f"/fde/clients/{client_id}").text


def test_only_for_assigned_clients(okta, client_id, make_tenant):  # noqa: F811
    idp = okta(staff=False)
    assert ask(client_id, idp, who=signed_in("platform", "sam", ["fde"])).status_code == 404
    assert ask(client_id, idp, who=admin()).status_code == 403
    by_file = make_tenant(team={"fdes": ["alex"]})
    r = ask(by_file.id, idp, **{"group:ops_manager": "Managers"})
    assert r.status_code == 422 and "managed by its file" in r.text
    assert request_of(client_id) is None and request_of(by_file.id) is None


def test_only_the_request_that_was_shown_can_be_approved(okta, client_id):  # noqa: F811
    first, second = okta(staff=False), okta(staff=False)
    ask(client_id, first)
    seen = request_of(client_id)["id"]
    assert f'action="/admin/sign-in/{seen}"' in admin().get("/admin").text
    ask(client_id, second)
    r = admin().post(f"/admin/sign-in/{seen}", data={"decision": "approve"})
    assert r.status_code == 409 and "newer one replaced it" in r.text and connected(client_id) is None
    assert answer(client_id, admin()).status_code == 303 and connected(client_id) == second.issuer
    assert answer(client_id, admin(), "decline").status_code == 409 and connected(client_id) == second.issuer


def test_a_provider_already_in_use_is_refused(okta, client_id, idps, sso_tenant):  # noqa: F811
    ours, theirs, free = okta(), idps(), okta(staff=False)
    sso_tenant(theirs)
    for taken in (ours, theirs):
        r = ask(client_id, taken)
        assert r.status_code == 422 and "already in use" in r.text
    ask(client_id, free)
    sso_tenant(free)  # someone else gets it while the request waits
    r = answer(client_id, admin())
    assert r.status_code == 409 and "already in use" in r.text
    assert connected(client_id) is None and request_of(client_id)["decision"] is None


def test_wrong_details_are_refused_with_a_reason(okta, client_id):  # noqa: F811
    idp = okta(staff=False)
    gone = FakeIdP()
    gone.stop()
    for changes, why in (({"issuer": "http://okta.example"}, "must start with https://"),
                         ({"issuer": gone.issuer}, "didn&#39;t work"),
                         ({"issuer": idp.issuer + "/"}, "names a different issuer"),
                         ({"client_id": " "}, "Give the client ID"),
                         ({MANAGERS: "", STAFF: " "}, "Name at least one group")):
        r = ask(client_id, idp, **changes)
        assert r.status_code == 422 and why in r.text, why
        assert idp.issuer in r.text or "issuer" in changes  # what they typed is still there
    assert request_of(client_id) is None


def test_asking_and_approving_are_in_the_clients_log(okta, client_id):  # noqa: F811
    idp = okta(staff=False)
    ask(client_id, idp)
    answer(client_id, admin())
    log = rows(client_id, "SELECT user_id, event_type, result FROM platform.audit_events ORDER BY id")[1:]
    assert [(e["user_id"], e["event_type"]) for e in log] == [
        ("alex", "sign_in_requested"), ("kim", "sign_in_connected")]
    assert log[1]["result"] == {"issuer": idp.issuer, "client_id": idp.client_id,
                                "role_map": {"Managers": ["ops_lead", "staff"], "Everyone": ["staff"]}}


def test_one_person_with_both_roles_can_do_both(okta, client_id):  # noqa: F811
    both = signed_in("platform", "alex", ["fde", "platform_admin"])
    idp = okta(staff=False)
    ask(client_id, idp, who=both)
    assert "Asked for by you" in both.get("/admin").text
    assert answer(client_id, both).status_code == 303 and connected(client_id) == idp.issuer


def test_connecting_is_closed_in_demo_mode(okta, client_id, monkeypatch):  # noqa: F811
    idp = okta(staff=False)
    ask(client_id, idp)
    monkeypatch.setenv("DEMO_MODE", "1")
    assert ask(client_id, idp).status_code == 403 and answer(client_id, admin()).status_code == 403
    assert "Ask an admin" not in engineer().get(f"/fde/clients/{client_id}").text and connected(client_id) is None


def test_a_request_that_does_not_exist_changes_nothing():
    sso.reset_caches()
    with pytest.raises(onboarding.Refused):
        decide(999_999_999, True, by="kim")
