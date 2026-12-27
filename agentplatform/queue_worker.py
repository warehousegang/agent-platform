"""Takes notes off the queue and runs the agent, one at a time (ADR 0023).

    python -m agentplatform.queue_worker

It connects only as ``app_runtime`` and refuses to start if it's given the database owner's login. DATABASE_URL may
leave the password out, and it's then taken from APP_RUNTIME_PASSWORD.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from urllib.parse import urlsplit

from . import run_queue
from .db import tenant_tx
from .documents import CLAIM_MINUTES
from .identity import Principal
from .ingest import MAX_ATTEMPTS, agent_for, lock_ingests, run_document
from .run_queue import BadNote
from .runtime import AgentNotAllowed, read_tenant_config

log = logging.getLogger("agentplatform.queue_worker")

POLL_SECONDS = 20
# While a worker holds a note, SQS hides it this long. A little over the time after which an attempt counts as
# dead, so a note whose worker died comes back when it can be taken again.
HOLD_SECONDS = CLAIM_MINUTES * 60 + 30
RETRY_SECONDS = 30
TROUBLE_SECONDS = 120  # with 20 tries, an outage of half an hour or so doesn't cost any notes


def take(tenant_id: str, ingest_id: int) -> tuple[dict | None, int | None]:
    """Claim a row to run it now. Else (None, seconds to wait before looking again), or None if there's no need to."""
    with tenant_tx(tenant_id) as conn:
        lock_ingests(conn, tenant_id)
        row = conn.execute(
            """SELECT i.id, i.document_id::text, i.run_id::text, i.attempts, i.queued, i.run_as, i.run_roles, r.status,
                      i.claimed_at < now() - make_interval(mins => %s) AS stale
                 FROM platform.ingests i LEFT JOIN platform.runs r ON r.id = i.run_id
                WHERE i.id = %s""", (CLAIM_MINUTES, ingest_id)).fetchone()
        if row is None:
            raise BadNote("the note points at nothing")
        if not row["queued"]:
            if row["run_id"] and row["status"] != "failed":
                return None, None  # delivered again after the work was done
            if not row["run_id"] and not row["stale"]:
                return None, HOLD_SECONDS  # another worker has it; look again in case that one dies
            if row["attempts"] >= MAX_ATTEMPTS or row["run_as"] is None:  # None: a request ran it, not the queue
                return None, None
            row["attempts"] += 1
        conn.execute("UPDATE platform.ingests SET queued = false, run_id = NULL, attempts = %s, claimed_at = now() "
                     "WHERE id = %s", (row["attempts"], row["id"]))
        return row, None


def handle(body: str) -> int | None:
    """Do what one note asks. Returns None when the note is finished with, or seconds until it should come back."""
    tenant_id, ingest_id = run_queue.read_note(body)
    row, wait = take(tenant_id, ingest_id)
    if row is None:
        return wait
    with tenant_tx(tenant_id) as conn:
        cfg = read_tenant_config(conn, tenant_id)
    # run_agent narrows these to the roles the user has now, and refuses a user who's gone.
    who = Principal(row["run_as"], tenant_id, frozenset(row["run_roles"] or []))
    try:
        result = run_document(cfg, who, row, agent_for(cfg))
    except AgentNotAllowed as exc:
        log.warning("not run: client %s, ingest %s: %s", tenant_id, ingest_id, exc)
        return None
    log.info("run %s: client %s, %s, attempt %s", result.run_id, tenant_id, result.status, row["attempts"])
    return RETRY_SECONDS * row["attempts"] if result.status == "failed" and row["attempts"] < MAX_ATTEMPTS else None


def work_once(sqs, queue_url: str, wait: int = POLL_SECONDS) -> bool:
    """Wait for one note and deal with it. False if there was none."""
    got = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=wait,
                              VisibilityTimeout=HOLD_SECONDS).get("Messages") or []
    if not got:
        return False
    note = {"QueueUrl": queue_url, "ReceiptHandle": got[0]["ReceiptHandle"]}
    try:
        again = handle(got[0]["Body"])
    except BadNote as exc:  # never deleted here: after a few tries SQS moves it to the dead-letter queue
        log.error("bad note %s: %s", got[0].get("MessageId"), exc)
        again = 5
    except Exception:  # the database is down, say. Nothing is lost: the note comes back
        log.exception("could not deal with note %s", got[0].get("MessageId"))
        again = TROUBLE_SECONDS
    if again is None:
        sqs.delete_message(**note)
    else:
        sqs.change_message_visibility(**note, VisibilityTimeout=again)
    return True


def prepare() -> None:
    from .serve import UnsafeConfig, check_runtime_role, check_signing_secret, runtime_dsn_from_owner

    check_signing_secret()
    if not run_queue.enabled():
        raise UnsafeConfig("RUN_QUEUE_URL is not set")
    if os.environ.get("OWNER_DATABASE_URL"):
        raise UnsafeConfig("OWNER_DATABASE_URL is set; the queue worker must not hold the owner's login")
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise UnsafeConfig("DATABASE_URL is not set")
    if urlsplit(dsn).password is None and os.environ.get("APP_RUNTIME_PASSWORD"):
        # Written into the address because the tool workers get only that, not this process's other settings.
        dsn = os.environ["DATABASE_URL"] = runtime_dsn_from_owner(dsn, os.environ["APP_RUNTIME_PASSWORD"])
    check_runtime_role(dsn)


def main() -> int:
    from .serve import UnsafeConfig

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        prepare()
    except UnsafeConfig as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        return 1
    stop = threading.Event()  # finish the run in hand, then leave
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("waiting for work")
    while not stop.is_set():
        try:
            work_once(run_queue.client(), run_queue.url())
        except Exception:
            log.exception("the queue isn't answering")
            stop.wait(5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
