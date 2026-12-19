from conftest import dealer_application
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.identity import issue_user_token

client = TestClient(app)


def auth(user, tenant, roles):
    return {"Authorization": f"Bearer {issue_user_token(user, tenant, roles)}"}


def test_api_ingest_run_audit_scoreboard(make_tenant):
    cfg = make_tenant()
    h = auth("dana", cfg.id, ["ops_manager"])

    r = client.post("/v1/documents", headers=h, json={
        "title": "Dealer application", "acl_roles": ["ops_manager"],
        "body": dealer_application("Delta Air Systems", "Kim Ode", "kim@delta.example")})
    assert r.status_code == 201

    run = client.post("/v1/runs", headers=h, json={"agent": "document_intake", "task": "dealer application"})
    assert run.status_code == 200 and run.json()["status"] == "completed"

    audit = client.get(f"/v1/runs/{run.json()['run_id']}/audit", headers=h).json()
    assert audit[0]["event_type"] == "run_started"

    board = client.get("/v1/scoreboard", headers=h).json()
    assert board[0]["documents_processed"] == 1


def test_api_rejects_missing_and_forged_tokens(make_tenant):
    cfg = make_tenant()
    assert client.get("/v1/scoreboard").status_code == 422
    forged = issue_user_token("dana", cfg.id, ["ops_manager"]) + "x"
    assert client.get("/v1/scoreboard", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_admin_scoreboard_requires_platform_admin(make_tenant):
    cfg = make_tenant()
    assert client.get("/v1/admin/scoreboard", headers=auth("dana", cfg.id, ["ops_manager"])).status_code == 403
    admin = auth("ops", "platform", ["platform_admin"])
    tenants = {row["tenant"] for row in client.get("/v1/admin/scoreboard", headers=admin).json()}
    assert cfg.id in tenants
    assert client.post("/v1/runs", headers=admin, json={"agent": "document_intake", "task": "x"}).status_code == 403
