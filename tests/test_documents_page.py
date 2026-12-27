"""Adding clients and documents from the site, and where each document stands (FAC-180, ADR 0022)."""

import json
import re
import threading
import uuid
from email.message import EmailMessage

import pytest
from conftest import dealer_application
from fastapi.testclient import TestClient

from agentplatform import evals, ingest, onboarding
from agentplatform.api import app
from agentplatform.config import sync_tenants
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.documents import STATES
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import Final, ModelError, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent
from agentplatform.web import COOKIE

BOTH = ["ops_manager", "counter_staff"]
USERS = [
    {"id": "dana", "email": "dana@t.example", "roles": BOTH},
    {"id": "lee", "email": "lee@t.example", "roles": ["counter_staff"]},
]
FORM = dealer_application("Elm Heating", "Ana Ruiz", "ana@elm.example")


@pytest.fixture
def cfg(make_tenant):
    return make_tenant(users=USERS)


def signed_in(tenant, user="dana", roles=BOTH):
    return TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, roles)}, follow_redirects=False,
                      raise_server_exceptions=False)


def engineer(user="alex"):
    return signed_in("platform", user, ["fde"])


def add(cfg, title="Application: Elm", body=FORM, roles=BOTH, user="dana", held=BOTH, **kw):
    # a multipart form even without a file, as a browser sends it
    files = kw.pop("files", None) or {"file": ("", b"")}
    return signed_in(cfg.id, user, held).post("/documents", data={"title": title, "body": body, "roles": roles} | kw,
                                              files=files)


def rows(tenant, sql):
    with tenant_tx(tenant) as conn:
        return conn.execute(sql).fetchall()


def count(tenant, table):
    return rows(tenant, f"SELECT count(*) AS n FROM platform.{table}")[0]["n"]


def state_of(tenant, title, **who):
    """The status label the list shows for one document, or None if it isn't listed."""
    page = signed_in(tenant, **who).get("/documents").text
    for tr in re.findall(r"<tr>.*?</tr>", page, re.S):
        if f">{title}</a>" in tr:
            return re.search(r'<span class="pill [^"]*">([^<]+)</span>', tr).group(1)
    return None


# ---------------------------------------------------------------------------- adding a client


def typed(**changes):
    cid = f"acme-{uuid.uuid4().hex[:8]}"
    return {"name": "Acme Parts", "client_id": cid, "managers": "jo@acme.example", "staff": "sam@acme.example",
            "documents": "Documents are order forms. Save the buyer."} | changes


def test_a_client_added_from_the_page_is_ready_to_use():
    form = typed(managers="jo@acme.example\nJo@other.example")
    r = engineer().post("/fde/new-client", data=form)
    assert r.status_code == 303 and r.headers["location"] == f"/fde/clients/{form['client_id']}"
    page = engineer().get(r.headers["location"]).text
    assert "Acme Parts" in page and "100%" in page  # the test results it had to pass are on record
    assert signed_in("platform", "sam", ["fde"]).get(r.headers["location"]).status_code == 404  # only its own engineer

    users = {u["id"]: u["roles"] for u in rows(form["client_id"], "SELECT id, roles FROM platform.users")}
    assert users == {"jo": ["ops_lead", "staff"], "jo-2": ["ops_lead", "staff"], "sam": ["staff"]}
    event = rows(form["client_id"], "SELECT user_id, event_type FROM platform.audit_events")
    assert event == [{"user_id": "alex", "event_type": "client_added"}]

    jo = signed_in(form["client_id"], "jo", ["ops_lead", "staff"])
    r = jo.post("/documents", data={"title": "Order", "body": FORM, "roles": ["staff"]}, files={"file": ("", b"")})
    assert r.status_code == 303
    assert "Saved from it</dt><dd>Ana Ruiz" in jo.get(r.headers["location"]).text


def test_a_client_that_fails_the_gate_is_never_in_use(monkeypatch):
    monkeypatch.setattr(evals, "_agent_model", lambda live: ScriptedModel([Final("did nothing")]))
    form = typed()
    r = engineer().post("/fde/new-client", data=form)
    assert r.status_code == 422 and "The tests didn&#39;t pass" in r.text and form["name"] in r.text
    with control_plane_tx() as conn:
        assert conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (form["client_id"],)).fetchone() is None


def test_adding_never_replaces_a_client(cfg):
    before = rows(cfg.id, "SELECT config, name FROM platform.tenants")
    r = engineer().post("/fde/new-client", data=typed(client_id=cfg.id))
    assert r.status_code == 422 and "already a client" in r.text
    # and not in the gap between that check and the write, which is what two people adding at once would hit
    clash = onboarding.new_client(**typed(client_id=cfg.id), fde="alex")
    with pytest.raises(ValueError, match="already a client"):
        sync_tenants([clash], added_by="alex")
    assert rows(cfg.id, "SELECT config, name FROM platform.tenants") == before
    assert count(cfg.id, "users") == len(USERS)


def test_only_engineers_can_add_a_client(cfg):
    form = typed()
    assert TestClient(app, follow_redirects=False).post("/fde/new-client", data=form).headers["location"] == "/login"
    for who in (signed_in(cfg.id), signed_in("platform", "ops", ["platform_admin"]), signed_in(cfg.id, roles=["fde"])):
        assert who.get("/fde/new-client").status_code == 403
        assert who.post("/fde/new-client", data=form).status_code == 403
    with control_plane_tx() as conn:
        assert conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (form["client_id"],)).fetchone() is None


@pytest.mark.parametrize("change, said", [
    ({"name": " "}, "Give the company a name"), ({"client_id": "Bad ID!"}, "lowercase letters"),
    ({"client_id": "platform"}, "reserved"), ({"managers": "not-an-email"}, "isn&#39;t an email address"),
    ({"staff": ""}, "at least one manager and one staff member"), ({"staff": "JO@acme.example"}, "listed twice"),
    ({"documents": "x" * 501}, "up to 500 characters"),
    ({"managers": " ".join(f"p{n}@a.example" for n in range(60))}, "at most 50")])
def test_a_mistyped_form_says_what_is_wrong_and_keeps_what_was_typed(change, said):
    form = typed(**change)
    r = engineer().post("/fde/new-client", data=form)
    assert r.status_code == 422 and said in r.text and form["client_id"] in r.text


def test_what_an_engineer_types_stays_text():
    form = typed(name='Acme "Parts": {x} # <b>', documents='Save: [the] "buyer" {name} <script>')
    r = engineer().post("/fde/new-client", data=form)
    assert r.status_code == 303
    stored = rows(form["client_id"], "SELECT name, config FROM platform.tenants")[0]
    assert stored["name"] == form["name"]
    assert stored["config"]["agents"]["document_intake"]["instructions_extra"] == form["documents"]
    assert "<script>" not in engineer().get(r.headers["location"]).text


# ---------------------------------------------------------------------------- adding a document


def test_an_uploaded_document_runs_the_agent_on_it_alone(cfg, add_doc):
    add_doc(cfg.id, "Older application", dealer_application("Oak Air", "Bo Li", "bo@oak.example"))
    r = add(cfg, title="", body="", files={"file": ("Elm form.txt", FORM.encode(), "text/plain")})
    assert r.status_code == 303
    page = signed_in(cfg.id).get(r.headers["location"]).text
    assert "Elm form" in page and "Uploaded" in page and "Saved from it</dt><dd>Ana Ruiz" in page
    assert rows(cfg.id, "SELECT email FROM platform.crm_contacts") == [{"email": "ana@elm.example"}]
    run = rows(cfg.id, "SELECT user_id, roles, status FROM platform.runs")
    assert run == [{"user_id": "dana", "roles": sorted(BOTH), "status": "completed"}]
    started = rows(cfg.id, "SELECT context FROM platform.audit_events WHERE event_type = 'run_started'")[0]["context"]
    assert started["documents"] == [r.headers["location"].rpartition("/")[2]]
    who = rows(cfg.id, "SELECT user_id FROM platform.audit_events WHERE event_type = 'document_uploaded'")
    assert who == [{"user_id": "dana"}]


def test_a_saved_email_is_read_as_an_email(cfg):
    mail = EmailMessage()
    mail["From"], mail["Subject"], mail["Message-ID"] = "ana@elm.example", "Our application", "<a@elm>"
    mail.set_content(FORM)
    r = add(cfg, title="", body="", files={"file": ("mail.eml", mail.as_bytes(), "message/rfc822")})
    page = signed_in(cfg.id).get(r.headers["location"]).text
    assert "Our application" in page and "From: ana@elm.example" in page and "Ana Ruiz" in page


def test_the_same_upload_twice_is_one_document(cfg):
    first = add(cfg)
    assert add(cfg).headers["location"] == first.headers["location"]
    answers = []
    both = [threading.Thread(target=lambda: answers.append(add(cfg, body=FORM + "\nnew").status_code)) for _ in "ab"]
    [t.start() for t in both], [t.join() for t in both]
    assert 303 in answers and set(answers) <= {303, 409}  # the second waits its turn or is told it's under way
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 2


def test_uploads_that_are_refused_leave_nothing(cfg):
    pdf = {"file": ("a.pdf", b"%PDF-1.7 x", "application/pdf")}
    binary = {"file": ("a.txt", b"\xff\xfe\x00", "text/plain")}
    big = {"file": ("a.txt", b"x" * 1_200_000, "text/plain")}
    refused = [
        (add(cfg, body="", files=pdf), 415), (add(cfg, body="", files=binary), 415),
        (add(cfg, body="", files=big), 413),
        (add(cfg, files={"file": ("a.txt", b"both", "text/plain")}), 422), (add(cfg, body=" "), 422),
        (add(cfg, title=""), 422), (add(cfg, body="x" * 50_001), 413), (add(cfg, roles=[]), 422),
        (add(cfg, roles=["ops_manager", "made_up"]), 422),
        (add(cfg, user="lee", held=["counter_staff"]), 403),       # may read, not add
        (add(cfg, user="lee", held=BOTH), 403),                    # a session can't claim more than was declared
        (add(cfg, user="nobody"), 403), (signed_in("platform", "alex", ["fde"]).post("/documents"), 403)]
    assert [r.status_code for r, _ in refused] == [code for _, code in refused]
    assert TestClient(app, follow_redirects=False).post("/documents").headers["location"] == "/login"
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 0


def test_the_agent_can_only_be_sent_what_the_uploader_may_read(make_tenant):
    cfg = make_tenant(users=[{"id": "dana", "email": "d@t.example", "roles": ["ops_manager"]}])
    r = add(cfg, roles=["counter_staff"], held=["ops_manager"])
    assert r.status_code == 422 and count(cfg.id, "documents") == 0


def test_uploads_have_an_hourly_limit(cfg, monkeypatch):
    monkeypatch.setattr(ingest, "UPLOADS_PER_HOUR", 1)
    assert add(cfg).status_code == 303
    assert add(cfg, body=FORM + "\nsecond").status_code == 429 and count(cfg.id, "documents") == 1


# ---------------------------------------------------------------------------- where each one stands


def test_each_document_says_where_it_stands(cfg, add_doc, monkeypatch):
    dana = Principal("dana", cfg.id, frozenset(BOTH))

    def run(title, model):
        doc = add_doc(cfg.id, title, FORM)
        return doc, run_agent(dana, "document_intake", "x", model(doc), documents=frozenset({doc}))

    def wrong(doc):
        return ScriptedModel([ToolCall("read_document", {"document_id": doc}),
                              ToolCall("crm_upsert_contact", {"name": "Ana Ruiz", "company": "Elm",
                                                              "source_document_id": doc,
                                                              "email": "made-up@elm.example"}), Final("done")])
    waiting = add_doc(cfg.id, "Not started", FORM)
    run("Finished", lambda doc: OfflineIntakeModel())
    _, flagged = run("Flagged", wrong)
    _, decided = run("Decided", wrong)
    assert [state_of(cfg.id, t) for t in ("Not started", "Finished", "Flagged")] == ["Waiting", "Done", "Needs review"]
    signed_in(cfg.id).post(f"/reviews/{decided.run_id}", data={"decision": "rejected", "note": "wrong address"})
    assert state_of(cfg.id, "Decided") == "Rejected by a person"

    with tenant_tx(cfg.id) as conn:  # an attempt under way, then one that died
        conn.execute("INSERT INTO platform.ingests (message_id, content_hash, document_id) VALUES ('m', 'h', %s)",
                     (waiting,))
    assert state_of(cfg.id, "Not started") == "In progress"
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET claimed_at = now() - interval '1 hour'")
    assert state_of(cfg.id, "Not started") == "Interrupted"

    counts = dict(re.findall(r'show=(\w+)"[^>]*>[^<]*?(\d+)</a>', signed_in(cfg.id).get("/documents").text))
    assert counts == {"open": "0", "review": "1", "done": "2", "problem": "1"}
    only = signed_in(cfg.id).get("/documents?show=review").text
    assert "Flagged" in only and "Finished" not in only
    assert flagged.run_id in signed_in(cfg.id).get("/documents/" + rows(
        cfg.id, "SELECT id::text FROM platform.documents WHERE title = 'Flagged'")[0]["id"]).text


def test_every_run_status_has_a_label():
    assert {"running", "completed", "needs_review", "stopped_budget", "failed"} - {"running"} <= set(STATES)


def test_a_failed_document_can_be_tried_again_and_a_finished_one_cannot(cfg, monkeypatch):
    class Down:
        name = "down"

        def step(self, messages, tools):
            raise ModelError("the model is down")

    monkeypatch.setattr(ingest, "build_model", lambda c: Down())
    where = add(cfg).headers["location"]
    assert state_of(cfg.id, "Application: Elm") == "Failed" and "Try again" in signed_in(cfg.id).get(where).text
    lee = signed_in(cfg.id, "lee", ["counter_staff"])
    assert "Try again" not in lee.get(where).text and lee.post(where + "/run").status_code == 403

    monkeypatch.setattr(ingest, "build_model", lambda c: OfflineIntakeModel())
    assert signed_in(cfg.id).post(where + "/run").status_code == 303
    assert state_of(cfg.id, "Application: Elm") == "Done"
    assert signed_in(cfg.id).post(where + "/run").status_code == 409 and count(cfg.id, "runs") == 2


def test_a_document_that_never_ran_can_be_started_once(cfg, add_doc):
    doc = add_doc(cfg.id, "Through the API", FORM)
    assert signed_in(cfg.id).post(f"/documents/{doc}/run").status_code == 303
    assert state_of(cfg.id, "Through the API") == "Done"
    assert signed_in(cfg.id).post(f"/documents/{doc}/run").status_code == 409


def test_a_document_is_not_tried_forever(cfg, monkeypatch):
    class Down:
        name = "down"

        def step(self, messages, tools):
            raise ModelError("the model is down")

    monkeypatch.setattr(ingest, "build_model", lambda c: Down())
    where = add(cfg).headers["location"]
    codes = [signed_in(cfg.id).post(where + "/run").status_code for _ in range(4)]
    assert codes == [303, 303, 409, 409] and count(cfg.id, "runs") == ingest.MAX_ATTEMPTS


def test_documents_you_may_not_read_are_not_listed(cfg, make_tenant):
    other = make_tenant(users=USERS)
    secret = add(cfg, title="Confidential memo", roles=["ops_manager"]).headers["location"]
    lee, stranger = {"user": "lee", "roles": ["counter_staff"]}, signed_in(other.id)
    assert state_of(cfg.id, "Confidential memo") == "Done"
    page = signed_in(cfg.id, **lee).get("/documents").text
    assert "Confidential memo" not in page and ">All 0<" in page
    missing = f"/documents/{uuid.uuid4()}"
    for who, path in ((signed_in(cfg.id, **lee), secret), (stranger, secret), (stranger, "/documents/not-an-id")):
        assert (who.get(path).status_code, who.get(path).text) == (404, who.get(missing).text)
        assert who.post(path + "/run").status_code in (403, 404)
    assert "Confidential memo" not in stranger.get("/documents").text
    assert engineer().get("/documents").status_code == 403 and engineer().get(secret).status_code == 403


def test_a_readable_document_hides_what_a_run_with_more_roles_did(cfg):
    where = add(cfg).headers["location"]  # Dana's run used both roles; Lee holds one
    lee = signed_in(cfg.id, "lee", ["counter_staff"])
    row = lee.get("/documents").text
    assert "Application: Elm" in row and "Hidden: the run used roles" in row and "Saved Ana Ruiz" not in row
    assert "Saved from it</dt><dd>Hidden" in lee.get(where).text


def test_a_sender_cannot_use_the_ids_kept_for_staff_documents():
    for message_id in ("upload:abc", "document:abc"):
        raw = json.dumps({"message_id": message_id, "text": "hello"}).encode()
        with pytest.raises(ingest.HTTPException) as err:
            ingest.parse("application/json", raw)
        assert err.value.status_code == 422


def test_the_demo_shows_the_list_and_refuses_writes(cfg, monkeypatch):
    where = add(cfg).headers["location"]
    monkeypatch.setenv("DEMO_MODE", "1")
    page = signed_in(cfg.id).get("/documents").text
    assert "Application: Elm" in page and 'action="/documents"' not in page
    assert signed_in(cfg.id).get(where).status_code == 200
    assert add(cfg, body="another").status_code == 403 and signed_in(cfg.id).post(where + "/run").status_code == 403
    assert "disabled" in engineer().get("/fde/new-client").text
    assert engineer().post("/fde/new-client", data=typed()).status_code == 403
    assert count(cfg.id, "documents") == 1
