"""Server-rendered pages: same isolation as the API, tokens only in an HttpOnly cookie."""

from conftest import dealer_application
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import OfflineIntakeModel
from agentplatform.runtime import run_agent
from agentplatform.web import COOKIE


def signed_in(user, tenant, roles):
    client = TestClient(app)
    r = client.post("/login", data={"token": issue_user_token(user, tenant, roles)}, follow_redirects=False)
    assert r.status_code == 303
    assert "httponly" in r.headers["set-cookie"].lower()
    return client


def a_run(cfg, add_doc):
    add_doc(cfg.id, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    return run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake",
                     "dealer application", OfflineIntakeModel())


def test_pages_require_sign_in():
    client = TestClient(app)
    for path in ("/", "/admin", "/tenant", "/runs/00000000-0000-0000-0000-000000000000"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_bad_token_is_rejected_and_no_cookie_set():
    r = TestClient(app).post("/login", data={"token": "not-a-token"}, follow_redirects=False)
    assert r.status_code == 401 and "set-cookie" not in r.headers


def test_tenant_page_shows_own_runs_with_audit_links(make_tenant, add_doc):
    cfg = make_tenant()
    run = a_run(cfg, add_doc)
    page = signed_in("dana", cfg.id, ["ops_manager"]).get("/tenant")
    assert page.status_code == 200
    assert cfg.name in page.text and f"/runs/{run.run_id}" in page.text

    trail = signed_in("dana", cfg.id, ["ops_manager"]).get(f"/runs/{run.run_id}")
    assert trail.status_code == 200 and "crm_upsert_contact" in trail.text and "run_ended" in trail.text


def test_another_tenants_run_is_a_404(make_tenant, add_doc):
    a, b = make_tenant(), make_tenant()
    run_b = a_run(b, add_doc)
    client = signed_in("dana", a.id, ["ops_manager"])
    assert client.get(f"/runs/{run_b.run_id}").status_code == 404
    assert run_b.run_id not in client.get("/tenant").text
    assert client.get("/runs/not-a-uuid").status_code == 404


def test_admin_page_shows_every_client_but_no_audit_trails(make_tenant, add_doc):
    a, b = make_tenant(), make_tenant()
    run_a = a_run(a, add_doc)
    admin = signed_in("ops", "platform", ["platform_admin"])
    page = admin.get("/admin")
    assert page.status_code == 200 and a.id in page.text and b.id in page.text
    assert "eval-" not in page.text
    assert admin.get(f"/runs/{run_a.run_id}").status_code == 403
    assert signed_in("dana", a.id, ["ops_manager"]).get("/admin").status_code == 403


def test_page_output_is_escaped(make_tenant, add_doc):
    cfg = make_tenant(name="<script>alert(1)</script> Co")
    page = signed_in("dana", cfg.id, ["ops_manager"]).get("/tenant")
    assert "<script>alert(1)</script>" not in page.text and "&lt;script&gt;" in page.text


def test_logout_clears_the_cookie():
    client = signed_in("ops", "platform", ["platform_admin"])
    client.get("/logout")
    assert COOKIE not in client.cookies
