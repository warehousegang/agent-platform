"""An admin approves a tool on a running site (FAC-200, ADR 0036)."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_connect_sign_in import admin
from test_documents_page import engineer, signed_in
from test_promotion import client_using, new_tool, records  # noqa: F401

from agentplatform import promotion
from agentplatform.api import app

COMMIT = "c0ffee1234" * 4


@pytest.fixture(autouse=True)
def released(monkeypatch):
    monkeypatch.setenv("PLATFORM_TESTED_COMMIT", COMMIT)


@pytest.fixture
def ready(new_tool, client_using):  # noqa: F811
    """A tool that alex built and a live client uses."""
    tool = new_tool()
    client_using(tool)
    return tool


def section(page, tool):
    return page[page.index(f"<code>{tool}</code>"):].split("</section>")[0]


def test_an_admin_sees_the_checks_and_approves(ready):
    kim = admin()
    part = section(kim.get("/admin/tools").text, ready)
    assert "Built by alex" in part and "not yet" not in part and COMMIT[:7] in part and "Approve" in part
    r = kim.post(f"/admin/tools/{ready}", data={"reviewer": "sam"})  # a typed name counts for nothing
    assert r.status_code == 303
    [rec] = records(ready)
    assert (rec["outcome"], rec["reviewer"]) == ("promoted", "kim")
    page = kim.get("/admin/tools").text
    assert f'action="/admin/tools/{ready}"' not in page and "approved" in section(page, ready)
    row = section(engineer().get("/fde/catalog").text, ready).split("</tr>")[0]
    assert "stable" in row and "by kim" in row and "changed since" not in row


@pytest.mark.parametrize("commit", ["", "main", COMMIT[:7]])
def test_a_version_github_did_not_test_cannot_pass(ready, monkeypatch, commit):
    monkeypatch.setenv("PLATFORM_TESTED_COMMIT", commit)
    kim = admin()
    assert "Approve for" not in section(kim.get("/admin/tools").text, ready)
    r = kim.post(f"/admin/tools/{ready}")
    assert r.status_code == 409 and "release this version" in r.text
    [rec] = records(ready)
    assert rec["outcome"] == "refused" and [c["key"] for c in rec["checks"] if not c["passed"]] == ["contracts"]


def test_whoever_built_it_cannot_approve_it(ready):
    r = admin("alex").post(f"/admin/tools/{ready}")
    assert r.status_code == 409 and "a second person must review" in r.text
    assert records(ready)[0]["outcome"] == "refused"


def test_a_tool_no_client_uses_waits(new_tool):  # noqa: F811
    tool = new_tool()
    kim = admin()
    assert "no client has it enabled" in section(kim.get("/admin/tools").text, tool)
    assert kim.post(f"/admin/tools/{tool}").status_code == 409


def test_only_an_admin_can_approve(ready, make_tenant, monkeypatch):
    client = signed_in(make_tenant().id, "dana", ["ops_manager"])
    for who in (engineer(), client):
        assert who.get("/admin/tools").status_code == 403
        assert who.post(f"/admin/tools/{ready}").status_code == 403
    assert TestClient(app, follow_redirects=False).post(f"/admin/tools/{ready}").headers["location"] == "/login"
    monkeypatch.setenv("DEMO_MODE", "1")
    assert admin().post(f"/admin/tools/{ready}").status_code == 403
    assert records(ready) == []


def test_a_tool_that_is_not_there(ready):
    assert admin().post("/admin/tools/no_such_tool").status_code == 404


def test_code_changed_after_the_review_is_shown(ready, monkeypatch):
    assert admin().post(f"/admin/tools/{ready}").status_code == 303
    monkeypatch.setattr(promotion, "module_sha256", lambda tool: "different")
    assert "changed since" in section(engineer().get("/fde/catalog").text, ready).split("</tr>")[0]


def test_only_the_release_marks_an_image_as_tested():
    root = Path(__file__).parents[1]
    assert re.search(r'^ARG TESTED_COMMIT=""$', (root / "Dockerfile").read_text(), re.M)
    ci = (root / ".github" / "workflows" / "ci.yml").read_text()
    release = ci[ci.index("  release:"):]
    assert "needs: [test, terraform]" in release and "TESTED_COMMIT=" in release
    assert "TESTED_COMMIT" not in ci[:ci.index("  release:")]
