# 2. Every tool call is decided by code, outside the model

**Status:** accepted

## Context
Prompts can be injected through any document an agent reads. Instructions in a prompt aren't
controls.

## Decision
The model only proposes a tool call. `policy.decide` approves or denies it using only the
verified run credential and the tenant's config: scope, roles, agent enablement and argument
schema. Arguments that try to set identity or tenant are always denied and flag the run.
Writes pass a deterministic validator before anything is stored.

## Consequences
* A fully compromised model can do at most what the user could do, inside one tenant.
* Policy is plain Python today. If rules grow or need to be authored outside engineering, swap
  in a policy language (Cedar or OPA) behind the same `decide()` call.
