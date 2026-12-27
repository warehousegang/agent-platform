"""A client's own email address: mail to it becomes a document and a run (ADR 0028).

    <client id>-<tag>@<MAIL_DOMAIN>

On AWS, SES receives the mail and a small function (``infra/aws/mail/handler.py``) reads it and posts it to
``/v1/mail``, signed with MAIL_KEY. The client comes only from the address and its random tag.
Nothing in the mail is trusted. Unless every check passes it's held for a person, in a table no tool reads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError

from .config import TenantConfig
from .db import tenant_tx
from .identity import Principal
from .ingest import (
    CLIENT_ID,
    MAX_BYTES,
    MAX_TEXT,
    MIN_TOKEN,
    UPLOADS_PER_HOUR,
    Message,
    _claim,
    _may_add,
    _message,
    _run_claimed,
    _run_for_staff,
    agent_for,
    lock_ingests,
)
from .runtime import read_tenant_config
from .settings import demo_mode

MAIL_PER_HOUR = 60     # per client, that go straight to the agent. The rest wait for a person
MAX_HELD = 500         # per client, waiting. Beyond that mail is dropped here; the original stays in S3 for 30 days
MAX_SENDERS = 200
SIGNED_SECONDS = 300   # how old a signed request may be
MAIL_TEXT = MAX_TEXT - 3000  # leaves room for the From, Subject and attachment lines

TAG = "abcdefghijkmnpqrstuvwxyz23456789"  # 12 of these: about 59 bits
ADDRESS_LIMIT = 64     # what email allows before the @
SENDER = re.compile(r"^(?:[^\s@,;<>*\"]+)?@[a-z0-9-]+(?:\.[a-z0-9-]+)+\Z")  # a whole address, or @company.com

router = APIRouter()
log = logging.getLogger("agentplatform.mailbox")


def domain() -> str:
    """Where clients' addresses live, or nothing if this deployment takes no mail."""
    return os.environ.get("MAIL_DOMAIN", "").strip().lower() if len(_key()) >= MIN_TOKEN else ""


def _key() -> str:
    return os.environ.get("MAIL_KEY", "")


class Verdicts(BaseModel, extra="forbid"):
    """What SES found. Only PASS counts: it also says FAIL, GRAY, PROCESSING_FAILED and DISABLED."""

    virus: str = ""
    spam: str = ""
    dmarc: str = ""  # the From address is really from its domain


class MailIn(BaseModel, extra="forbid"):
    recipient: str = Field(max_length=400)
    message_id: str = Field(min_length=1, max_length=2000)
    sender: str = Field(default="", max_length=400)  # the one From address, or nothing if there isn't exactly one
    subject: str = Field(default="", max_length=2000)
    text: str = ""
    attachments: list[str] = Field(default=[], max_length=100)
    verdicts: Verdicts


# ---------------------------------------------------------------------------- settings


def settings_of(conn, tenant_id: str) -> dict:
    """This client's mailbox. One that was never set up is off."""
    box = conn.execute("SELECT tag, run_as, senders, anyone, enabled FROM platform.mailboxes").fetchone()
    box = box or {"tag": "", "run_as": "", "senders": [], "anyone": False, "enabled": False}
    return {**box, "address": f"{tenant_id}-{box['tag']}@{domain()}" if box["tag"] else ""}


def change(p: Principal, *, enabled: bool, anyone: bool, senders: str, new_address: bool = False) -> None:
    """The client's own staff decide whether it takes mail, and from whom. Its runs act as whoever saved this last."""
    cfg, _ = _may_add(p)
    if not domain():
        raise HTTPException(404, "this site doesn't take email")
    listed = sorted({s.strip().lower() for s in re.split(r"[\s,;]+", senders) if s.strip()})
    bad = [s for s in listed if len(s) > 320 or not SENDER.match(s)]
    if bad:
        raise HTTPException(422, f"this isn't an email address or a domain like @company.com: {bad[0][:100]}")
    if len(listed) > MAX_SENDERS:
        raise HTTPException(422, f"list up to {MAX_SENDERS} senders")
    if len(cfg.id) + 13 > ADDRESS_LIMIT:
        raise HTTPException(422, "this client's ID is too long for an email address")
    with tenant_tx(cfg.id) as conn:
        lock_ingests(conn, cfg.id)
        tag = settings_of(conn, cfg.id)["tag"]
        if new_address or not tag:
            tag = "".join(secrets.choice(TAG) for _ in range(12))
        conn.execute(
            """INSERT INTO platform.mailboxes (tag, run_as, senders, anyone, enabled) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id) DO UPDATE SET tag = excluded.tag, run_as = excluded.run_as,
                 senders = excluded.senders, anyone = excluded.anyone, enabled = excluded.enabled,
                 updated_at = now()""",
            (tag, p.user_id, listed, anyone, enabled))
        _log(conn, p.user_id, "mailbox_changed", {"enabled": enabled, "anyone": anyone, "senders": listed,
                                                  "new_address": new_address})


def _log(conn, user_id: str, event: str, result: dict) -> None:
    conn.execute("INSERT INTO platform.audit_events (user_id, event_type, result) VALUES (%s, %s, %s)",
                 (user_id, event, json.dumps(result)))


# ---------------------------------------------------------------------------- mail coming in


def _find(recipient: str) -> tuple[TenantConfig, dict] | None:
    """Whose address this is. A wrong tag, an unknown client and a mailbox that's off all look the same."""
    local, _, at = recipient.strip().lower().rpartition("@")
    client_id, _, tag = local.rpartition("-")
    cfg, box = None, None
    if at == domain() and CLIENT_ID.match(client_id):
        with tenant_tx(client_id) as conn:
            cfg = read_tenant_config(conn, client_id)
            box = settings_of(conn, client_id)
    usable = cfg is not None and cfg.kind == "client" and box["enabled"] and bool(box["tag"])
    match = hmac.compare_digest(tag.encode(), (box["tag"] if usable else "x" * 12).encode())
    return (cfg, box) if usable and match else None


def reasons_to_hold(box: dict, mail: MailIn) -> list[str]:
    """Why a person has to look first. Empty means it may go to the agent."""
    sender = mail.sender.strip().lower()
    why = []
    if mail.verdicts.virus != "PASS":
        why.append("The virus scan didn't clear it")
    if mail.verdicts.spam != "PASS":
        why.append("It may be spam")
    if mail.verdicts.dmarc != "PASS" or not sender:
        why.append("We couldn't confirm who really sent it")
    if not box["anyone"] and not {sender, "@" + sender.rpartition("@")[2]} & set(box["senders"]):
        why.append("The sender isn't on your list")
    if not mail.text.strip():
        why.append("It has no text the agent can read")
    if len(mail.text) > MAIL_TEXT:
        why.append("It's too long, so the end was cut off")
    return why


def _as_message(mail: MailIn) -> Message:
    def clean(s: str) -> str:
        return s.replace("\x00", "").encode("utf-8", "replace").decode()

    text = clean(mail.text).strip()[:MAIL_TEXT] or "(no text)"
    if mail.attachments:
        names = ", ".join(" ".join(clean(a).split())[:80] for a in mail.attachments[:20])
        text += f"\n\nAttachments, not read: {names}"
    m = _message("x", clean(mail.sender), clean(mail.subject)[:300], text, len(mail.attachments))
    # Over everything the sender controls, so nobody can take the id of someone else's mail.
    seen = json.dumps([mail.message_id, mail.sender, mail.subject, mail.text])
    m.message_id = "mail:" + hashlib.sha256(seen.encode()).hexdigest()
    return m


def _hold(cfg: TenantConfig, mail: MailIn, m: Message, reasons: list[str]) -> str:
    with tenant_tx(cfg.id) as conn:
        lock_ingests(conn, cfg.id)
        waiting = conn.execute("SELECT count(*) AS n FROM platform.held_mail WHERE decision IS NULL").fetchone()["n"]
        if waiting >= MAX_HELD:
            log.error("mail dropped: client %s has %s waiting", cfg.id, waiting)
            return "dropped"
        row = conn.execute(
            """INSERT INTO platform.held_mail (message_id, sender, title, body, reasons) VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (tenant_id, message_id) DO NOTHING RETURNING id::text""",
            (m.message_id, mail.sender.replace("\x00", "")[:400].encode("utf-8", "replace").decode(), m.title, m.body,
             reasons)).fetchone()
        if row:
            _log(conn, "mail", "mail_held", {"held_id": row["id"], "reasons": reasons})
    return "held"


def receive(mail: MailIn) -> str:
    """Take in one email for one address. Raises only when it should be delivered again."""
    found = _find(mail.recipient)
    if found is None:
        log.warning("mail for an address that isn't in use")
        return "no such address"
    cfg, box = found
    m = _as_message(mail)
    with tenant_tx(cfg.id) as conn:
        if conn.execute("SELECT 1 FROM platform.held_mail WHERE message_id = %s", (m.message_id,)).fetchone():
            return "held"  # delivered again. If a person discarded it, it stays discarded
        taken = conn.execute("SELECT 1 FROM platform.ingests WHERE message_id = %s", (m.message_id,)).fetchone()
        user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (box["run_as"],)).fetchone()
    reasons = [] if taken else reasons_to_hold(box, mail)  # one already taken may be here to finish its run
    if user is None or not set(user["roles"]) & set(cfg.roles.get("ingest_documents", [])):
        if taken:
            return "taken"
        reasons.append("Whoever turned this address on can't add documents any more")
    if reasons:
        return _hold(cfg, mail, m, reasons)
    p = Principal(box["run_as"], cfg.id, frozenset(user["roles"]))
    try:
        row, run_now = _claim(cfg, p, m, agent_for(cfg), cfg.roles.get("read_document", []), MAIL_PER_HOUR)
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        return _hold(cfg, mail, m, [f"More than {MAIL_PER_HOUR} emails came in an hour"])
    _run_claimed(cfg, p, m, agent_for(cfg), row, run_now)
    return "taken"


# ---------------------------------------------------------------------------- mail that waits for a person


def may_decide(cfg_roles: dict, viewer: frozenset[str]) -> bool:
    """Whoever may add documents may also see what's waiting to become one."""
    return bool(viewer & set(cfg_roles.get("ingest_documents") or []))


def held(conn) -> list[dict]:
    return conn.execute(
        """SELECT id::text, sender, title, body, reasons, created_at FROM platform.held_mail
            WHERE decision IS NULL ORDER BY created_at DESC, id LIMIT 50""").fetchall()


def count_held(conn) -> int:
    return conn.execute("SELECT count(*) AS n FROM platform.held_mail WHERE decision IS NULL").fetchone()["n"]


def _decide(conn, p: Principal, held_id: str, decision: str) -> None:
    """Once only. The text goes: a mail let in is a document now, and a discarded one shouldn't be kept."""
    row = conn.execute(
        """UPDATE platform.held_mail SET decision = %s, decided_by = %s, decided_at = now(), body = ''
            WHERE id::text = %s AND decision IS NULL RETURNING id""", (decision, p.user_id, held_id)).fetchone()
    if row is None:
        raise HTTPException(409, "someone already decided on this email")
    _log(conn, p.user_id, f"mail_{decision}", {"held_id": held_id})


def discard(p: Principal, held_id: str) -> None:
    cfg, _ = _may_add(p)
    with tenant_tx(cfg.id) as conn:
        _decide(conn, p, held_id, "discarded")


def let_in(p: Principal, held_id: str) -> str:
    """Make it a document and run the agent on it, as the person who vouched for it. Returns the document's id."""
    cfg, roles = _may_add(p)
    readers = cfg.roles.get("read_document", [])
    if not roles & set(readers):
        raise HTTPException(403, "your role may not read documents")
    with tenant_tx(cfg.id) as conn:
        row = conn.execute("""SELECT message_id, title, body FROM platform.held_mail
                               WHERE id::text = %s AND decision IS NULL""", (held_id,)).fetchone()
    if row is None:
        raise HTTPException(409, "someone already decided on this email")
    m = Message(row["message_id"], row["title"], row["body"])
    # The decision and the document are saved together, or neither is.
    claimed, _ = _claim(cfg, p, m, agent_for(cfg), readers, UPLOADS_PER_HOUR,
                        also=lambda conn: _decide(conn, p, held_id, "let_in"))
    _run_for_staff(cfg, p, claimed)
    return claimed["document_id"]


# ---------------------------------------------------------------------------- the one caller


def sign(key: str, at: int, digest: str) -> str:
    return hmac.new(key.encode(), f"{at}.{digest}".encode(), hashlib.sha256).hexdigest()


def _check_signature(at: str, digest: str, signature: str) -> None:
    """Before the body is read, so nobody else can make the server read one."""
    good = at.isdecimal() and len(at) < 12 and abs(time.time() - int(at)) <= SIGNED_SECONDS
    match = hmac.compare_digest(signature.encode(), sign(_key(), int(at) if good else 0, digest).encode())
    if not (good and match):
        raise HTTPException(401, "invalid signature")


@router.post("/v1/mail")
async def mail(request: Request, x_mail_time: str = Header(default=""), x_mail_digest: str = Header(default=""),
               x_mail_signature: str = Header(default="")) -> dict:
    if demo_mode() or not domain():
        raise HTTPException(404, "this site doesn't take email")
    _check_signature(x_mail_time, x_mail_digest, x_mail_signature)
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BYTES:
            raise HTTPException(413, f"the request is over {MAX_BYTES} bytes")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest().encode(), x_mail_digest.encode()):
        raise HTTPException(401, "invalid signature")
    try:
        got = MailIn.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(422, f"{exc.errors()[0]['loc']}: {exc.errors()[0]['msg']}") from None
    return {"status": await run_in_threadpool(receive, got)}
