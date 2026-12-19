"""Public demo mode and the production startup checks."""

import os

import pytest
from fastapi.testclient import TestClient

from agentplatform import models
from agentplatform.api import app
from agentplatform.config import load_tenant_dir, sync_tenants
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.demo import ROOT, seed_demo
from agentplatform.identity import issue_user_token
from agentplatform.serve import UnsafeConfig, check_runtime_role, check_signing_secret, runtime_dsn_from_owner
from agentplatform.settings import DEV_SIGNING_SECRET
from agentplatform.web import RateLimiter


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    return TestClient(app)


def enter(client, persona):
    r = client.post("/demo/login", data={"persona": persona}, follow_redirects=False)
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower()
    return client


def test_landing_page_only_in_demo_mode(demo, monkeypatch):
    page = demo.get("/")
    assert page.status_code == 200 and "Enter as Dana" in page.text
    monkeypatch.delenv("DEMO_MODE")
    assert TestClient(app).get("/", follow_redirects=False).headers["location"] == "/login"
    assert TestClient(app).post("/demo/login", data={"persona": "dana"}).status_code == 404


def test_one_click_sign_in_and_run(demo):
    client = enter(demo, "dana")
    assert "Run the intake agent" in client.get("/tenant").text
    r = client.post("/demo/run", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/runs/")
    trail = client.get(r.headers["location"])
    assert trail.status_code == 200 and "crm_upsert_contact" in trail.text


def test_demo_runs_use_the_offline_model_even_if_config_says_anthropic(demo, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the demo must never build a real model")
    monkeypatch.setattr(models.AnthropicModel, "__init__", refuse)
    with control_plane_tx() as conn:
        conn.execute("""UPDATE platform.tenants SET config = jsonb_set(config, '{model,provider}', '"anthropic"')
                        WHERE id = 'northwind-hvac'""")
    try:
        assert enter(demo, "dana").post("/demo/run", follow_redirects=False).status_code == 303
    finally:
        sync_tenants(load_tenant_dir(ROOT / "tenants"))


def test_admin_persona_cannot_run(demo):
    assert enter(demo, "admin").post("/demo/run").status_code == 403


def test_json_api_is_closed_in_demo_mode(demo):
    h = {"Authorization": f"Bearer {issue_user_token('dana', 'northwind-hvac', ['ops_manager'])}"}
    assert demo.post("/v1/runs", headers=h, json={"agent": "document_intake", "task": "x"}).status_code == 403
    doc = {"title": "x", "body": "y", "acl_roles": ["a"]}
    assert demo.post("/v1/documents", headers=h, json=doc).status_code == 403


def test_rate_limiter_caps_per_visitor_and_per_day():
    rl = RateLimiter(per_visitor_per_hour=2, per_day=3)
    assert rl.allow("a", 0) and rl.allow("a", 1) and not rl.allow("a", 2)
    assert rl.allow("b", 3) and not rl.allow("c", 4)  # daily cap reached
    assert not rl.allow("a", 3600 + 2)  # an hour later "a" has hourly room, but the daily cap still holds
    rl2 = RateLimiter(per_visitor_per_hour=1, per_day=100)
    assert rl2.allow("x", 0) and not rl2.allow("x", 10) and rl2.allow("x", 3601)


def test_demo_run_is_rate_limited(demo, monkeypatch):
    from agentplatform import web
    monkeypatch.setattr(web, "demo_limiter", RateLimiter(per_visitor_per_hour=1))
    client = enter(demo, "dana")
    assert client.post("/demo/run", follow_redirects=False).status_code == 303
    assert client.post("/demo/run", follow_redirects=False).status_code == 429


def test_seed_demo_is_idempotent(demo):
    seed_demo()
    with tenant_tx("northwind-hvac") as conn:
        before = conn.execute("SELECT count(*) AS n FROM platform.runs").fetchone()["n"]
    assert seed_demo() is False
    with tenant_tx("northwind-hvac") as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.runs").fetchone()["n"] == before


def test_signing_secret_must_be_real(monkeypatch):
    for bad in ("", DEV_SIGNING_SECRET, "short"):
        monkeypatch.setenv("PLATFORM_SIGNING_SECRET", bad)
        with pytest.raises(UnsafeConfig):
            check_signing_secret()
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "x" * 40)
    check_signing_secret()


def test_refuses_a_runtime_role_that_can_bypass_rls():
    with pytest.raises(UnsafeConfig, match="bypass row-level security"):
        check_runtime_role(os.environ["OWNER_DATABASE_URL"])  # the test owner is a superuser
    check_runtime_role(os.environ["DATABASE_URL"])  # app_runtime passes


def test_runtime_dsn_is_derived_from_the_owner_dsn():
    dsn = runtime_dsn_from_owner("postgresql://postgres:s3cret@db.internal:5432/railway", "p@ss/word")
    assert dsn == "postgresql://app_runtime:p%40ss%2Fword@db.internal:5432/railway"


def test_sign_out_returns_to_the_demo_landing(demo):
    r = enter(demo, "dana").get("/logout", follow_redirects=False)
    assert r.headers["location"] == "/"


def test_browsers_get_an_error_page_and_the_api_keeps_json(demo):
    client = enter(demo, "dana")
    page = client.get("/runs/00000000-0000-0000-0000-000000000000", headers={"accept": "text/html"})
    assert page.status_code == 404 and "<h1>Not found</h1>" in page.text and "Run not found." in page.text
    api = client.get("/v1/scoreboard", headers={"accept": "application/json"})
    assert api.headers["content-type"].startswith("application/json")
