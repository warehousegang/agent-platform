# FDE quickstart

You're a forward-deployed engineer starting with a new client. This is the path from a signed
client to a governed agent in production, and how to extend the platform when the client needs
something it doesn't have yet.

The platform's job is to make this the fastest way to do the work. If something here slows you
down, that's a platform bug: tell the platform team.

## 1. Create the client (5 minutes)

```bash
agentplatform client new acme-corp --name "Acme Corp" --fde <your id>
```

This writes `tenants/acme-corp.yaml` and a starter eval in `evals/tenants/acme-corp/`. Edit the
YAML with the client:

* **users and roles:** who can search, read, ingest and write. Start narrow; widen later.
* **agents:** which reusable agents are on, with which tools. You configure them, never fork them.
* **value:** the minutes saved per document, agreed with the client. It drives their scoreboard.
* **evals.users:** a `writer` and a read-only `reader` persona for the shared scenarios.

To let the client's email or webhook start runs, add this and declare the service user under `users:`
with a role that may ingest and one that may write. The token itself goes in the host's variables, 32
characters or more ([ADR 0016](adr/0016-ingest.md)).

```yaml
ingest:
  secret: INGEST_TOKEN_ACME     # the variable's name, never the token
  run_as: intake-bot
```

You can also add a client at `/fde/new-client`. It uses the same template, runs the checks and the eval gate, and only
then puts the client in use. Copy the config it shows you into `tenants/`, or later releases aren't tested against it
([ADR 0022](adr/0022-clients-and-documents-from-the-site.md)).

## 2. Check and sync

```bash
agentplatform client check acme-corp   # every problem comes with its fix
agentplatform client sync acme-corp    # refuses while there are errors
```

Warnings worth knowing:

* A real model with a token budget under 20,000. Live runs resend the whole conversation each
  step; 30,000 is a tested starting point.
* An experimental connector. Fine for a pilot; get it promoted before go-live.

## 3. Prove it before go-live

```bash
agentplatform client eval acme-corp            # offline model, fast
agentplatform client eval acme-corp --model claude-haiku-5-5 -k 5
```

The shared scenarios run for every client: basic intake, a poisoned document, tenant smuggling,
a hallucinated email, a read-only user, a runaway loop. Add the client's own cases to
`evals/tenants/acme-corp/`, using redacted real documents. A client goes live when its pass^k
rate meets `evals.pass_bar` with zero leaks. CI enforces the same gate on every change.

To change a client that's already live, test first and load second. `client eval` reads your edited YAML and never
loads it, so a config that fails is never in use ([ADR 0019](adr/0019-evals-dont-load.md)).

```bash
agentplatform client eval acme-corp    # the config in use stays as it was
agentplatform client sync acme-corp    # once the gate passes
```

## 4. Watch it

The FDE console (`/fde`) shows your clients only: the go-live checklist, config problems, eval
history and time to first value. It shows configuration and health, never client data. To look
at a client's runs and audit trails, use the client's own access, like any other user of theirs.

Time to first value runs from the client's first sync to its first completed governed run. In the
public demo the clients are seeded at startup, so it shows seconds; for a real client it's days.

## Extending the platform

When a client needs a system the platform can't reach yet:

```bash
agentplatform tool new erp_order_lookup --owner <you> --description "Look up an order in the ERP."
agentplatform tool new erp_order_update --owner <you> --writes
```

This scaffolds `agentplatform/connectors/<name>.py` as **experimental**. It loads automatically.
Rules the registry enforces, so a tool that breaks them can't load:

* Arguments forbid extra fields and never include tenant or user. Those come from the run
  credential.
* Query only through the `conn` you're given. It's bound to one client with row-level security.
  Never open another connection.
* A tool that writes needs a deterministic validator. The model proposes; your code decides.

You don't write security tests. `tests/test_tool_contracts.py` runs against every registered
tool and attacks it with another client's document id. If it leaks the canary, CI fails.

## From field pattern to platform primitive

`agentplatform catalog` (and `/fde/catalog`) lists every tool and agent, its status, its owner
and which clients use it. A connector starts experimental for one client. When a second client
needs it, or it has run cleanly in production, the platform team reviews it and promotes it to
stable. That's how work done in the field becomes something every client gets.
