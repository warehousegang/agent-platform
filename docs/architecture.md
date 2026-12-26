# Architecture

## Planes

![The whole architecture. An engineer sets up each client's config, which passes the eval gate into Postgres, and connectors go through a tool registry. The API and pages check who's asking and sign a five-minute pass for the run. In the agent loop, the model proposes, the budget is charged, policy decides and a sandboxed worker runs the tool, then the loop repeats. Claude, the client's sign-in, email and CRM sit outside. The Postgres database holds client data and an append-only audit log of every step, which people use to correct, review, replay and score the work.](img/architecture.svg)

* The **control plane** holds the rules. It changes rarely and isn't on the request path.
* The **data plane** enforces them on every step. It reads its tenant's config through
  row-level security, so a run can't even see another tenant's config.
* The **model** is Claude or an offline stand-in, set per client. A client can also turn on fixed rules that
  take over when the model is down; that's off by default (ADR 0018).

## Request path for one tool call

1. The model returns a `ToolCall(name, args)`. It never sees or picks the tenant or the user.
2. The runtime charges tokens and cost and stops the run if a budget is exceeded.
3. The run credential (JWT, five-minute TTL, scoped to tenant, user, run and tool list) is
   verified again.
4. `policy.decide` checks: credential not expired, tool known, tool in the run's scope, tool
   enabled for this agent in this tenant, the user's roles allow it, arguments don't try to set
   identity or tenant, and arguments match the tool's schema. Denials that look like
   manipulation send the run to human review.
5. The tool runs in a fresh sandboxed worker process (time and memory limits, no network but
   the database and the hosts a connector declares; ADR 0007), which verifies the credential itself and opens
   `tenant_tx(credential.tenant_id)`. The database rejects anything outside that tenant.
6. Writes pass a deterministic validator first (for example, the email must appear in the
   source document). If validation fails, nothing is written and the run is flagged.
7. An audit event records user, agent, tool, decision, reason, input, result, tokens and cost.
   It also records what was known and proposed, so the run can be replayed (ADR 0014).

## Defense in depth for tenancy

| Layer | Stops |
|---|---|
| Policy engine | The model choosing a tenant or user through arguments |
| Run credential | Tools trusting anything but a signed, scoped, short-lived grant |
| Row-level security (FORCE) | Any query, from any code path, touching another tenant's rows |
| Document limit (restrictive RLS) | A run started for one document reading any other (ADR 0016) |
| `app_runtime` role | The runtime bypassing RLS or editing the audit log |
| Audit trigger | Anyone, including the owner, rewriting history |

Retrieval applies the user's document permissions in the `WHERE` clause, before ranking, so a
document the user can't read never takes a result slot, and its existence isn't revealed.
`read_document` returns the same `not_found` for "doesn't exist", "another tenant's" and "not
allowed".

## Who can read a run's trail

A run acts with one user's roles, so its trail can hold text that only those roles may read. Each run
records the roles it used (`runs.roles`). The run page and `GET /v1/runs/<id>/audit` both load it
through `trails.load_trail`, which shows inputs, results and reasons only to a viewer whose current
roles cover all of them. Other users of the same client see the run's status and each decision.
Runs from before this column existed were given their user's declared roles at the upgrade; if that
user was gone, the content stays hidden from everyone.

## Status values

`completed` · `needs_review` (a write failed validation, or the agent tried to set tenant or
identity; a person decides it on `/reviews`, which records the decision and leaves the status as
it is, ADR 0011) · `stopped_budget` (step, token, cost or wall-clock limit) · `failed`.
