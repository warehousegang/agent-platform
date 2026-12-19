"""Mock CRM connector: create or update a contact from a source document.

Stands in for a real CRM (Salesforce, HubSpot). The validator is the deterministic write gate:
the model proposes a contact, and code checks it against the source document before anything
is written.
"""

from __future__ import annotations

import re

from pydantic import BaseModel

from ..identity import RunCredential
from ..registry import Tool, ValidationFailed, register


class UpsertContactArgs(BaseModel, extra="forbid"):
    name: str
    email: str
    company: str | None = None
    source_document_id: str


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _source_body(cred: RunCredential, conn, document_id: str) -> str | None:
    from ..tools import parse_uuid

    doc_id = parse_uuid(document_id)
    if doc_id is None:
        return None
    row = conn.execute("SELECT body FROM platform.documents WHERE id = %s AND acl_roles && %s",
                       (doc_id, list(cred.roles))).fetchone()
    return row["body"] if row else None


def validate_contact(cred: RunCredential, conn, args: UpsertContactArgs) -> None:
    problems = []
    if not EMAIL_RE.match(args.email):
        problems.append("email is not valid")
    if not args.name.strip() or len(args.name) > 120:
        problems.append("name is missing or too long")
    body = _source_body(cred, conn, args.source_document_id)
    if body is None:
        problems.append("source document is not readable by this user")
    elif args.email.lower() not in body.lower():
        problems.append("email does not appear in the source document")
    if problems:
        raise ValidationFailed("; ".join(problems))


def upsert_contact(cred: RunCredential, conn, args: UpsertContactArgs) -> dict:
    row = conn.execute(
        """INSERT INTO platform.crm_contacts (name, company, email, source_document_id, created_by)
           VALUES (%s, %s, %s, %s::uuid, %s)
           ON CONFLICT (tenant_id, email) DO UPDATE
             SET name = EXCLUDED.name, company = EXCLUDED.company
           RETURNING id::text, (xmax = 0) AS created""",
        (args.name.strip(), args.company, args.email.lower(), args.source_document_id, cred.user_id),
    ).fetchone()
    return {"status": "created" if row["created"] else "updated", "contact_id": row["id"]}


crm_upsert_contact = register(Tool(
    "crm_upsert_contact", "Create or update a CRM contact from a source document.",
    UpsertContactArgs, upsert_contact, writes=True, validator=validate_contact,
    owner="platform", status="stable",
    contract_args=lambda ctx: {"name": "Canary Person", "email": "canary@other.example",
                               "source_document_id": ctx.other_tenant_document_id},
))
