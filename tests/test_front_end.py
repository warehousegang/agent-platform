"""The reporting-style pages: what they add up to, and what they keep from someone without a run's roles (FAC-179)."""

import re
from datetime import date

import pytest
from conftest import ROOT, dealer_application
from fastapi.testclient import TestClient

from agentplatform.api import app
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.scoreboard import documents_by_week, scoreboard
from agentplatform.web import COOKIE, _chart, _weakest

BOTH = ["ops_manager", "counter_staff"]
USERS = [
    {"id": "dana", "email": "dana@t.example", "roles": BOTH},
    {"id": "lee", "email": "lee@t.example", "roles": ["counter_staff"]},
]
SECRETS = ("Quillfeather", "Marguerite", "marguerite@quillfeather.example", "invented@quillfeather.example")


def signed_in(tenant, user="dana", roles=BOTH):
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}, follow_redirects=False)


def admin():
    return TestClient(app, cookies={COOKIE: issue_user_token("ops", "platform", ["platform_admin"])})


def run(cfg, add_doc, email=None, company="Quillfeather Heating"):
    """One run over one document. With ``email``, the model proposes that instead of what the form says."""
    doc = add_doc(cfg.id, f"Dealer application: {company}",
                  dealer_application(company, "Marguerite Vance", "marguerite@quillfeather.example"))
    model = OfflineIntakeModel() if email is None else ScriptedModel([
        ToolCall("read_document", {"document_id": doc}),
        ToolCall("crm_upsert_contact", {"name": "Marguerite Vance", "company": company, "email": email,
                                        "source_document_id": doc}), Final("done")])
    return run_agent(Principal("dana", cfg.id, frozenset(BOTH)), "document_intake",
                     f"dealer application {company}", model)


@pytest.fixture
def client_a(make_tenant):
    return make_tenant(users=USERS)


def test_weekly_documents_add_up_to_the_total(client_a, add_doc):
    for n in range(3):
        assert run(client_a, add_doc, company=f"Quillfeather {n}").status == "completed"
    run(client_a, add_doc, email="invented@quillfeather.example")  # refused, so it counts in neither
    with control_plane_tx() as conn:
        totals = {r["tenant"]: r["documents_processed"] for r in scoreboard(conn)}
        weekly = documents_by_week(conn)
    assert totals[client_a.id] == 3
    for tenant, total in totals.items():
        assert sum(w["documents"] for w in weekly if w["tenant"] == tenant) == total


def test_portfolio_total_row_adds_up(client_a, add_doc):
    run(client_a, add_doc)
    with control_plane_tx() as conn:
        rows = scoreboard(conn)
    foot = admin().get("/admin").text.split("<tfoot>")[1].split("</tfoot>")[0]
    cells = [re.sub(r"<[^>]+>|\s|,", "", c) for c in re.findall(r"<td.*?</td>", foot, re.S)]
    assert cells[0] == str(sum(r["documents_processed"] for r in rows))
    assert cells[2] == str(sum(r["errors_caught"] for r in rows))


def test_chart_shows_finished_weeks_only():
    def week(day, n, tenant="a"):
        return {"tenant": tenant, "week": date(2026, 11, day), "documents": n}
    today = date(2026, 11, 25)  # a Wednesday; its week starts on the 23rd
    assert _chart([week(16, 4), week(23, 9)], {}, today) is None  # one finished week is no trend
    chart = _chart([week(2, 4), week(16, 6), week(16, 5, "b"), week(23, 9)], {"a": "A", "b": "B"}, today)
    assert [(b["week"].day, b["parts"]) for b in chart["bars"]] == [(2, [4, 0]), (9, [0, 0]), (16, [6, 5])]
    assert chart["clients"] == ["A", "B"] and chart["top"] == 11


def test_a_total_is_labeled_by_its_weakest_part():
    def row(kind, runs=1):
        return {"runs": runs, "basis": {"x": {"kind": kind}}}
    assert _weakest([row("measured"), row("simulated")], "x") == "simulated"
    assert _weakest([row("simulated"), row("assumed")], "x") == "assumed"
    assert _weakest([row("measured"), row("assumed", runs=0)], "x") == "measured"


def test_review_page_shows_the_document_beside_the_proposal(client_a, add_doc):
    first = run(client_a, add_doc, email="invented@quillfeather.example")
    second = run(client_a, add_doc, email="other@quillfeather.example", company="Bramblewick Air")
    page = signed_in(client_a.id).get("/reviews").text
    source, proposed = page.split("Source document")[1].split("What the agent proposed")
    assert "Email: marguerite@quillfeather.example" in source and "invented@quillfeather.example" in proposed
    chosen = signed_in(client_a.id).get(f"/reviews?run={second.run_id}").text
    assert "other@quillfeather.example" in chosen and f'action="/reviews/{second.run_id}"' in chosen
    assert f'action="/reviews/{first.run_id}"' not in chosen


def test_run_page_tells_the_story_and_keeps_the_log(client_a, add_doc):
    page = signed_in(client_a.id).get(f"/runs/{run(client_a, add_doc).run_id}").text
    story, log = page.split("Full log")
    for line in ("dana started the agent", "Read a document", "Saved the contact", "Checked against the document first",
                 "The run ended"):
        assert line in story
    assert "crm_upsert_contact" in log and "policy" not in story.split("What happened")[1].split("Saved")[0].lower()
    refused = run(client_a, add_doc, email="invented@quillfeather.example")
    page = signed_in(client_a.id).get(f"/runs/{refused.run_id}").text
    assert "Tried to save a contact" in page and "Nothing was saved." in page


def test_new_page_elements_hide_a_run_from_someone_without_its_roles(client_a, add_doc):
    saved, flagged = run(client_a, add_doc), run(client_a, add_doc, email="invented@quillfeather.example")
    dana, lee = signed_in(client_a.id), signed_in(client_a.id, "lee", ["counter_staff"])
    paths = ["/tenant", "/reviews", f"/reviews?run={flagged.run_id}", f"/runs/{saved.run_id}",
             f"/runs/{flagged.run_id}"]
    for path in paths:
        assert any(s in dana.get(path).text for s in SECRETS), path  # it's there for someone who may read it
        page = lee.get(path)
        assert page.status_code == 200
        # The graph shows a company to every role its config lists, so only the runs are checked on /tenant.
        text = page.text.split("Latest runs")[1].split("</table>")[0] if path == "/tenant" else page.text
        assert not [s for s in SECRETS if s in text], path
        assert "a proposed write failed validation" not in text


def test_another_clients_run_cannot_be_chosen_for_review(client_a, make_tenant, add_doc):
    flagged = run(client_a, add_doc, email="invented@quillfeather.example")
    other = make_tenant(users=USERS)
    page = signed_in(other.id).get(f"/reviews?run={flagged.run_id}")
    assert page.status_code == 200 and "Nothing is waiting" in page.text
    assert not [s for s in (*SECRETS, flagged.run_id) if s in page.text]


def test_contacts_with_the_same_name_stay_apart(client_a):
    with tenant_tx(client_a.id) as conn:
        for company in ("Birch Air", "Cedar Air"):
            ids = [conn.execute(
                """INSERT INTO platform.entities (type, key, name, acl_roles) VALUES (%s, %s, %s, %s)
                   RETURNING id""", (kind, key, name, BOTH)).fetchone()["id"]
                for kind, key, name in (("contact", f"ana@{company}", "Ana Ruiz"), ("company", company, company))]
            conn.execute("""INSERT INTO platform.relationships (from_id, kind, to_id)
                            VALUES (%s, 'works_at', %s)""", ids)
    page = signed_in(client_a.id).get("/tenant").text
    table = page.split(">Contacts and where they came from<")[1].split("</table>")[0]
    assert table.count("Ana Ruiz") == 2


def test_pages_load_nothing_from_outside():
    """No outside fonts, scripts, styles or images. Plain links are fine."""
    for template in (ROOT / "agentplatform" / "templates").glob("*.html"):
        text = template.read_text()
        assert not re.findall(r"""(?:src=|url\(|@import)\s*["']?(?:https?:)?//""", text), template.name
        assert not re.findall(r"<link[^>]+(?:https?:)?//", text), template.name
        for font in re.findall(r'url\("/static/([^"]+)"\)', text):
            assert (ROOT / "agentplatform" / "static" / font).is_file(), font
