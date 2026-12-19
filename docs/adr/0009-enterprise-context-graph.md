# 9. A permission-aware context graph per client

**Status:** accepted

## Context
Documents and contacts aren't enough for an agent to reason about a client: it needs to know
that a contact works at a company and came from a particular document. But a graph is also a
new way to leak. A neighbor list can reveal that a hidden entity exists (its id, its name, or
just "1 hidden neighbor"), and links invented by a model would be wrong in ways nobody sees.

## Decision
* Two tenant tables, `platform.entities` (type, name, attributes, `acl_roles`) and
  `platform.relationships` (from, to, kind), with the same FORCE row-level security as every
  other tenant table. Relationship foreign keys include `tenant_id`, because a plain foreign
  key check bypasses RLS and would accept another tenant's entity id.
* Entity types are declared per client in `tenants/*.yaml` under `entity_types`, each with the
  roles that may see it and the attribute keys it may carry. Config validation rejects unknown
  roles, bad names and empty ACLs.
* **Visibility:** an entity is visible only if the user's roles intersect both its row's
  `acl_roles` and its type's *current* `acl_roles`. Narrowing a type in YAML hides existing
  entities at once. `get_entity` applies the filter in SQL to the entity and to every neighbor
  before the limit, and returns the same `not_found` for missing, another tenant's and not
  allowed. Undeclared attributes are never returned. A user's view is identical to the view of
  a graph where the hidden entities never existed (`test_hidden_neighbors_leave_no_trace`).
* **Linking is code, not the model.** After `crm_upsert_contact` succeeds, the runtime calls
  `graph.after_write` in the same transaction. It links the contact to its company
  (`works_at`) and to its source document (`source_document`). It's validated like any write:
  the source document must be readable by the user and the company must appear in it.
  Otherwise nothing is written (the contact rolls back too) and the run goes to review. Reruns
  reuse entities by natural key (email, document id, normalized company name), so links are
  idempotent. A document entity's ACL is never wider than the document's own ACL.
* `get_entity` is a read tool in the registry, so the contract harness attacks it with another
  tenant's data automatically. It runs on its own read-only `context_lookup` agent, not on intake.
* `seed_demo` backfills links for contacts saved before the graph existed, on every startup.

## Consequences
* An FDE adds an entity type in YAML. A new kind of link, or a new contact connector, needs one
  entry in `graph.LINKERS`, so linking stays one deterministic code path.
* Contacts are linked with their type's ACL, not their source document's. A contact taken from
  a restricted document is visible to anyone the `contact` type allows. Narrow that type if it matters.
* Widening a type in YAML doesn't widen rows that already exist with a narrower `acl_roles`.
  This is fail-closed, on purpose.
* Not built: **events** (time-stamped facts such as "application received"). The audit log
  already records each link as part of the contact write's tool call. A separate event table
  is the next step if agents need to reason over history. There is no graph traversal past
  one hop, and no search across entities yet.
