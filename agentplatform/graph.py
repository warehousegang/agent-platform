"""Enterprise context graph: a small, permission-aware model of each client.

Entities (company, contact, document, ...) and the relationships between them, per tenant,
under row-level security like every other tenant table. Which entity types exist, and which
roles may see each one, is declared in the tenant's YAML (``entity_types``), never in code.

Two rules make it safe to hand to an agent:

* **Links are made by code, not the model.** After a contact write succeeds, ``after_write``
  deterministically links the contact to its company and its source document, in the same
  transaction, and validates the link like any other write: the company must appear in the
  source document. Reruns reuse the same entities and relationships (idempotent).
* **Visibility is checked before anything is returned.** An entity is visible only if the
  user's roles intersect both its own ``acl_roles`` and its type's current ``acl_roles``.
  ``get_entity`` applies that filter in SQL to the entity *and* to every neighbor, so a hidden
  entity is indistinguishable from one that doesn't exist: no id, no name, no count, no hint.

See docs/adr/0009-enterprise-context-graph.md.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from pydantic import BaseModel, Field, model_validator

from .config import EntityTypeConfig
from .identity import RunCredential
from .registry import Tool, ValidationFailed, register

WORKS_AT = "works_at"              # contact -> company
SOURCE_DOCUMENT = "source_document"  # contact -> document it was taken from
MAX_NEIGHBORS = 50


def normalize(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().lower()


def _parse_uuid(value: str):
    from .tools import parse_uuid

    return parse_uuid(value)


# ---------------------------------------------------------------------------- writing (deterministic)


def _upsert_entity(conn, et: EntityTypeConfig, etype: str, key: str, name: str, attributes: dict,
                   acl_roles: list[str]) -> str:
    attrs = {k: v for k, v in attributes.items() if k in et.attributes}
    row = conn.execute(
        """INSERT INTO platform.entities (type, key, name, attributes, acl_roles)
           VALUES (%s, %s, %s, %s::jsonb, %s)
           ON CONFLICT (tenant_id, type, key) DO UPDATE
             SET name = EXCLUDED.name, attributes = EXCLUDED.attributes, acl_roles = EXCLUDED.acl_roles
           RETURNING id::text""",
        (etype, key, name, _json(attrs), acl_roles)).fetchone()
    return row["id"]


def _json(value) -> str:
    import json

    return json.dumps(value, sort_keys=True)


def _relate(conn, from_id: str, to_id: str, kind: str) -> None:
    conn.execute(
        """INSERT INTO platform.relationships (from_id, to_id, kind) VALUES (%s, %s, %s)
           ON CONFLICT (tenant_id, from_id, to_id, kind) DO NOTHING""", (from_id, to_id, kind))


def link_contact(conn, entity_types: dict[str, EntityTypeConfig], *, name: str, email: str,
                 company: str | None, source_document_id: str,
                 roles: frozenset[str] | None = None) -> dict | None:
    """Link a saved contact to its company and source document. Validates first; idempotent.

    ``roles`` is the acting user's roles: the source document must be readable by them. The
    backfill (a system job) passes None. Returns what was linked, or None if this tenant
    doesn't declare a ``contact`` entity type.
    """
    if "contact" not in entity_types:
        return None
    doc_id = _parse_uuid(source_document_id)
    doc = None
    if doc_id is not None:
        sql = "SELECT id::text, title, body, acl_roles FROM platform.documents WHERE id = %s"
        params: list = [doc_id]
        if roles is not None:
            sql += " AND acl_roles && %s"
            params.append(list(roles))
        doc = conn.execute(sql, params).fetchone()
    problems = []
    if doc is None:
        problems.append("source document is not readable by this user")
    company_name = re.sub(r"\s+", " ", company).strip() if company else None
    if company_name and "company" in entity_types:
        if len(company_name) > 200:
            problems.append("company name is too long")
        elif doc is not None and normalize(company_name) not in normalize(doc["body"]):
            problems.append("company does not appear in the source document")
    if not name.strip() or len(name) > 120:
        problems.append("contact name is missing or too long")
    if problems:
        raise ValidationFailed("link: " + "; ".join(problems))

    contact_t = entity_types["contact"]
    contact_id = _upsert_entity(conn, contact_t, "contact", email.lower(), name.strip(),
                                {"email": email.lower()}, contact_t.acl_roles)
    linked = {"contact": name.strip(), "company": None, "document": None}

    # A contact works at one company: a rerun with a different company moves the link.
    conn.execute("DELETE FROM platform.relationships WHERE from_id = %s AND kind = %s", (contact_id, WORKS_AT))
    if company_name and "company" in entity_types:
        company_t = entity_types["company"]
        company_id = _upsert_entity(conn, company_t, "company", normalize(company_name), company_name, {},
                                    company_t.acl_roles)
        _relate(conn, contact_id, company_id, WORKS_AT)
        linked["company"] = company_name
    if "document" in entity_types:
        doc_t = entity_types["document"]
        # Never wider than the document itself: the graph can't become a way around document ACLs.
        acl = sorted(set(doc_t.acl_roles) & set(doc["acl_roles"]))
        document_id = _upsert_entity(conn, doc_t, "document", doc["id"], doc["title"],
                                     {"document_id": doc["id"]}, acl)
        _relate(conn, contact_id, document_id, SOURCE_DOCUMENT)
        linked["document"] = doc["title"]
    return linked


def _link_upserted_contact(cred: RunCredential, conn, entity_types, args, result: dict) -> dict:
    if result.get("status") not in {"created", "updated"}:
        return result
    linked = link_contact(conn, entity_types, name=args.name, email=args.email, company=args.company,
                          source_document_id=args.source_document_id, roles=cred.roles)
    return {**result, "linked": linked} if linked else result


# Write tools whose successful results are linked into the graph. A new contact connector adds
# its own entry here (same signature), so linking stays one deterministic code path.
LINKERS: dict[str, Callable[..., dict]] = {"crm_upsert_contact": _link_upserted_contact}


def after_write(cred: RunCredential, conn, cfg, tool_name: str, args, result: dict) -> dict:
    """Called by the runtime after a write tool succeeds, inside the same tenant transaction.

    Raises ValidationFailed if the link is invalid, which rolls back the write too.
    """
    linker = LINKERS.get(tool_name)
    if linker is None or not cfg.entity_types:
        return result
    return linker(cred, conn, cfg.entity_types, args, result)


def run_with_links(cred: RunCredential, conn, tool: Tool, parsed) -> dict:
    """Run a tool and, for writes, its context-graph links in the caller's ONE transaction.

    Used by both execution modes (in-process and the sandbox worker), so a failed link always
    rolls back the write it belongs to. The worker reads the tenant's config through RLS here
    rather than trusting it from the caller.
    """
    result = tool.run(cred, conn, parsed)
    if tool.writes:
        from .config import TenantConfig

        row = conn.execute("SELECT config FROM platform.tenants WHERE id = %s", (cred.tenant_id,)).fetchone()
        if row is not None:
            cfg = TenantConfig.model_validate({**row["config"], "users": []})
            result = after_write(cred, conn, cfg, tool.name, parsed, result)
    return result


def backfill(tenant_id: str, entity_types: dict[str, EntityTypeConfig]) -> int:
    """Link every contact that has no links yet (for databases that predate the graph). Idempotent."""
    from .db import tenant_tx

    if "contact" not in entity_types:
        return 0
    with tenant_tx(tenant_id) as conn:
        contacts = conn.execute(
            """SELECT c.name, c.email, c.company, c.source_document_id::text FROM platform.crm_contacts c
                WHERE NOT EXISTS (SELECT 1 FROM platform.entities e JOIN platform.relationships r ON r.from_id = e.id
                                   WHERE e.type = 'contact' AND e.key = lower(c.email))
                ORDER BY c.created_at""").fetchall()
    linked = 0
    for c in contacts:
        try:
            with tenant_tx(tenant_id) as conn:
                link_contact(conn, entity_types, name=c["name"], email=c["email"], company=c["company"],
                             source_document_id=c["source_document_id"])
            linked += 1
        except ValidationFailed:
            continue  # an old contact whose company isn't in its document stays unlinked
    return linked


# ---------------------------------------------------------------------------- reading (permission-aware)


def _entity_types_in_tx(conn) -> dict[str, EntityTypeConfig]:
    row = conn.execute("SELECT config->'entity_types' AS et FROM platform.tenants").fetchone()
    raw = (row or {}).get("et") or {}
    return {k: EntityTypeConfig.model_validate(v) for k, v in raw.items()}


def _visible_types(entity_types: dict[str, EntityTypeConfig], roles) -> list[str]:
    return sorted(t for t, et in entity_types.items() if set(et.acl_roles) & set(roles))


def _shape(row: dict, entity_types: dict[str, EntityTypeConfig]) -> dict:
    allowed = set(entity_types[row["type"]].attributes)
    return {"id": row["id"], "type": row["type"], "name": row["name"],
            "attributes": {k: v for k, v in (row["attributes"] or {}).items() if k in allowed}}


VISIBLE = "{a}.acl_roles && %(roles)s AND {a}.type = ANY(%(types)s)"


def get_entity(cred: RunCredential, conn, args: GetEntityArgs) -> dict:
    entity_types = _entity_types_in_tx(conn)
    params = {"roles": list(cred.roles), "types": _visible_types(entity_types, cred.roles)}
    row = None
    if args.entity_id is not None:
        params["id"] = _parse_uuid(args.entity_id)
        if params["id"] is not None:
            row = conn.execute(
                f"""SELECT id::text, type, name, attributes FROM platform.entities e
                     WHERE e.id = %(id)s AND {VISIBLE.format(a="e")}""", params).fetchone()
    else:
        params.update(type=args.type, name=normalize(args.name or ""))
        row = conn.execute(  # filter first, then pick: hidden matches never influence the choice
            f"""SELECT id::text, type, name, attributes FROM platform.entities e
                 WHERE e.type = %(type)s AND lower(e.name) = %(name)s AND {VISIBLE.format(a="e")}
                 ORDER BY e.created_at, e.id LIMIT 1""", params).fetchone()
    if row is None:
        # Same answer for "doesn't exist", "another tenant's" and "not allowed": no existence leak.
        return {"status": "not_found"}
    params["id"] = row["id"]
    neighbors = conn.execute(
        f"""SELECT n.id::text, n.type, n.name, n.attributes, r.kind,
                   CASE WHEN r.from_id = %(id)s::uuid THEN 'out' ELSE 'in' END AS direction
              FROM platform.relationships r
              JOIN platform.entities n
                ON n.id = CASE WHEN r.from_id = %(id)s::uuid THEN r.to_id ELSE r.from_id END
             WHERE (r.from_id = %(id)s::uuid OR r.to_id = %(id)s::uuid)
               AND {VISIBLE.format(a="n")}           -- permission filter before the limit
             ORDER BY r.kind, n.type, n.name, n.id
             LIMIT {MAX_NEIGHBORS}""", params).fetchall()
    return {"status": "ok", "entity": _shape(row, entity_types),
            "neighbors": [{**_shape(n, entity_types), "relationship": n["kind"], "direction": n["direction"]}
                          for n in neighbors]}


def visible_links(conn, roles, limit: int = 50) -> list[dict]:
    """Relationships where the user may see both ends, for the client's page."""
    entity_types = _entity_types_in_tx(conn)
    params = {"roles": list(roles), "types": _visible_types(entity_types, roles), "limit": limit}
    return conn.execute(
        f"""SELECT a.id::text AS from_id, a.type AS from_type, a.name AS from_name, r.kind,
                   b.type AS to_type, b.name AS to_name
              FROM platform.relationships r
              JOIN platform.entities a ON a.id = r.from_id
              JOIN platform.entities b ON b.id = r.to_id
             WHERE {VISIBLE.format(a="a")} AND {VISIBLE.format(a="b")}
             ORDER BY a.name, a.id, r.kind, b.name
             LIMIT %(limit)s""", params).fetchall()


class GetEntityArgs(BaseModel, extra="forbid"):
    entity_id: str | None = Field(default=None, max_length=64)
    type: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def id_or_type_and_name(self) -> GetEntityArgs:
        if self.entity_id is None and not (self.type and self.name):
            raise ValueError("give entity_id, or type and name")
        if self.entity_id is not None and (self.type or self.name):
            raise ValueError("give entity_id, or type and name, not both")
        return self


get_entity_tool = register(Tool(
    "get_entity",
    "Look up one entity in this company's context graph (by id, or by type and exact name) "
    "with its related entities: the company a contact works at, the document it came from.",
    GetEntityArgs, get_entity,
    contract_args=lambda ctx: {"entity_id": ctx.other_tenant_document_id}))
