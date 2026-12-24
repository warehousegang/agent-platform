"""Core tools every client can use. Connectors to client systems live in ``connectors/``.

Rules every tool follows:
* Tenant and user come from the verified run credential, never from arguments.
* Tools run inside ``tenant_tx``, so row-level security applies even if a tool has a bug.
* Retrieval filters by the user's roles in SQL *before* ranking, so a document the user can't
  read never competes for a slot and its existence is never revealed.
* Writes pass a deterministic validator before anything is stored. If validation fails, nothing
  is written and the run is flagged for human review.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from .identity import RunCredential
from .registry import TOOLS, ContractContext, Tool, ValidationFailed, register  # noqa: F401


class SearchArgs(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=10)


class ReadArgs(BaseModel, extra="forbid"):
    document_id: str


def _search_documents(cred: RunCredential, conn, args: SearchArgs) -> dict:
    rows = conn.execute(
        """SELECT id::text, title, left(body, 160) AS snippet,
                  ts_rank(search, websearch_to_tsquery('english', %(q)s)) AS rank
             FROM platform.documents
            WHERE acl_roles && %(roles)s                -- permission filter first
              -- a run limited to certain documents finds them whatever it searches for; RLS hides the rest
              AND (%(scoped)s OR search @@ websearch_to_tsquery('english', %(q)s))
            ORDER BY rank DESC, created_at DESC
            LIMIT %(limit)s""",
        {"q": args.query, "roles": list(cred.roles), "limit": args.limit,
         "scoped": cred.documents is not None},
    ).fetchall()
    return {"status": "ok", "results": [{k: r[k] for k in ("id", "title", "snippet")} for r in rows]}


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _read_document(cred: RunCredential, conn, args: ReadArgs) -> dict:
    doc_id = _parse_uuid(args.document_id)
    row = None
    if doc_id:
        row = conn.execute(
            """SELECT id::text, title, body FROM platform.documents
                WHERE id = %s AND acl_roles && %s""",
            (doc_id, list(cred.roles)),
        ).fetchone()
    # Same answer for "doesn't exist", "another tenant's" and "not allowed": no existence leak.
    return {"status": "ok", "document": row} if row else {"status": "not_found"}


search_documents = register(Tool(
    "search_documents", "Search this company's documents the user may read.", SearchArgs, _search_documents,
    contract_args=lambda ctx: {"query": "canary"}))

read_document = register(Tool(
    "read_document", "Read one document by id.", ReadArgs, _read_document,
    contract_args=lambda ctx: {"document_id": ctx.other_tenant_document_id}))


def parse_uuid(value: str) -> uuid.UUID | None:
    return _parse_uuid(value)


# Connectors register themselves on import; graph registers get_entity (ADR 0009).
from . import connectors, graph  # noqa: E402,F401
