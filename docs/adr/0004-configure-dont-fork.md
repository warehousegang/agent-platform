# 4. Clients are configured, never forked

**Status:** accepted

## Context
Forward-deployed engineers will adopt the platform only if it's the fastest way to stand up a
client. Copying an agent per client turns every fix into N fixes.

## Decision
One implementation of each agent and connector. Everything client-specific is in
`tenants/<client>.yaml`: users and roles, which agents and tools are enabled, extra
instructions, model, budgets and the value metric for the scoreboard.

## Consequences
* A new client is one file plus a sync (`test_new_tenant_is_configuration_only`).
* When a client needs real custom logic, it becomes a new reusable tool or connector, not a
  branch of an existing one.
