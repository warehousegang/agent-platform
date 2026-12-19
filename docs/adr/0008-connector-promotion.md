# 8. Connector promotion: a checklist the code enforces, on an append-only record

**Status:** accepted

## Context
ADR 0006 says connectors start `experimental` with an owner, and the platform team promotes the
proven ones to `stable`. Until now "promotion" was editing `status="stable"` in a Python file: no
checks, no reviewer, no record of who decided or when. The first real connector
(`crm_sandbox_upsert`, HubSpot) makes that gap concrete, because a stable connector is one every
client may turn on.

## Decision
`agentplatform tool promote <name> --reviewer <id>` runs the checklist. Every item must pass or
nothing is promoted:

| Check | What passes |
|---|---|
| Contract tests pass | `tests/test_tool_contracts.py -k <name>` is run fresh in a scratch database (`AGENTPLATFORM_PROMOTE_DB`, default `agentplatform_promote`) and at least the schema-rule and cross-tenant attack tests pass. "No tests ran" fails. |
| Used by a live client, no leaks in its latest evals | At least one client that enables the tool is live (every go-live checklist item done). Every client that enables it has a latest eval with zero leaks, run after its current config, so the eval actually exercised the tool. One leaky client blocks promotion even if another is clean. |
| README section in the module docstring | A `README` heading in the connector's module docstring with at least three lines (setup, credentials, failure behavior) and no `TODO`. That docstring is the connector's documentation; there is no other file to drift. |
| Owner is not the reviewer | `--reviewer` is given, isn't `platform`, and differs from the tool's `owner` (case-insensitive). |

**The record is the source of truth, not the code.** Every review, passed or refused, is a row in
`platform.tool_promotions`: tool, owner, reviewer, each check's result and detail, the SHA-256 of
the module as reviewed, and the time. The table is append-only (a trigger rejects UPDATE, DELETE
and TRUNCATE, even for the schema owner), has row-level security with only the control-plane
policy, and grants nothing to `app_runtime`. A database CHECK repeats the owner-is-not-reviewer
rule, so even a hand-written insert can't record a self-review as a promotion.

A tool's effective status is `stable` once a `promoted` row exists. The registry refuses to load a
non-platform tool that declares `status="stable"` in code, so editing a string can't promote
anything. The FDE catalog (`/fde/catalog`, and `agentplatform catalog` when a database is
configured) shows the effective status, who promoted it and when, and the full review history.
Config checks stop warning that a promoted connector is experimental.

## Consequences
* A promotion can be audited after the fact: who reviewed it, what each check said, and which
  exact code was reviewed.
* Promotion needs a Postgres the reviewer can reach for the scratch contract run, plus the
  control-plane database whose clients and evals are being judged (production, for a real
  promotion). That's deliberate: "proven at a client" is a fact about production, not a laptop.
* Not built: demotion (an append-only `demoted` row would fit the same table), flagging a stable
  connector whose code changed after review (the hash is stored for this), and a verified identity
  for `--reviewer`. Today the reviewer is whoever runs the command; tie it to a signed-in platform
  identity once per-client sign-in (OIDC) lands. A `platform` owner plus `stable` in code still
  bypasses review, so built-in tools should stay behind code review (CODEOWNERS).
