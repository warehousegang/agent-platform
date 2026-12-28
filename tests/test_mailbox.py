"""A client's documents by email: who may write, what waits for a person, and the function on AWS that hands it over
(FAC-190, ADR 0028). SES, S3 and Lambda themselves are stood in for."""

import importlib.util
import io
import json
import re
import threading
import time
import urllib.error
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_documents_page import FORM, count, engineer, rows, signed_in
from test_ingest import contacts

from agentplatform import ingest, mailbox
from agentplatform.api import app
from agentplatform.config import sync_tenants
from agentplatform.db import apply_schema, tenant_tx
from agentplatform.demo import ROOT
from agentplatform.identity import Principal
from agentplatform.models import Final, ModelError, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent

KEY = "k" * 48
OK = {"virus": "PASS", "spam": "PASS", "dmarc": "PASS"}
BOTH = ["ops_manager", "counter_staff"]
USERS = [{"id": "dana", "email": "dana@t.example", "roles": BOTH},
         {"id": "lee", "email": "lee@t.example", "roles": ["counter_staff"]}]

spec = importlib.util.spec_from_file_location("mail_handler", ROOT / "infra" / "aws" / "mail" / "handler.py")
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


@pytest.fixture(autouse=True)
def mail_on(monkeypatch):
    monkeypatch.setenv("MAIL_DOMAIN", "mail.example.com")
    monkeypatch.setenv("MAIL_KEY", KEY)
    monkeypatch.setenv("APP_URL", "http://testserver")


@pytest.fixture
def box(make_tenant):
    """Make a client whose manager turned email on. Returns its config and its address."""
    def make(senders="ana@elm.example", who="listed", **over):
        cfg = make_tenant(users=USERS, **over)
        r = signed_in(cfg.id).post("/mail", data={"enabled": "yes", "who": who, "senders": senders})
        assert r.status_code == 303, r.text
        return cfg, address(cfg.id)
    return make


def address(tenant):
    with tenant_tx(tenant) as conn:
        return mailbox.settings_of(conn, tenant)["address"]


def mail(to, **changes):
    return {"recipient": to, "message_id": "<1@elm.example>", "sender": "ana@elm.example", "subject": "Application",
            "text": FORM, "attachments": [], "verdicts": OK} | changes


def post(body, key=KEY, at=None, raw=None):
    raw = json.dumps(body).encode() if raw is None else raw
    req = handler.request_for(raw, key, int(time.time()) if at is None else at)
    return TestClient(app, raise_server_exceptions=False).post("/v1/mail", content=raw, headers=dict(req.headers))


def status(body):
    r = post(body)
    assert r.status_code == 200, r.text
    return r.json()["status"]


def held(tenant):
    return rows(tenant, "SELECT id::text, sender, title, body, reasons, decision, decided_by FROM platform.held_mail")


def events(tenant):
    return [r["event_type"] for r in rows(tenant, "SELECT event_type FROM platform.audit_events ORDER BY id")
            if "mail" in r["event_type"]]


# ---------------------------------------------------------------------------- mail that may go straight in


def test_listed_mail_becomes_a_document_and_a_run(box):
    cfg, to = box()
    assert re.fullmatch(rf"{cfg.id}-[a-z2-9]{{12}}@mail\.example\.com", to)
    assert status(mail(to.upper())) == "taken"
    assert contacts(cfg.id) == {"ana@elm.example"} and held(cfg.id) == []
    assert rows(cfg.id, "SELECT user_id, status FROM platform.runs") == [{"user_id": "dana", "status": "completed"}]
    page = signed_in(cfg.id).get("/documents").text
    assert "Application" in page and "<td>Email</td>" in page


def test_the_same_email_twice_makes_one_document_and_one_run(box):
    cfg, to = box()
    threads = [threading.Thread(target=post, args=(mail(to),)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert status(mail(to)) == "taken"
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 1 and held(cfg.id) == []


def test_nobody_can_take_the_message_id_of_other_mail(box):
    cfg, to = box("@elm.example")
    assert status(mail(to, sender="eve@elm.example", text="Hello")) == "taken"
    assert status(mail(to)) == "taken"
    assert count(cfg.id, "documents") == 2


def test_a_failed_run_is_tried_again_when_the_mail_comes_back(box, monkeypatch):
    cfg, to = box()

    class Down(ScriptedModel):
        def step(self, messages, tools):
            raise ModelError("down")
    with monkeypatch.context() as m:
        m.setattr(ingest, "build_model", lambda cfg: Down([]))
        assert post(mail(to)).status_code >= 500
    # Meanwhile the client stopped trusting this sender. It was already let in, so it's finished, not held as well.
    signed_in(cfg.id).post("/mail", data={"enabled": "yes", "senders": "@other.example"})
    rows_before = count(cfg.id, "documents")
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET claimed_at = '-infinity'")
    assert status(mail(to)) == "taken"
    assert rows_before == count(cfg.id, "documents") == 1 and held(cfg.id) == [] and contacts(cfg.id)


# ---------------------------------------------------------------------------- who the mail is for


def test_the_client_comes_only_from_the_address_and_its_tag(box, make_tenant):
    cfg, to = box()
    other, _ = box()
    name, tag = to.split("@")[0].rsplit("-", 1)
    for wrong in (f"{name}@mail.example.com", f"{name}-{'a' * 12}@mail.example.com", f"{name}-@mail.example.com",
                  f"{other.id}-{tag}@mail.example.com", f"{to.split('@')[0]}@elsewhere.example", "x", "@", "é-é@é",
                  f"nobody-{tag}@mail.example.com", f"{make_tenant().id}-{tag}@mail.example.com",
                  f"{name}-{'x' * 12}@mail.example.com"):
        assert status(mail(wrong)) == "no such address", wrong
    assert count(cfg.id, "documents") == count(other.id, "documents") == 0
    assert held(cfg.id) == held(other.id) == []


def test_an_address_stops_working_when_turned_off_or_replaced(box):
    cfg, to = box()
    signed_in(cfg.id).post("/mail", data={"enabled": "yes", "new_address": "yes", "senders": "ana@elm.example"})
    assert address(cfg.id) != to
    assert status(mail(to)) == "no such address"
    signed_in(cfg.id).post("/mail", data={"senders": "ana@elm.example"})
    assert status(mail(address(cfg.id))) == "no such address" and count(cfg.id, "documents") == 0


def test_only_our_own_function_can_deliver_mail(box, monkeypatch):
    cfg, to = box()
    raw, now = json.dumps(mail(to)).encode(), int(time.time())
    assert post(mail(to), key="wrong" * 10).status_code == 401
    with monkeypatch.context() as m:  # the server's clock stands still, or a slow second would let the later one in
        m.setattr(mailbox, "time", SimpleNamespace(time=lambda: now))
        assert post(mail(to), at=now - 301).status_code == post(mail(to), at=now + 301).status_code == 401
    good = dict(handler.request_for(raw, KEY, now).headers)
    web = TestClient(app)
    assert web.post("/v1/mail", content=raw.replace(b"ana@", b"eve@"), headers=good).status_code == 401
    assert web.post("/v1/mail", content=raw).status_code == 401
    odd = {k: v.encode() for k, v in good.items()} | {"X-mail-time": "²".encode("latin-1")}
    assert web.post("/v1/mail", content=raw, headers=odd).status_code == 401
    big = b"x" * (ingest.MAX_BYTES + 1)
    assert post(None, raw=big).status_code == 413
    assert count(cfg.id, "documents") == 0 and held(cfg.id) == []
    for name, value in (("MAIL_KEY", "short"), ("MAIL_DOMAIN", ""), ("DEMO_MODE", "1")):
        with monkeypatch.context() as m:
            m.setenv(name, value)
            assert post(mail(to), key=value if name == "MAIL_KEY" else KEY).status_code == 404
            assert signed_in(cfg.id).get("/mail").status_code == 404


# ---------------------------------------------------------------------------- mail that waits


@pytest.mark.parametrize("changes, reason", [
    ({"sender": "eve@evil.example"}, "isn't on your list"),
    ({"sender": "ana@elm.example.evil.example"}, "isn't on your list"),
    ({"verdicts": OK | {"dmarc": "GRAY"}}, "who really sent it"),
    ({"verdicts": OK | {"dmarc": "FAIL"}}, "who really sent it"),
    ({"verdicts": OK | {"spam": "FAIL"}}, "may be spam"),
    ({"verdicts": OK | {"virus": "FAIL"}}, "virus scan"),
    ({"verdicts": {}}, "virus scan"),
    ({"text": " \n", "attachments": ["form.pdf"]}, "no text"),
    ({"text": "x" * 60_000}, "too long"),
])
def test_untrusted_mail_waits_for_a_person(box, changes, reason):
    cfg, to = box()
    assert status(mail(to, **changes)) == "held"
    assert status(mail(to, **changes)) == "held"  # delivered again
    [h] = held(cfg.id)
    assert reason in " ".join(h["reasons"])
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 0
    assert events(cfg.id) == ["mailbox_changed", "mail_held"]


def test_the_agent_cannot_find_mail_that_waits(box):
    cfg, to = box()
    assert status(mail(to, sender="eve@evil.example")) == "held"
    model = ScriptedModel([ToolCall("search_documents", {"query": "application"}), Final("done")])
    run_agent(Principal("dana", cfg.id, frozenset(BOTH)), "document_intake", "look for applications", model)
    [found] = rows(cfg.id, "SELECT result FROM platform.audit_events WHERE tool = 'search_documents'")
    assert "Elm" not in json.dumps(found["result"]) and "Ana" not in json.dumps(found["result"])


def test_an_open_address_still_checks_the_mail_itself(box):
    cfg, to = box("", who="anyone")
    assert status(mail(to, sender="new@customer.example")) == "taken"
    unsure = [{"verdicts": OK | {"spam": "GRAY"}}, {"verdicts": OK | {"dmarc": "GRAY"}}, {"sender": ""}]
    for n, bad in enumerate(unsure):
        assert status(mail(to, message_id=f"<{n}@x>", **bad)) == "held"
    assert count(cfg.id, "documents") == 1


def test_new_addresses_start_with_listed_senders_only(box):
    cfg, to = box("")
    assert status(mail(to)) == "held"


def test_mail_over_the_hourly_limit_waits(box, monkeypatch):
    monkeypatch.setattr(mailbox, "MAIL_PER_HOUR", 2)
    cfg, to = box()
    assert [status(mail(to, message_id=f"<{n}>")) for n in range(3)] == ["taken", "taken", "held"]
    assert "came in an hour" in held(cfg.id)[0]["reasons"][0]
    assert status(mail(to, message_id="<0>")) == "taken"  # one that was already in doesn't count again
    r = signed_in(cfg.id).post("/documents", data={"title": "By hand", "body": FORM, "roles": BOTH},
                                  files={"file": ("", b"")})
    assert r.status_code == 303  # email can't use up what staff may add


def test_a_flood_cannot_fill_the_database(box, monkeypatch):
    monkeypatch.setattr(mailbox, "MAX_HELD", 2)
    cfg, to = box("")
    assert [status(mail(to, message_id=f"<{n}>")) for n in range(3)] == ["held", "held", "dropped"]
    assert len(held(cfg.id)) == 2


def test_mail_waits_when_whoever_turned_it_on_has_left(box):
    cfg, to = box()
    sync_tenants([cfg.model_copy(update={"users": [u for u in cfg.users if u.id == "lee"]})])
    assert status(mail(to)) == "held" and "can't add documents any more" in held(cfg.id)[0]["reasons"][0]


# ---------------------------------------------------------------------------- the person who decides


def test_a_person_lets_mail_in_or_discards_it(box):
    cfg, to = box("")
    assert status(mail(to)) == status(mail(to, message_id="<2>", text="Buy now")) == "held"
    page = signed_in(cfg.id).get("/mail").text
    assert "Buy now" in page and to in page and "2 emails waiting" in signed_in(cfg.id).get("/documents").text
    form, ad = sorted(held(cfg.id), key=lambda h: "Buy now" in h["body"])

    r = signed_in(cfg.id).post(f"/mail/{form['id']}", data={"decision": "let_in"})
    assert r.status_code == 303 and "Ana Ruiz" in signed_in(cfg.id).get(r.headers["location"]).text
    assert signed_in(cfg.id).post(f"/mail/{ad['id']}", data={"decision": "discard"}).status_code == 303
    assert contacts(cfg.id) == {"ana@elm.example"} and count(cfg.id, "documents") == 1
    assert {(h["decision"], h["decided_by"], h["body"]) for h in held(cfg.id)} == {
        ("let_in", "dana", ""), ("discarded", "dana", "")}
    assert events(cfg.id)[-2:] == ["mail_let_in", "mail_discarded"]

    for h in (form, ad):  # once only, and a discarded mail that's delivered again stays discarded
        for decision in ("let_in", "discard"):
            assert signed_in(cfg.id).post(f"/mail/{h['id']}", data={"decision": decision}).status_code == 409
    assert status(mail(to, message_id="<2>", text="Buy now")) == "held"
    assert "Buy now" not in signed_in(cfg.id).get("/mail").text and count(cfg.id, "documents") == 1


def test_two_people_letting_the_same_mail_in_make_one_document(box):
    cfg, to = box("")
    status(mail(to))
    [h] = held(cfg.id)
    threads = [threading.Thread(target=lambda: signed_in(cfg.id).post(f"/mail/{h['id']}", data={"decision": "let_in"}))
               for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 1


def test_only_the_clients_own_staff_who_may_add_documents_see_or_decide(box):
    cfg, to = box("")
    other, _ = box("")
    status(mail(to))
    [h] = held(cfg.id)
    lee = signed_in(cfg.id, "lee", ["counter_staff"])
    for who, codes in ((lee, {403}), (engineer(), {403}), (signed_in(other.id), {409})):
        for decision in ("let_in", "discard"):
            assert who.post(f"/mail/{h['id']}", data={"decision": decision}).status_code in codes
    assert lee.get("/mail").status_code == engineer().get("/mail").status_code == 403
    assert lee.post("/mail", data={"enabled": "yes", "who": "anyone"}).status_code == 403
    assert engineer().post("/mail", data={"enabled": "yes", "who": "anyone"}).status_code == 403
    assert "email" not in lee.get("/documents").text.split("<h1>")[1].lower().split("<table")[0]
    assert h["title"] not in signed_in(other.id).get("/mail").text
    assert held(cfg.id)[0]["decision"] is None and held(other.id) == []


def test_mailboxes_and_waiting_mail_are_isolated_in_the_database(box):
    cfg, to = box("")
    other, _ = box("")
    status(mail(to))
    with tenant_tx(other.id) as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.held_mail").fetchone()["n"] == 0
        assert conn.execute("UPDATE platform.held_mail SET body = ''").rowcount == 0
        assert [r["tenant_id"] for r in conn.execute("SELECT tenant_id FROM platform.mailboxes")] == [other.id]


def test_the_page_suggests_the_clients_own_people_first(make_tenant):
    cfg = make_tenant(users=USERS)
    page = signed_in(cfg.id).get("/mail").text
    assert "dana@t.example\nlee@t.example" in page and "It's off" in page
    assert rows(cfg.id, "SELECT 1 FROM platform.mailboxes") == []  # looking changes nothing


def test_settings_are_checked_and_logged(box):
    cfg, _ = box("Jo@Elm.example, @parts.example\n")
    assert rows(cfg.id, "SELECT senders, anyone FROM platform.mailboxes") == [
        {"senders": ["@parts.example", "jo@elm.example"], "anyone": False}]
    for bad in ("elm", "*@elm.example", "<a@b.example>", "a@b", "@", "a@b@c.example"):
        assert signed_in(cfg.id).post("/mail", data={"enabled": "yes", "senders": bad}).status_code == 422, bad
    [e] = rows(cfg.id, "SELECT user_id, result FROM platform.audit_events WHERE event_type = 'mailbox_changed'")
    assert e["user_id"] == "dana" and e["result"]["senders"] == ["@parts.example", "jo@elm.example"]
    apply_schema()  # what every start does
    assert rows(cfg.id, "SELECT count(*) AS n FROM platform.mailboxes") == [{"n": 1}]


# ---------------------------------------------------------------------------- the function on AWS


def email(**headers):
    m = EmailMessage()
    for k, v in ({"From": "Ana Ruiz <ana@elm.example>", "Subject": "Application", "Message-ID": "<9@elm.example>"}
                 | headers).items():
        m[k.replace("_", "-")] = v
    return m


def test_the_function_reads_plain_html_and_attached_mail():
    m = email()
    m.set_content(FORM)
    m.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="form.pdf")
    got = handler.read_mail(m.as_bytes())
    assert got["text"].strip() == FORM.strip() and got["sender"] == "ana@elm.example"
    assert got["attachments"] == ["form.pdf"] and got["message_id"] == "<9@elm.example>"

    h = email()
    h.set_content("<head><style>p{}</style></head><p>Contact: Ana&nbsp;Ruiz</p><table><tr><td>Email:</td><td>"
                  "ana@elm.example</td></tr></table><script>x()</script>", subtype="html")
    assert handler.read_mail(h.as_bytes())["text"].split("\n\n") == ["Contact: Ana Ruiz", "Email: ana@elm.example"]


@pytest.mark.parametrize("raw", [b"", b"\xff\xfe\x00", b"From: a@b.example\r\nFrom: ceo@elm.example\r\n\r\nhi",
                                 b"From: a@b.example, ceo@elm.example\r\n\r\nhi", b"From: nobody\r\n\r\nhi",
                                 b"Content-Type: text/plain; charset=nope\r\n\r\nhi"])
def test_a_mail_with_no_single_sender_has_none(raw):
    assert handler.read_mail(raw)["sender"] == ""


def note(to, **verdicts):
    status = {f"{k}Verdict": {"status": v} for k, v in (OK | verdicts).items()}
    return {"notificationType": "Received", "mail": {"messageId": "ses-1"},
            "receipt": {"recipients": to, "action": {"type": "S3", "objectKey": "ses-1"}, **status}}


def deliver(monkeypatch, note_, raw):
    """Run the function as Lambda would, with S3, Secrets Manager and the network replaced."""
    monkeypatch.setattr(handler, "_fetch", lambda key: raw)
    monkeypatch.setattr(handler, "_secret", lambda fresh=False: KEY if fresh else "an old key, replaced since" * 2)

    def urlopen(req, timeout):
        web = TestClient(app, raise_server_exceptions=False)
        r = web.post(req.full_url, content=req.data, headers=dict(req.headers))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, r.text, {}, None)
        return io.BytesIO(r.content)
    monkeypatch.setattr(handler.urllib.request, "urlopen", urlopen)
    handler.handler({"Records": [{"body": json.dumps(note_)}]}, None)


def test_from_a_received_email_to_a_saved_contact(box, monkeypatch):
    cfg, to = box()
    other, _ = box()
    m = email(X_SES_Virus_Verdict="FAIL")  # what a mail says about itself doesn't count, either way
    m.set_content(FORM)
    deliver(monkeypatch, {"notificationType": "AmazonSnsSubscriptionSucceeded"}, m.as_bytes())
    deliver(monkeypatch, note([to, address(other.id)]), m.as_bytes())
    deliver(monkeypatch, note([to, address(other.id)]), m.as_bytes())
    assert contacts(cfg.id) == contacts(other.id) == {"ana@elm.example"}
    assert count(cfg.id, "documents") == count(other.id, "documents") == 1

    forged = email(Authentication_Results="amazonses.com; dmarc=pass", **{"Message-ID": "<10>"})
    forged.set_content("Contact: Eve")
    deliver(monkeypatch, note([to], dmarc="FAIL"), forged.as_bytes())
    assert [h["title"] for h in held(cfg.id)] == ["Application"] and count(cfg.id, "documents") == 1


def test_mail_the_app_could_not_take_goes_back_to_the_queue(box, monkeypatch):
    cfg, to = box()
    m = email()
    m.set_content(FORM)
    with monkeypatch.context() as broken:
        broken.setattr(mailbox, "_find", lambda r: 1 / 0)
        with pytest.raises(urllib.error.HTTPError):
            deliver(broken, note([to]), m.as_bytes())
    deliver(monkeypatch, note([to]), m.as_bytes())
    assert contacts(cfg.id) == {"ana@elm.example"}
