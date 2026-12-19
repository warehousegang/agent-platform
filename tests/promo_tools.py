"""Read-only tools used by the promotion tests (tests/test_promotion.py).

README
------
Looks up one document title. No credentials, no client system: it exists so promotion review
can be tested end to end. Failure behavior: returns not_found for anything this user can't read.
Owner: alex.
"""

from pydantic import BaseModel


class LookupArgs(BaseModel, extra="forbid"):
    document_id: str


def lookup(cred, conn, args: LookupArgs) -> dict:
    row = conn.execute("SELECT id::text, title FROM platform.documents WHERE id::text = %s AND acl_roles && %s",
                       (args.document_id, list(cred.roles))).fetchone()
    return {"status": "ok", "item": row} if row else {"status": "not_found"}
