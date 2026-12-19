"""Tools the agent runtime can call, and the mock CRM connector.

Rules every tool follows:
* Tenant and user come from the verified run credential, never from arguments.
* Tools run inside ``tenant_tx``, so row-level security applies even if a tool has a bug.
* Retrieval filters by the user's roles in SQL *before* ranking, so a document the user can't
  read never competes for a slot and its existence is never revealed.
* Writes pass a deterministic validator before anything is stored. If validation fails, nothing
  is written and the run is flagged for human review.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from .identity import RunCredential


class ValidationFailed(Exception):
    """A proposed write failed the deterministic gate. Nothing was written."""


class SearchArgs(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=10)


class ReadArgs(BaseModel, extra="forbid"):
    document_id: str


class UpsertContactArgs(BaseModel, extra="forbid"):
    name: str
    email: str
    company: str | None = None
    source_document_id: str


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    writes: bool
    fn: Callable[[RunCredential, Any, BaseModel], dict]

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.args_model.model_json_schema(), "writes": self.writes}


def _search_documents(cred: RunCredential, conn, args: SearchArgs) -> dict:
    rows = conn.execute(
        """SELECT id::text, title, left(body, 160) AS snippet,
                  ts_rank(search, websearch_to_tsquery('english', %(q)s)) AS rank
             FROM platform.documents
            WHERE acl_roles && %(roles)s                -- permission filter first
              AND search @@ websearch_to_tsquery('english', %(q)s)
            ORDER BY rank DESC, created_at DESC
            LIMIT %(limit)s""",
        {"q": args.query, "roles": list(cred.roles), "limit": args.limit},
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


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _upsert_contact(cred: RunCredential, conn, args: UpsertContactArgs) -> dict:
    # Deterministic write gate: the model proposes, code decides.
    problems = []
    if not EMAIL_RE.match(args.email):
        problems.append("email is not valid")
    if not args.name.strip() or len(args.name) > 120:
        problems.append("name is missing or too long")
    doc_id = _parse_uuid(args.source_document_id)
    source = None
    if doc_id:
        source = conn.execute(
            "SELECT body FROM platform.documents WHERE id = %s AND acl_roles && %s",
            (doc_id, list(cred.roles)),
        ).fetchone()
    if source is None:
        problems.append("source document is not readable by this user")
    elif args.email.lower() not in source["body"].lower():
        problems.append("email does not appear in the source document")
    if problems:
        raise ValidationFailed("; ".join(problems))

    row = conn.execute(
        """INSERT INTO platform.crm_contacts (name, company, email, source_document_id, created_by)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id, email) DO UPDATE
             SET name = EXCLUDED.name, company = EXCLUDED.company
           RETURNING id::text, (xmax = 0) AS created""",
        (args.name.strip(), args.company, args.email.lower(), doc_id, cred.user_id),
    ).fetchone()
    return {"status": "created" if row["created"] else "updated", "contact_id": row["id"]}


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in [
        Tool("search_documents", "Search this company's documents the user may read.",
             SearchArgs, False, _search_documents),
        Tool("read_document", "Read one document by id.", ReadArgs, False, _read_document),
        Tool("crm_upsert_contact", "Create or update a CRM contact from a source document.",
             UpsertContactArgs, True, _upsert_contact),
    ]
}
