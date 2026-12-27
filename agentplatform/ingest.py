"""Ingest: a client's email or webhook becomes one document and one run (ADR 0016).

    POST /v1/ingest/<client id>
    Authorization: Bearer <the client's token>
    Content-Type: application/json   {"message_id": ..., "from": ..., "subject": ..., "text": ...}
              or: message/rfc822     a raw email

The token proves which client is calling. Everything in the message is untrusted: it is stored as a
document and never becomes the agent's task. The run acts as the client's declared service user, and its
credential covers only the document that arrived.

Senders retry anything that isn't a 2xx, so each message is processed once and a failure can be resumed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from email import policy as email_policy
from email.parser import BytesParser

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError

from .config import TenantConfig
from .db import tenant_tx
from .documents import CLAIM_MINUTES, RUNNABLE, find_document
from .identity import Principal
from .models import build_model
from .runtime import AgentNotAllowed, RunResult, read_tenant_config, run_agent
from .settings import demo_mode
from .trails import viewer_roles

MAX_BYTES = 1_000_000     # the whole request, attachments included
MAX_TEXT = 50_000         # same as POST /v1/documents
MIN_TOKEN = 32
UPLOADS_PER_HOUR = 200    # per client, for documents staff add
MAX_ATTEMPTS = 3
TASK = "Process the new document."  # fixed, so a sender can't write the agent's instructions

OURS = ("upload:", "document:")  # message ids made here, for documents staff add. A sender may not use them

CLIENT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}\Z")

router = APIRouter()


class MessageIn(BaseModel, extra="forbid"):
    message_id: str = Field(min_length=1, max_length=500)
    sender: str = Field(default="", max_length=500, alias="from")
    subject: str = Field(default="", max_length=1000)
    text: str = Field(min_length=1)


@dataclass
class Message:
    message_id: str
    title: str
    body: str
    attachments: int = 0

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps([self.title, self.body]).encode()).hexdigest()


# ---------------------------------------------------------------------------- reading a message


def _message(message_id: str, sender: str, subject: str, text: str, attachments: int = 0) -> Message:
    message_id, sender, subject, text = (v.replace("\x00", "").strip() for v in (message_id, sender, subject, text))
    subject = " ".join(subject.split())
    body = f"From: {sender}\nSubject: {subject}\n\n{text}"
    try:
        (message_id + body).encode()
    except UnicodeEncodeError:
        raise HTTPException(422, "the message has text that isn't valid Unicode") from None
    if not text:
        raise HTTPException(422, "the message has no text")
    if not 1 <= len(message_id) <= 500:
        raise HTTPException(422, "the message id must be 1 to 500 characters")
    if message_id.startswith(OURS):
        raise HTTPException(422, "the message id is reserved")
    if len(body) > MAX_TEXT:
        raise HTTPException(413, f"the message is over {MAX_TEXT} characters")
    return Message(message_id, (subject or f"Message from {sender or 'unknown sender'}")[:200], body, attachments)


def parse(content_type: str, raw: bytes) -> Message:
    kind = content_type.partition(";")[0].strip().lower()
    if kind == "application/json":
        try:
            m = MessageIn.model_validate_json(raw)
        except ValidationError as exc:
            e = exc.errors()[0]
            raise HTTPException(422, f"{'.'.join(map(str, e['loc'])) or 'body'}: {e['msg']}") from None
        return _message(m.message_id, m.sender, m.subject, m.text)
    if kind == "message/rfc822":
        try:
            mail = BytesParser(policy=email_policy.default).parsebytes(raw)
            part = mail.get_body(("plain",))
            text = part.get_content() if part else ""
            # Without its own id, the same bytes are the same message.
            message_id = str(mail["Message-ID"] or "") or f"sha256:{hashlib.sha256(raw).hexdigest()}"
            sender, subject = str(mail["From"] or ""), str(mail["Subject"] or "")
            attachments = sum(1 for _ in mail.iter_attachments()) if mail.is_multipart() else 0
        except (LookupError, ValueError, TypeError, AttributeError):  # the parser's ways of refusing bad mail
            raise HTTPException(422, "the email couldn't be read") from None
        if not text.strip():
            raise HTTPException(422, "the email has no plain-text part")
        return _message(message_id, sender, subject, text, attachments)
    raise HTTPException(415, "send application/json or message/rfc822")


# ---------------------------------------------------------------------------- who is calling


def _authenticate(client_id: str, authorization: str) -> TenantConfig:
    """The client whose own token this is. Unknown client, ingest off and wrong token all look the same."""
    cfg = None
    if CLIENT_ID.match(client_id):
        with tenant_tx(client_id) as conn:
            cfg = read_tenant_config(conn, client_id)
    expected = ""
    if cfg is not None and cfg.kind == "client" and cfg.ingest is not None:
        expected = os.environ.get(cfg.ingest.secret, "")
    usable = len(expected) >= MIN_TOKEN
    scheme, _, token = authorization.partition(" ")
    match = hmac.compare_digest(token.strip().encode(), (expected if usable else "x" * MIN_TOKEN).encode())
    if not (usable and match and scheme.lower() == "bearer"):
        raise HTTPException(401, "invalid ingest token")
    return cfg


def _service_user(cfg: TenantConfig) -> Principal:
    with tenant_tx(cfg.id) as conn:
        user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (cfg.ingest.run_as,)).fetchone()
    if user is None or not set(user["roles"]) & set(cfg.roles.get("ingest_documents", [])):
        raise HTTPException(503, "ingest isn't set up: its service user may not ingest documents")
    return Principal(cfg.ingest.run_as, cfg.id, frozenset(user["roles"]))


# ---------------------------------------------------------------------------- once per message


def _claim(cfg: TenantConfig, p: Principal, m: Message, agent: str, acl_roles: list[str],
           max_per_hour: int, event: str = "message_ingested") -> tuple[dict, bool]:
    """Take this message, storing its document the first time. Returns its row, and whether to run it now."""
    with tenant_tx(cfg.id) as conn:
        # One claim at a time per client: makes the hourly count exact and settles two deliveries at once.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('ingest:' || %s, 0))", (cfg.id,))
        row = conn.execute(
            """SELECT i.id, i.content_hash, i.document_id::text, i.run_id::text, i.attempts, r.status,
                      i.claimed_at < now() - make_interval(mins => %s) AS stale
                 FROM platform.ingests i LEFT JOIN platform.runs r ON r.id = i.run_id
                WHERE i.message_id = %s""", (CLAIM_MINUTES, m.message_id)).fetchone()
        if row is None:
            recent = conn.execute(  # senders and staff have a limit each, so neither can use up the other's
                """SELECT count(*) AS n FROM platform.ingests WHERE created_at > now() - interval '1 hour'
                      AND starts_with(message_id, 'upload:') = %s""",
                (m.message_id.startswith(OURS),)).fetchone()["n"]
            if recent >= max_per_hour:
                raise HTTPException(429, "hourly ingest limit reached", headers={"Retry-After": "600"})
            doc = conn.execute(
                "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
                (m.title, m.body, acl_roles)).fetchone()["id"]
            row = conn.execute(
                """INSERT INTO platform.ingests (message_id, content_hash, document_id) VALUES (%s, %s, %s)
                   RETURNING id, document_id::text, attempts""", (m.message_id, m.digest, doc)).fetchone()
            conn.execute("""INSERT INTO platform.audit_events (user_id, agent, event_type, result)
                            VALUES (%s, %s, %s, %s)""",
                         (p.user_id, agent, event, json.dumps({"document_id": doc})))
            return row, True
        return _claim_again(conn, row, m.digest)


def _claim_again(conn, row: dict, digest: str) -> tuple[dict, bool]:
    """The same message or document again: resume it if its last attempt failed or died, else leave it."""
    if row["content_hash"] != digest:
        raise HTTPException(409, "a different message with this id was already received")
    if row["run_id"] and row["status"] != "failed":
        return row, False
    if not row["run_id"] and not row["stale"]:
        raise HTTPException(409, "this message is still being processed", headers={"Retry-After": "60"})
    if row["attempts"] >= MAX_ATTEMPTS:
        return row, False
    conn.execute("""UPDATE platform.ingests SET run_id = NULL, attempts = attempts + 1, claimed_at = now()
                     WHERE id = %s""", (row["id"],))
    return {**row, "attempts": row["attempts"] + 1}, True


def _release(cfg: TenantConfig, row: dict) -> None:
    """Nothing ran, so the next delivery may try at once."""
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET claimed_at = '-infinity' WHERE id = %s", (row["id"],))


def process(cfg: TenantConfig, m: Message) -> dict:
    p = _service_user(cfg)
    row, run_now = _claim(cfg, p, m, cfg.ingest.agent, cfg.ingest.acl_roles or cfg.roles.get("read_document", []),
                          cfg.ingest.max_per_hour)
    answer = {"document_id": row["document_id"], "attachments_ignored": m.attachments}
    if not run_now:
        return {**answer, "run_id": row["run_id"], "status": row["status"] or "failed", "duplicate": True}
    try:
        result = _run(cfg, p, row, cfg.ingest.agent)
    except AgentNotAllowed as exc:
        raise HTTPException(503, f"ingest isn't set up: {exc}") from exc
    if result.status == "failed" and row["attempts"] < MAX_ATTEMPTS:  # e.g. the model is down: ask for a redelivery
        raise HTTPException(503, "the run failed; send the message again", headers={"Retry-After": "60"})
    return {**answer, "run_id": result.run_id, "status": result.status, "duplicate": False}


def _run(cfg: TenantConfig, p: Principal, row: dict, agent: str) -> RunResult:
    """Run the agent on this one document, and note which run it was."""
    try:
        result = run_agent(p, agent, TASK, build_model(cfg.model), documents=frozenset({row["document_id"]}))
    except Exception:
        _release(cfg, row)
        raise
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET run_id = %s WHERE id = %s", (result.run_id, row["id"]))
    return result


# ---------------------------------------------------------------------------- documents staff add (ADR 0022)


def _may_add(p: Principal) -> tuple[TenantConfig, frozenset[str]]:
    """The client's config and this person's roles, if they may add documents."""
    with tenant_tx(p.tenant_id) as conn:
        cfg, roles = read_tenant_config(conn, p.tenant_id), viewer_roles(conn, p)
    if cfg is None or not roles & set(cfg.roles.get("ingest_documents", [])):
        raise HTTPException(403, "your role may not add documents")
    return cfg, roles


def upload(p: Principal, title: str, body: str, acl_roles: list[str]) -> str:
    """Store a document from the client's own staff and run the agent on it, once. Returns the document's id."""
    cfg, roles = _may_add(p)
    title, body = " ".join(title.replace("\x00", "").split()), body.replace("\x00", "").strip()
    acl_roles = sorted(set(acl_roles))
    if not 1 <= len(title) <= 200:
        raise HTTPException(422, "give the document a title of up to 200 characters")
    if not body:
        raise HTTPException(422, "the document has no text")
    if len(body) > MAX_TEXT:
        raise HTTPException(413, f"the document is over {MAX_TEXT:,} characters")
    try:
        (title + body).encode()
    except UnicodeEncodeError:
        raise HTTPException(422, "the document has text that isn't valid Unicode") from None
    if not acl_roles or set(acl_roles) - set(cfg.roles.get("read_document", [])):
        raise HTTPException(422, "choose who may read it from the roles listed")
    if not set(acl_roles) & roles:  # the agent acts as this person, so it couldn't read the document either
        raise HTTPException(422, "include one of your own roles, or the agent can't read it for you")
    key = hashlib.sha256(json.dumps([title, body, acl_roles]).encode()).hexdigest()
    m = Message(f"upload:{key}", title, body)
    row, run_now = _claim(cfg, p, m, _agent(cfg), acl_roles, UPLOADS_PER_HOUR, "document_uploaded")
    if run_now:
        _run_for_staff(cfg, p, row)
    return row["document_id"]


def process_again(p: Principal, document_id: str) -> None:
    """Run the agent on a document that never got a finished run. One with a result is left alone."""
    cfg, roles = _may_add(p)
    with tenant_tx(cfg.id) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('ingest:' || %s, 0))", (cfg.id,))
        doc = find_document(conn, roles, document_id)
        if doc is None:
            raise HTTPException(404, "document not found")
        if doc["state"] not in RUNNABLE:
            raise HTTPException(409, "this document already has a result or is being processed")
        digest = Message("", doc["title"], doc["body"]).digest
        row = conn.execute(
            """SELECT i.id, i.content_hash, i.document_id::text, i.run_id::text, i.attempts, r.status,
                      i.claimed_at < now() - make_interval(mins => %s) AS stale
                 FROM platform.ingests i LEFT JOIN platform.runs r ON r.id = i.run_id
                WHERE i.document_id = %s ORDER BY i.id LIMIT 1""", (CLAIM_MINUTES, doc["id"])).fetchone()
        if row is None:
            row = conn.execute(
                """INSERT INTO platform.ingests (message_id, content_hash, document_id) VALUES (%s, %s, %s)
                   RETURNING id, document_id::text, attempts""",
                (f"document:{doc['id']}", digest, doc["id"])).fetchone()
        else:
            row, run_now = _claim_again(conn, row, digest)
            if not run_now:
                raise HTTPException(409, f"the agent has already tried this document {MAX_ATTEMPTS} times")
    _run_for_staff(cfg, p, row)


def _agent(cfg: TenantConfig) -> str:
    return cfg.ingest.agent if cfg.ingest else "document_intake"


def _run_for_staff(cfg: TenantConfig, p: Principal, row: dict) -> None:
    try:
        _run(cfg, p, row, _agent(cfg))
    except AgentNotAllowed as exc:
        raise HTTPException(403, str(exc)) from exc


@router.post("/v1/ingest/{client_id}")
async def ingest(client_id: str, request: Request, authorization: str = Header(default="")) -> dict:
    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    cfg = await run_in_threadpool(_authenticate, client_id, authorization)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BYTES:
            raise HTTPException(413, f"the request is over {MAX_BYTES} bytes")
    message = parse(request.headers.get("content-type", ""), raw)
    return await run_in_threadpool(process, cfg, message)
