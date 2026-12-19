# 1. Postgres row-level security for tenant isolation

**Status:** accepted

## Context
Every client company must be isolated: data, context, agents, credentials. Isolation that lives
only in application code fails the first time someone writes a query without a `WHERE
tenant_id = ...`, and agent tooling multiplies the number of code paths that touch data.

## Decision
Shared tables with a `tenant_id` column, protected by Postgres RLS with `FORCE ROW LEVEL
SECURITY`. The runtime connects as `app_runtime`, which isn't the owner and has no
`BYPASSRLS`. Each transaction binds one tenant with `SET LOCAL app.tenant_id`, taken only from
a verified credential. If it isn't set, every table returns zero rows.

## Consequences
* Isolation holds even when application code is wrong. The tests prove it by disabling RLS.
* One schema serves many tenants, which keeps "add a client" to config only.
* Noisy-neighbor and data-residency needs may later push large clients to their own database
  or schema. The tenant-bound connection helper is the seam for that.
* Cross-tenant reads (admin scoreboard) use a separate owner connection, kept out of the data plane.
