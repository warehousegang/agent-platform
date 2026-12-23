"""A run's trail holds what the run's roles could read, so viewers with narrower roles don't see it (FAC-160)."""

import pytest
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.db import apply_schema, control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.web import COOKIE

SECRET = "CANARY-negotiated-price"
OUTPUT = "CANARY-final-answer"
TASK = "CANARY-task-text"
CONTENT = (SECRET, OUTPUT, TASK)
USERS = [
    {"id": "priya", "email": "priya@t.example", "roles": ["ops_manager", "counter_staff"]},
    {"id": "sam", "email": "sam@t.example", "roles": ["counter_staff"]},
    {"id": "omar", "email": "omar@t.example", "roles": ["ops_manager"]},
]


@pytest.fixture
def restricted_run(make_tenant, add_doc):
    cfg = make_tenant(users=USERS)
    doc = add_doc(cfg.id, "Pricing memo", SECRET, acl_roles=("ops_manager",))
    model = ScriptedModel([ToolCall("read_document", {"document_id": doc}),
                           ToolCall("read_document", {"document_id": doc, "tenant_id": "x"}), Final(OUTPUT)])
    run = run_agent(Principal("priya", cfg.id, frozenset({"ops_manager", "counter_staff"})),
                    "document_intake", TASK, model)
    assert run.status == "needs_review"
    return cfg.id, run.run_id


def view(tenant, user, roles, run_id):
    """(run page, audit API, client page) as this user."""
    token = issue_user_token(user, tenant, roles)
    page = TestClient(app, cookies={COOKIE: token})
    api = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    return page.get(f"/runs/{run_id}"), api.get(f"/v1/runs/{run_id}/audit"), page.get("/tenant")


def test_run_trail_hides_content_from_narrower_roles(restricted_run):
    tenant, run_id = restricted_run
    page, _, home = view(tenant, "priya", ["ops_manager", "counter_staff"], run_id)
    assert all(c in page.text for c in CONTENT) and "tried to set tenant" in home.text

    # Sam has one of the run's two roles, Omar the other: neither covers the run.
    for user, role in (("sam", "counter_staff"), ("omar", "ops_manager")):
        page, _, home = view(tenant, user, [role], run_id)
        assert page.status_code == 200
        assert not any(c in page.text for c in CONTENT)
        assert "tried to set tenant" not in page.text + home.text
        assert "needs_review" in page.text and "read_document" in page.text and "deny" in page.text
        assert "roles you don&#39;t have" in page.text or "roles you don't have" in page.text


def test_audit_api_matches_run_page(restricted_run):
    tenant, run_id = restricted_run
    _, full, _ = view(tenant, "priya", ["ops_manager", "counter_staff"], run_id)
    assert all(c in full.text for c in CONTENT) and not any(e["content_hidden"] for e in full.json())

    _, hidden, _ = view(tenant, "sam", ["counter_staff"], run_id)
    assert hidden.status_code == 200 and not any(c in hidden.text for c in CONTENT)
    assert [(e["event_type"], e["decision"]) for e in hidden.json()] == \
           [(e["event_type"], e["decision"]) for e in full.json()]
    for e in hidden.json():
        assert e["content_hidden"] and e["input"] is e["result"] is e["reason"] is None


def test_viewer_roles_come_from_the_control_plane_and_a_session_only_narrows_them(restricted_run):
    tenant, run_id = restricted_run
    both = ["ops_manager", "counter_staff"]
    for user, roles in (("sam", both),              # a token claiming more than Sam's declared roles
                        ("priya", ["ops_manager"]),  # Priya signed in with a narrowed session
                        ("nobody", both)):           # not a user of this client
        page, api, _ = view(tenant, user, roles, run_id)
        assert not any(c in page.text + api.text for c in CONTENT), user


def test_upgrade_existing_runs_stay_protected(restricted_run):
    """Start on the schema main has (no runs.roles), then apply this one."""
    tenant, run_id = restricted_run
    both = ["ops_manager", "counter_staff"]
    with tenant_tx(tenant) as conn:
        orphan = conn.execute("INSERT INTO platform.runs (user_id, agent, status, stop_reason) "
                              "VALUES ('gone', 'document_intake', 'failed', %s) RETURNING id::text",
                              (SECRET,)).fetchone()["id"]
    with control_plane_tx() as conn:
        conn.execute("ALTER TABLE platform.runs DROP COLUMN roles")
    apply_schema()

    assert SECRET in view(tenant, "priya", both, run_id)[0].text
    page, api, _ = view(tenant, "sam", ["counter_staff"], run_id)
    assert not any(c in page.text + api.text for c in CONTENT)
    assert SECRET not in "".join(r.text for r in view(tenant, "priya", both, orphan))

    # Someone later re-added under the old id, with fewer roles, must not unlock the old run.
    with control_plane_tx() as conn:
        conn.execute("INSERT INTO platform.users (tenant_id, id, email, roles) "
                     "VALUES (%s, 'gone', 'g@t.example', '{counter_staff}')", (tenant,))
    apply_schema()
    assert SECRET not in "".join(r.text for r in view(tenant, "sam", ["counter_staff"], orphan))


def test_malformed_run_id_is_404(restricted_run):
    tenant, _ = restricted_run
    for run_id in ("not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        page, api, _ = view(tenant, "priya", ["ops_manager", "counter_staff"], run_id)
        assert page.status_code == 404 and api.status_code == 404
