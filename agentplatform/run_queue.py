"""The queue between receiving a document and running the agent on it (ADR 0023).

With RUN_QUEUE_URL set, whatever stores a document puts a note on an SQS queue and answers at once, and
``queue_worker`` runs the agent. Without it, runs happen inside the request, as before.

A note is a signed pointer to one row of ``platform.ingests`` and nothing else: no document, no user, no roles.
SQS may deliver it twice or late, so the row decides what happens, never the note.
"""

from __future__ import annotations

import os
import time
from functools import lru_cache

import jwt

from .identity import ISSUER, _secret

AUDIENCE = "platform-queue"  # a session or a run credential can't be used as a note, nor the other way round
NOTE_SECONDS = 15 * 24 * 3600  # SQS keeps one for 14 days at most


class BadNote(Exception):
    """Not written by this platform, or it points at nothing."""


def url() -> str:
    return os.environ.get("RUN_QUEUE_URL", "").strip()


def enabled() -> bool:
    return bool(url())


@lru_cache(maxsize=1)
def client():
    import boto3

    return boto3.client("sqs")  # region and credentials come from the host


def write_note(tenant_id: str, ingest_id: int) -> str:
    return jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "tenant": tenant_id, "ingest": ingest_id,
                       "exp": int(time.time()) + NOTE_SECONDS}, _secret(), algorithm="HS256")


def read_note(body: str) -> tuple[str, int]:
    try:
        c = jwt.decode(body, _secret(), algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER,
                       options={"require": ["exp", "tenant", "ingest"]})
    except jwt.PyJWTError as exc:
        raise BadNote(f"unsigned or expired note: {type(exc).__name__}") from exc
    return c["tenant"], c["ingest"]


def send(tenant_id: str, ingest_id: int) -> None:
    # On a standard queue the group is what makes it fair: a client with a long backlog doesn't delay the others.
    client().send_message(QueueUrl=url(), MessageBody=write_note(tenant_id, ingest_id), MessageGroupId=tenant_id)
