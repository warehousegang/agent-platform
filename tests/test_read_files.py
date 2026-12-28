"""PDF and Word files, uploaded and by email, read in a process that can reach nothing (FAC-195, ADR 0033)."""

import base64
import socket
import time

import pytest
from made_files import docx, locked_pdf, paragraph, pdf
from test_documents_page import BOTH, FORM, add, count, rows, signed_in
from test_ingest import contacts
from test_mailbox import OK, box, deliver, email, held, mail, mail_on, note, post, status  # noqa: F401

from agentplatform import files
from agentplatform.identity import Principal
from agentplatform.models import Final, ScriptedModel, ToolCall
from agentplatform.runtime import run_agent

PDF = pdf(FORM)
WORD = docx("".join(paragraph(line) for line in FORM.splitlines()))


@pytest.fixture
def cfg(make_tenant):
    return make_tenant(users=[{"id": "dana", "email": "dana@t.example", "roles": BOTH}])


def one(raw, name="a.pdf"):
    return files.read_files([(name, raw)])[0]


def upload(cfg, name, raw):
    return add(cfg, title="", body="", files={"file": (name, raw, "application/octet-stream")})


# ---------------------------------------------------------------------------- uploads


@pytest.mark.parametrize("name, raw", [("form.pdf", PDF), ("form.docx", WORD), ("scan.txt", PDF)])
def test_an_uploaded_file_becomes_a_document_the_agent_works_on(cfg, name, raw):
    r = upload(cfg, name, raw)
    assert r.status_code == 303, r.text
    page = signed_in(cfg.id).get(r.headers["location"]).text
    assert "Ana Ruiz" in page and "ana@elm.example" in page
    assert contacts(cfg.id) == {"ana@elm.example"}


@pytest.mark.parametrize("name, raw, code, why", [
    ("a.pdf", b"%PDF-1.7 x", 415, "damaged"),
    ("a.pdf", locked_pdf(FORM, "secret"), 415, "has a password"),
    ("a.pdf", pdf(""), 415, "no text in it"),
    ("a.pdf", pdf(*["x"] * 101), 415, "more than 100 pages"),
    ("a.pdf", PDF + b" " * 5_000_000, 413, "over 5 MB"),
    ("a.doc", b"\xd0\xcf\x11\xe0" + b"\0" * 600, 415, "old Word format"),
    ("a.docx", b"PK\x03\x04 not really", 415, "damaged"),
    ("a.pdf", pdf("word " * 11_000), 413, "over 50,000 characters"),
    ("a.txt", b"x" * 1_050_000, 413, "up to 1 MB"),
])
def test_a_file_that_cannot_be_read_is_refused_with_the_reason(cfg, name, raw, code, why):
    r = upload(cfg, name, raw)
    assert r.status_code == code and why in r.text.replace("&#39;", "'")
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 0


def test_a_value_that_is_not_in_the_file_is_not_saved(cfg):
    where = upload(cfg, "form.pdf", PDF).headers["location"].rsplit("/", 1)[1]
    made_up = ScriptedModel([
        ToolCall("read_document", {"document_id": where}),
        ToolCall("crm_upsert_contact", {"name": "Eve", "company": "Elm Heating", "email": "eve@evil.example",
                                        "source_document_id": where}), Final("done")])
    run_agent(Principal("dana", cfg.id, frozenset(BOTH)), "document_intake", "Process it.", model=made_up)
    assert contacts(cfg.id) == {"ana@elm.example"}


# ---------------------------------------------------------------------------- the reader


def test_text_comes_out_in_reading_order():
    assert one(pdf("Company: Elm (Heating)\nCredit: 5,000", "page two")).text.split("\n") == [
        "Company: Elm (Heating)", "Credit: 5,000", "", "page two"]
    assert one(locked_pdf("open to all", "")).text == "open to all"
    row = f"<w:tr><w:tc>{paragraph('Email')}</w:tc><w:tc>{paragraph('ana@elm.example')}</w:tc></w:tr>"
    assert one(docx(f"{paragraph('Form')}<w:tbl>{row}</w:tbl>")).text == "Form\nEmail | ana@elm.example"


def test_a_hostile_word_file_is_refused():
    bomb = docx(paragraph("&a;"), before='<!DOCTYPE x [<!ENTITY a "boom">]>')
    huge = docx(paragraph("x" * 21_000_000))
    assert "normal Word file" in one(bomb).problem and "too big once unpacked" in one(huge).problem
    assert len(huge) < 100_000


def test_one_bad_file_does_not_spoil_the_others(monkeypatch):
    got = files.read_files([("a.pdf", PDF), ("b.pdf", b"%PDF-junk"), ("c.docx", WORD)])
    assert "Ana Ruiz" in got[0].text and got[1].problem and "Ana Ruiz" in got[2].text
    assert files.read_files([]) == []


def hostile(monkeypatch, code):
    """Run this in place of the PDF library's work, after the door is closed, as a hole in it would let a file do."""
    monkeypatch.setattr(files, "BOOT", "import agentplatform.file_reader as r\n"
                                       f"def bad(raw):\n    import os, socket, subprocess\n    {code}\n"
                                       "r._pdf = bad\nr.main()")
    return one(b"%PDF-1.4")


@pytest.mark.parametrize("code", [
    "return open('/etc/passwd').read()",
    "return open(f'/proc/{os.getppid()}/environ').read()",
    "return str(os.open('/etc/passwd', os.O_RDONLY))",
    "return str(open('note.txt', 'w').write('x'))",
    "return str(subprocess.run(['id']))",
    "return str(os.fork())",
    "return socket.gethostbyname('example.com')",
])
def test_the_reader_can_reach_nothing(monkeypatch, code):
    got = hostile(monkeypatch, code)
    assert got.text == "" and "damaged" in got.problem


def test_the_reader_has_no_network_and_no_secrets(monkeypatch):
    server = socket.create_server(("127.0.0.1", 0))
    monkeypatch.setenv("MAIL_KEY", "a secret of the app")
    port = server.getsockname()[1]
    got = hostile(monkeypatch, f"s = socket.socket(); s.connect(('127.0.0.1', {port})); return 'reached'")
    assert got.text == "" and got.problem
    assert set(hostile(monkeypatch, "return ' '.join(os.environ)").text.split()) <= {
        "PATH", "LANG", "HOME", "TMPDIR", "LC_CTYPE"}


def test_a_file_cannot_take_all_the_time_or_memory(monkeypatch):
    assert "too big" in hostile(monkeypatch, "return str(len(b'x' * 900_000_000))").problem
    monkeypatch.setattr(files, "SECONDS", 3.0)
    start = time.monotonic()
    assert "too long" in hostile(monkeypatch, "\n    while True: pass").problem
    assert time.monotonic() - start < 10


# ---------------------------------------------------------------------------- email


def attached(raw, name="form.pdf"):
    return {"attachments": [name], "files": [{"name": name, "data": base64.b64encode(raw).decode()}]}


@pytest.mark.parametrize("text", ["", "See the form attached."])
@pytest.mark.parametrize("name, raw", [("form.pdf", PDF), ("form.docx", WORD)])
def test_files_that_come_by_email_are_part_of_the_document(box, monkeypatch, text, name, raw):  # noqa: F811
    cfg, to = box()
    m = email()
    m.set_content(text)
    m.add_attachment(raw, maintype="application", subtype="octet-stream", filename=name)
    m.add_attachment(b"\x89PNG", maintype="image", subtype="png", filename="logo.png")
    deliver(monkeypatch, note([to]), m.as_bytes())
    deliver(monkeypatch, note([to]), m.as_bytes())  # SES may deliver twice
    assert contacts(cfg.id) == {"ana@elm.example"} and count(cfg.id, "documents") == count(cfg.id, "runs") == 1
    body = rows(cfg.id, "SELECT body FROM platform.documents")[0]["body"]
    assert f"Attached file: {name}" in body and body.endswith("Attachments, not read: logo.png") and text in body


@pytest.mark.parametrize("raw, why", [(b"%PDF-1.7 x", "damaged"), (locked_pdf(FORM, "x"), "has a password"),
                                      (pdf(""), "no text in it"), (b"", "too big, or there are too many")])
def test_mail_with_a_file_that_cannot_be_read_waits_for_a_person(box, raw, why):  # noqa: F811
    cfg, to = box()
    assert status(mail(to, **attached(raw))) == "held"
    one_held = held(cfg.id)[0]
    assert len(one_held["reasons"]) == 1 and why in one_held["reasons"][0] and "form.pdf" in one_held["reasons"][0]
    assert "Attachments, not read: form.pdf" in one_held["body"] and count(cfg.id, "runs") == 0


def test_a_file_from_mail_with_a_virus_is_never_opened(box, monkeypatch):  # noqa: F811
    cfg, to = box()
    monkeypatch.setattr(files, "read_files", lambda sent: 1 / 0)
    assert status(mail(to, verdicts=OK | {"virus": "FAIL"}, **attached(PDF))) == "held"
    assert "Ana Ruiz" not in held(cfg.id)[0]["title"] and "not read: form.pdf" in held(cfg.id)[0]["body"]


def test_a_changed_attachment_is_a_different_email(box):  # noqa: F811
    cfg, to = box()
    changed = pdf(FORM.replace("ana@", "ana.ruiz@"))
    for raw in (PDF, PDF, changed):
        assert status(mail(to, text="", **attached(raw))) == "taken"
    assert count(cfg.id, "documents") == count(cfg.id, "runs") == 2
    assert "ana.ruiz@elm.example" in rows(cfg.id, "SELECT body FROM platform.documents ORDER BY created_at")[1]["body"]


def test_when_too_many_files_are_being_read_the_mail_comes_back_later(box, cfg, monkeypatch):  # noqa: F811
    client, to = box()
    monkeypatch.setattr(files, "WAIT_SECONDS", 0.01)
    monkeypatch.setattr(files, "_places", files.threading.BoundedSemaphore(1))
    with files._places:
        assert post(mail(to, **attached(PDF))).status_code == upload(cfg, "a.pdf", PDF).status_code == 503
    assert held(client.id) == [] and status(mail(to, **attached(PDF))) == "taken"


def test_a_large_file_gets_through_and_only_mail_with_files_may_be_that_large(box, monkeypatch):  # noqa: F811
    cfg, to = box()
    m = email()
    m.set_content("")
    m.add_attachment(PDF + b" " * 4_900_000, maintype="application", subtype="pdf", filename="form.pdf")
    deliver(monkeypatch, note([to]), m.as_bytes())
    assert contacts(cfg.id) == {"ana@elm.example"}
    assert post(mail(to, text="x" * 1_000_000)).status_code == 413


def test_the_function_sends_files_within_the_limits():
    from test_mailbox import handler

    inner = email(Subject="the form")
    inner.set_content("inside")
    inner.add_attachment(PDF, maintype="application", subtype="pdf", filename="inner.pdf")
    outer = email()
    outer.set_content("forwarded")
    outer.add_attachment(inner)
    outer.add_attachment(b"x" * 5_000_001, maintype="application", subtype="pdf", filename="big.pdf")
    for n in range(5):
        outer.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename=f"{n}.pdf")
    got = {f["name"]: base64.b64decode(f["data"]) for f in handler.read_mail(outer.as_bytes())["files"]}
    assert got["inner.pdf"] == PDF and got["big.pdf"] == b"" and len(got) == 7
    assert sum(1 for data in got.values() if data) <= 5
