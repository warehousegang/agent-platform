"""What got in the way when the first real client was set up (FAC-188)."""

import json
import threading

import pytest
from conftest import dealer_application
from fastapi.testclient import TestClient
from test_sso import idps, refused, sso_tenant, start  # noqa: F401 (fixtures)

from agentplatform import ingest
from agentplatform.api import app
from agentplatform.db import tenant_tx
from agentplatform.identity import issue_user_token
from agentplatform.models import OfflineIntakeModel
from agentplatform.web import COOKIE

ROLES = ["ops_manager", "counter_staff"]
FORM = dealer_application("Elm Heating", "Ana Ruiz", "ana@elm.example")


@pytest.fixture
def cfg(make_tenant):
    return make_tenant(users=[{"id": "dana", "email": "dana@t.example", "roles": ROLES}])


def dana(cfg):
    return TestClient(app, cookies={COOKIE: issue_user_token("dana", cfg.id, ROLES)}, follow_redirects=False)


def add(cfg):
    return dana(cfg).post("/documents", data={"title": "Elm", "body": FORM, "roles": ROLES}, files={"file": ("", b"")})


def test_a_second_click_opens_the_document(cfg, monkeypatch):
    reached, go = threading.Event(), threading.Event()

    class Slow(OfflineIntakeModel):
        def step(self, messages, tools):
            reached.set()
            assert go.wait(20)
            return super().step(messages, tools)

    monkeypatch.setattr(ingest, "build_model", lambda c: Slow())
    first = []
    t = threading.Thread(target=lambda: first.append(add(cfg)))
    t.start()
    try:
        assert reached.wait(20)
        second = add(cfg)
        assert second.status_code == 303
        assert "In progress" in dana(cfg).get(second.headers["location"]).text
    finally:
        go.set()
        t.join()
    assert first[0].headers["location"] == second.headers["location"]
    with tenant_tx(cfg.id) as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.runs").fetchone()["n"] == 1


def test_the_page_names_pasted_text(cfg):
    """The browser does it, so this only shows that the script is there and the server's own rule still holds."""
    page = dana(cfg).get("/documents").text
    assert "<script>" in page and "title.value = body.value" in page
    r = dana(cfg).post("/documents", data={"title": "", "body": FORM, "roles": ROLES}, files={"file": ("", b"")})
    assert r.status_code == 422


@pytest.mark.parametrize("answer, logged", [
    ({"error": "invalid_client", "error_description": "No active key.\nSee app"}, "invalid_client: No active key."),
    (["nonsense"], "no reason given")])
def test_the_log_says_why_a_provider_refused(idps, sso_tenant, caplog, answer, logged):  # noqa: F811
    idp = idps()
    cfg = sso_tenant(idp)
    browser = TestClient(app)
    code, state = idp.authorize(start(browser, cfg.id))
    sent = {}

    def refuse(form, auth):
        sent.update(form)
        if isinstance(answer, dict):  # a provider that repeats what it was sent
            return 400, answer | {"error_description": answer["error_description"] + json.dumps(form)}
        return 400, answer

    idp._token_response = refuse
    r = refused(browser.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False))
    assert logged in caplog.text and "No active key" not in r.text
    assert sent["code"] == code and code not in caplog.text and sent["code_verifier"] not in caplog.text
    assert all("\n" not in rec.getMessage() for rec in caplog.records if "refused the sign-in" in rec.getMessage())
