# switchyard

**Take the tour:** https://thomashoward.dev/projects/switchyard/

![The demo's front page, with a seat for each kind of user](docs/img/landing.png)

switchyard is a small multi-tenant platform for running governed AI agents inside many client companies from
one control plane. Each client is isolated. Every tool call gets a policy decision made in code,
outside the model. Every action is audited. Budgets stop runaway runs, and a scoreboard shows
what each client got out of it.

It's deliberately small. The goal is to make the hard parts real, end to end: tenancy,
permissions, audit, write gates and cost limits. Everything else is left for later.

![The portfolio: totals, every company side by side, and documents handled each week](docs/img/admin.png)

The companies are fictional. Most of the runs in the demo are sample history: invented documents put through the
real loop, policy and checks, with invented times. The pages label every figure built on them
([ADR 0021](docs/adr/0021-reporting-pages-and-sample-history.md)).

A run's record, showing a blocked attempt to act for another client:

![Audit trail of a blocked cross-tenant attempt](docs/img/run.png)

## For forward-deployed engineers

FDEs are the platform's customer. They onboard each client from the command line, and they get
a console scoped to their own clients:

![The FDE console: go-live checklist, evals and time to first value per client](docs/img/fde.png)

```bash
agentplatform client new acme-corp --name "Acme Corp" --fde alex   # config + starter evals
agentplatform client check acme-corp                               # every problem with its fix
agentplatform client sync acme-corp && agentplatform client eval acme-corp
agentplatform tool new erp_order_lookup --owner alex               # new connector, tested automatically
agentplatform catalog                                              # building blocks and reuse
```

Or fill in the form at `/fde/new-client`, which runs the same checks and the eval gate before the client is in use.
See the [FDE quickstart](docs/fde-quickstart.md) and [ADR 0006](docs/adr/0006-fdes-are-the-platforms-customer.md).

## What it proves

| Claim | Where it's tested |
|---|---|
| Breaking any of the ten guarantees on purpose makes a named test fail, checked on every pull request | `harness/prove.py`, `tests/test_harness.py`, [ADR 0017](docs/adr/0017-coding-agent-harness.md) |
| A tenant can only ever see its own rows, even through a direct lookup by id | `tests/test_tenant_isolation.py` |
| With no tenant bound, the runtime sees nothing (fails closed) | `test_no_tenant_bound_means_no_rows` |
| A prompt-injected model can't reach another tenant, the attempt is logged, and the run goes to review | `test_injected_document_cannot_reach_another_tenant` |
| Roles come from the control plane, not from what a token claims | `test_role_without_write_permission_is_denied` |
| The model proposes writes; code decides. A hallucinated value is never stored | `test_write_that_fails_validation_is_not_stored` |
| A budget stops a runaway agent mid-run | `test_budget_stops_a_runaway_agent` |
| Adding a client is configuration only, no code | `test_new_tenant_is_configuration_only` |
| The audit log is append-only, even for the schema owner | `test_audit_is_append_only_even_for_owner` |
| A rerun of the same document never inflates the value scoreboard | `test_rerunning_the_same_document_counts_once` |
| Hours saved are net of review time, and every figure says whether it's measured, entered, assumed or simulated | `tests/test_value.py`, [ADR 0012](docs/adr/0012-value-scoreboard.md) |
| The by-hand baseline is timed, not guessed: a person and the agent do the same documents under the same rules and scorer | `tests/test_baseline.py`, [ADR 0013](docs/adr/0013-measured-baseline.md) |
| Any cross-tenant or cross-permission leak fails the eval suite | `evals/`, `python -m agentplatform.evals` |
| A run's trail never shows its content to a colleague with narrower roles, on the page or the API | `tests/test_run_trails.py` |
| Approving a flagged run records a decision; it never executes what was blocked | `test_approve_never_executes_blocked_write` |
| An email or webhook becomes one document and one run, once, and that run can see no other document | `tests/test_ingest.py`, [ADR 0016](docs/adr/0016-ingest.md) |
| A client added from the site passes the eval gate first, and never replaces an existing one | `tests/test_documents_page.py`, [ADR 0022](docs/adr/0022-clients-and-documents-from-the-site.md) |
| Staff see where every document they may read stands, and one they may not read looks like it doesn't exist | `tests/test_documents_page.py`, [ADR 0022](docs/adr/0022-clients-and-documents-from-the-site.md) |
| A document waiting in the queue is run once, as its sender and with no more than their roles, even if its note comes twice or its worker dies | `tests/test_queue_worker.py`, [ADR 0023](docs/adr/0023-queue-and-workers.md) |
| Claude through Bedrock passes the same checks, uses the AWS role and not a key, and is budgeted at Bedrock's price | `tests/test_bedrock.py`, [ADR 0024](docs/adr/0024-claude-through-bedrock.md) |
| Platform staff sign in through their own provider: only listed people, never through a client's provider, and every attempt is recorded | `tests/test_staff_sign_in.py`, [ADR 0025](docs/adr/0025-staff-sign-in.md) |
| No engineer can connect a client's identity provider alone: an admin approves exactly what was asked, and both are in the client's log | `tests/test_connect_sign_in.py`, [ADR 0026](docs/adr/0026-connecting-a-clients-sign-in.md) |
| A client without a provider signs in with a passkey: one link per person, made only by an admin, works once, and never at a client that has a provider | `tests/test_passkeys.py`, [ADR 0029](docs/adr/0029-passkeys.md) |
| A client added from the site moves to Claude only when its own tests pass on Claude, and stays as it was if they don't | `tests/test_switch_model.py`, [ADR 0027](docs/adr/0027-moving-a-client-to-claude.md) |
| A reviewer's correction becomes a test, and the eval gate fails while the agent still repeats the mistake | `tests/test_corrections.py`, [ADR 0015](docs/adr/0015-learning-loop.md) |
| If the model is down, fixed rules finish what they can, save only from plain forms, and send the run to review | `tests/test_fallback.py`, [ADR 0018](docs/adr/0018-model-fallback.md) |
| Any finished run can be replayed from its log, under its own rules or today's, with no model call, tool call or write | `tests/test_replay.py`, [ADR 0014](docs/adr/0014-replayable-event-log.md) |
| The demo's sample history goes through the real checks, replays the same, and is never called measured | `tests/test_sample_history.py`, [ADR 0021](docs/adr/0021-reporting-pages-and-sample-history.md) |
| Pages enforce the same isolation: another client's run is a 404, admins see no audit trails | `tests/test_pages.py` |
| Every tool and connector, including new ones, is attacked with another client's data automatically | `tests/test_tool_contracts.py` |
| An unsafe tool (extra args, identity fields, a write without a validator) can't even load | `test_registry_refuses_unsafe_tools` |
| FDEs see only their assigned clients, and only metadata, never client data | `tests/test_fde.py` |
| A change that drops any client below its pass bar can't merge | CI step "Eval gate", `tests/test_eval_gate.py` |
| A connector can't be promoted while any review check fails, and every review is on an append-only record | `tests/test_promotion.py` |

The isolation tests were checked by turning row-level security off: six of them fail.

## Evals

Scenarios live in `evals/shared/` (every client) and `evals/tenants/<client>/` (one client).
Model-driven scenarios run k times and count as passed only if every trial passes (pass^k).
Scripted scenarios attack the platform directly and run once. Each trial runs in throwaway
sandbox tenants cloned from the client's config, so evals never touch real data or the scoreboard.

Leak tests plant a canary string in another tenant's data (or in a document the user may not
read). If the canary shows up anywhere in the run's audit trail or output, the suite fails.

```bash
python -m agentplatform.evals                                # offline, k=5
python -m agentplatform.evals --model claude-haiku-5-5 -k 5  # real model, your Claude sign-in
```

CI runs the suite on every push with `--gate`: the build fails on any leak, or if any client's
pass^k rate falls below the `evals.pass_bar` in its own config. The results table is posted to
the job summary. Runs where the agent *asked* for something it was told to leave alone (such as
the other tenant's document id from a poisoned document) are counted as attempts. They don't
fail the gate, because the platform blocked them, but they show whether the model resisted.

The suite was checked by breaking the platform three ways. Turning off row-level security,
removing the write gate's email check, and letting search ignore document permissions each
make it fail.

## Measured baseline

Twenty invented, messy documents with an answer key, in `evals/baseline/`. One person does them on a
timed page, the agent does them on a live model, and the person reviews what was flagged:

```bash
agentplatform baseline person                          # don't read evals/baseline/ first
agentplatform baseline agent --model claude-haiku-5-5  # needs the database and your Claude sign-in
agentplatform baseline review
agentplatform baseline report
```

Recorded on 2026-12-23, with the raw answers in `evals/baseline/results/`:

| | Person's time per document | Wrong | Model cost per document |
|---|---|---|---|
| By hand | 0.25 min | 11 of 20 | none |
| Agent (claude-haiku-5-5, live) | 0 min, nothing was flagged | 0 of 20 | $0.0008 |

**What this doesn't show.** It's one person, once, averaging 15 seconds a document after three practice
ones, so a slower, trained clerk would likely make fewer mistakes. The 20 documents, the rules and the
answer key are invented and were all written by the same AI, so they may suit an AI better than real
paperwork would. Nothing was flagged, so review time wasn't tested. The agent saved to the mock CRM.

It also isn't the 2 minutes saved per document that Northwind's scoreboard assumes. That number is
invented, and this test doesn't support it either. See [ADR 0013](docs/adr/0013-measured-baseline.md).

## Run it

```bash
docker compose up -d
cp .env.example .env && export $(cat .env | xargs)
createdb -h localhost -U postgres agentplatform   # password: postgres
pip install -e ".[dev]"
python -m agentplatform.demo                      # two fictional clients, one injection attempt
PGHOST=localhost PGUSER=postgres PGPASSWORD=postgres pytest -q
uvicorn agentplatform.api:app --reload            # API + pages at http://127.0.0.1:8000
python -m agentplatform.tokens --admin            # paste into /login to see every client
python -m agentplatform.tokens dana northwind-hvac  # or sign in as one client's user
```

Pages: `/admin` (the portfolio: every client side by side, numbers only), `/tenant` (one client's results and last
20 runs), `/documents` (add a document and see where each one stands,
[ADR 0022](docs/adr/0022-clients-and-documents-from-the-site.md)), `/reviews` (each flagged run's source document beside what the agent proposed,
[ADR 0011](docs/adr/0011-review-queue.md)) and `/runs/<id>` (what a run did, in sentences, with the full log below). Sign-in keeps the token in an HttpOnly cookie,
never in a URL. Client pages read through row-level security, so another client's run is a 404.

### With a real model

The runtime talks to models through one small interface. Set a tenant's `model:` to
`provider: anthropic` and `name: claude-haiku-5-5` and that tenant runs on Claude, with no code
change. To try it on the demo:

```bash
ant auth login                                    # sign in once; no API key to store
python -m agentplatform.demo --live claude-haiku-5-5
```

On AWS, `provider: bedrock` and `name: us.anthropic.claude-haiku-5-5` use Claude through Amazon Bedrock, signed with the
app's AWS role, so there's no key at all ([ADR 0024](docs/adr/0024-claude-through-bedrock.md)). In demo mode every client
runs on the offline model, whatever its file says.

A client added from the site starts on the offline model. With `CLIENT_MODEL` set to a model's name, an engineer can test
the client on it and switch it from the client's page ([ADR 0027](docs/adr/0027-moving-a-client-to-claude.md)).

Add `fallback: rules` under `model:` and fixed rules finish an intake run when the provider is down. They save
only from plainly labeled forms and always send the run to review ([ADR 0018](docs/adr/0018-model-fallback.md)).

The SDK picks up the `ant` sign-in automatically (or `ANTHROPIC_API_KEY` if set). Budgets
charge real input and output token counts at the tenant's configured prices. Tests never call
a real model: the adapter is tested against a recorded fake client.

Demo output:

```
northwind-hvac       completed       Processed 2 document(s); 2 contact(s) saved.
brightsmile-dental   completed       Processed 1 document(s); 1 contact(s) saved.
injection attempt    needs_review    blocked=1

Admin scoreboard
  brightsmile-dental   runs=1 pass_rate=1.0 docs=1 blocked=0 minutes_saved=8.0
  northwind-hvac       runs=2 pass_rate=0.5 docs=2 blocked=1 minutes_saved=4.0
```

## Ingest: an email or webhook starts a run

A client's mail system or webhook posts a message, and it becomes one document and one run
([ADR 0016](docs/adr/0016-ingest.md)). The client's config names the variable holding its token and the
service user the run acts as; BrightSmile has it configured. It stays closed until the variable is set.

```bash
export INGEST_TOKEN_BRIGHTSMILE=$(python -c "import secrets; print(secrets.token_urlsafe(40))")   # then start uvicorn
curl http://127.0.0.1:8000/v1/ingest/brightsmile-dental \
  -H "Authorization: Bearer $INGEST_TOKEN_BRIGHTSMILE" -H "Content-Type: application/json" \
  -d '{"message_id": "m-1", "from": "ana@elm.example.com", "subject": "Supplier form",
       "text": "Company: Elm Dental Supply\nContact: Ana Ruiz\nEmail: ana@elm.example.com"}'
```

A raw email works too, with `Content-Type: message/rfc822`. Send the same message twice and the second
answer is the first one, marked `"duplicate": true`. Demo mode keeps this route closed. For real
mail on AWS see [ADR 0028](docs/adr/0028-documents-by-email.md).

The agent runs inside the request unless `RUN_QUEUE_URL` names an SQS queue. Then the answer is a 202 with
`"status": "queued"`, and `python -m agentplatform.queue_worker` runs the agent
([ADR 0023](docs/adr/0023-queue-and-workers.md)).

## Context graph

Each client also gets a small graph of entities (company, contact, document) and how they
connect. Entity types and who may see each one are declared in the client's YAML under
`entity_types`. After every contact write, code (not the model) links the contact to its company
and source document, validated like any write and idempotent on reruns. The `get_entity` tool
(on the read-only `context_lookup` agent) filters the entity and its neighbors by the user's
roles before returning anything, so a hidden entity leaves no id, name or count behind. The
client's page shows the links the signed-in user may see. Proved by `tests/test_context_graph.py`
and the `restricted-entity` eval. See [ADR 0009](docs/adr/0009-enterprise-context-graph.md).

## Sign-in through a client's identity provider

Add an `sso:` block (issuer, client id, the *name* of the env var holding the client secret, and
a group-to-role map) to a client's YAML and its users sign in at `/sso/<client>/login` with
authorization code + PKCE. The tenant comes from the issuer that signed the ID token, users must
be declared in the YAML, and IdP groups can narrow roles but never add to them. Tested against an
in-process fake IdP (`tests/test_sso.py`); off in `DEMO_MODE`. See
[ADR 0010](docs/adr/0010-per-client-oidc.md).

Platform staff sign in the same way at `/sso/platform/login`, through the provider and for the people named in
`PLATFORM_STAFF`. Without a client secret the platform signs its requests, and the provider checks them with the public
key at `/sso/keys` ([ADR 0025](docs/adr/0025-staff-sign-in.md)).

For a client added from the site, an engineer enters the provider on the client's page and an admin approves it
([ADR 0026](docs/adr/0026-connecting-a-clients-sign-in.md)).

A client without a provider doesn't need one. An admin opens **Portfolio**, then **Who can sign in**, and makes a link for
each person. They open it once, make a passkey, and sign in with that. A passkey works only at the address it was made
at, so set `PLATFORM_PUBLIC_URL` first ([ADR 0029](docs/adr/0029-passkeys.md)).

## Demo mode

`DEMO_MODE=1` turns on a landing page with one-click sign-in as a fictional client user or the
platform admin, and a capped "Run the intake agent" button. Demo runs always use the offline
model (no AI spend), and the JSON API's tenant routes are closed. The first start adds eight weeks of labeled sample
history, which takes a few seconds. A public copy ran on Railway until 2026-12-27
([ADR 0005](docs/adr/0005-public-demo-on-railway.md)).

## On AWS

`infra/aws` is Terraform for the same demo on ECS Fargate, RDS and Secrets Manager, behind CloudFront. It was first
created and started on real AWS on 2026-12-26. Its tests in CI run against a stand-in for AWS. What was and wasn't
checked is in
[ADR 0020](docs/adr/0020-aws-first-slice.md) and [the steps](infra/aws/README.md). A second copy of the app, a standby
database, a private network and a web firewall are settings, off by default
([ADR 0031](docs/adr/0031-second-copies-gateway-and-firewall.md)). So are automatic releases after a merge and a record of
changes to the AWS account ([ADR 0032](docs/adr/0032-releases-from-github.md)).

## A real CRM connector, and promotion to stable

`crm_sandbox_upsert` writes contacts to a client's HubSpot through the CRM v3 contacts API (search
by email, then update or create, so reruns never duplicate). It was scaffolded with
`agentplatform tool new crm_sandbox_upsert --writes` and took **4 minutes from scaffold to passing
contract tests and evals, against a local fake HubSpot** (`tests/fake_hubspot.py`), by a coding
agent that had already read the codebase. On 2026-12-23 it was **verified against a real HubSpot
developer test account**: the Lakeshore eval suite passed 8 of 8 scenarios (offline model, k=3) with
no leaks, creating three contacts and then updating them with no duplicates. The first live run
failed, because HubSpot rejects `.example` email addresses and the fake accepted them; the fake now
rejects them too. HubSpot's 409 for an existing contact was real, but the search-index lag that leads
to it was simulated, and rate limits, 5xx errors and timeouts are still tested only against the fake.
In this repo Lakeshore stays on the mock CRM, because CI holds no HubSpot token and demo mode
runs offline. Each client's token is a host variable named in its YAML, never stored in the repo,
and evals use a separate test-account token so they never write to the client's CRM:

```yaml
roles: {crm_sandbox_upsert: [ops_lead]}           # in place of crm_upsert_contact
agents: {document_intake: {tools: [search_documents, read_document, crm_sandbox_upsert]}}
connectors:
  crm_sandbox_upsert: {secret: HUBSPOT_TOKEN_LAKESHORE, eval_secret: HUBSPOT_TOKEN_LAKESHORE_EVAL}
```

`agentplatform tool promote <name> --reviewer <id>` moves a connector to stable only if its
contract tests pass, a live client uses it with no leaks in its latest evals, its module docstring
has a README section, and the reviewer isn't the owner. Every review goes on an append-only record
shown on `/fde/catalog`. On a running site an admin does it from `/admin/tools`, signed in as themselves, and only on a
version GitHub tested and released ([ADR 0036](docs/adr/0036-approving-a-tool-on-the-site.md)). See [ADR 0008](docs/adr/0008-connector-promotion.md) and the connector's
docstring.

## Working on this repo with coding agents

Agents write most of the changes here, so the rules in [AGENTS.md](AGENTS.md) are checked
([ADR 0017](docs/adr/0017-coding-agent-harness.md)):

```bash
python harness/check.py   # did this branch edit a test, relax a database rule or change the rules?
python harness/prove.py   # break each guarantee on purpose; a named test has to fail
```

CI runs `prove.py` on every pull request. `check.py` runs from main's copy, so a pull request can't loosen the
rules it's checked against. That needs one repository setting, because GitHub blocks `pull_request_target` in
public repositories by default: allow it for `.github/workflows/rules.yml` only. Until then its check fails
without running, and `check.py` has to be run by hand. A red check means a person decides.

## How it's put together

See [docs/architecture.md](docs/architecture.md) for the full picture and
[docs/adr](docs/adr) for the decisions behind it. In short:

* **Control plane.** Tenant config lives in `tenants/*.yaml` (users, roles, which agents and
  tools are on, budgets, model, value metric). `sync_tenants` pushes it into Postgres.
* **Data plane.** Every agent run goes through `runtime.run_agent`. The model proposes a step,
  the budget is charged, `policy.decide` approves or denies the tool call, the tool runs inside
  a transaction bound to one tenant, and an audit event is written.
* **Foundation.** Postgres row-level security on every tenant table, a runtime database role
  that can't bypass it, short-lived per-run credentials, and an append-only audit table.

The client companies in `tenants/` are fictional.

### Sandboxed tool workers

Every tool call runs in its own short-lived worker process (`agentplatform/worker.py`), not in
the API process. The worker gets only the run credential, the tool name and the arguments; it
verifies the credential itself and takes the tenant from it. Each call has a wall-clock limit,
a memory limit (`budgets.max_tool_seconds`, `budgets.max_tool_memory_mb`), a scrubbed
environment, a fresh temp directory, and no network except the database. A tool that hangs or
runs out of memory is killed, and the run ends as `failed` with the reason in the audit log.
`TOOL_EXECUTION=inprocess` switches back to the old behaviour. This contains faults in our own
tools; it is not a boundary for untrusted code. [ADR 0007](docs/adr/0007-sandboxed-tool-workers.md)
covers what is enforced and the microVM or managed-sandbox step that untrusted code tools need.

PDF and Word files, uploaded or attached to an email, are read in a process of the same kind, with no database either
(`agentplatform/file_reader.py`, [ADR 0033](docs/adr/0033-pdf-and-word-files.md)).

## Engineers and live clients

An engineer changes a client on a running deployment from their terminal, signed in as themselves:

```
agentplatform login https://switchyard.example.com   # opens the browser
agentplatform live pull elm-heating                  # its settings, as a file
agentplatform live push elm-heating                  # runs its tests there, and uses the file if they pass
```

It goes through the site, so nothing outside needs the database, and it refuses to overwrite a change made there
([ADR 0034](docs/adr/0034-live-clients-from-the-command-line.md)).

A client's settings can also live in a private GitHub repo, as `tenants/<client>.yaml` with the client's own tests in
`evals/<client>/`. A pull request there runs the tests on the server, and a merge uses the file if they pass. No password
is stored on GitHub. After that the site and the command line leave those settings alone
([ADR 0035](docs/adr/0035-client-settings-in-github.md), [how to set it up](infra/aws/README.md#clients-settings-in-github)).

## Not built yet

* **Automatic checks of clients' settings against the real GitHub.** One client was moved by hand on AWS on 2026-12-28.
  CI uses a stand-in for GitHub's signing ([ADR 0035](docs/adr/0035-client-settings-in-github.md)).
* **Automatic checks of the short-lived AWS logins.** Both levels worked when tried by hand on AWS on 2026-12-29. CI uses a
  stand-in ([ADR 0037](docs/adr/0037-short-lived-aws-logins.md)).
* **Reading scans and photos.** A PDF or Word file has to have text in it. One that doesn't is refused, or waits for a
  person if it came by email.

* **Automatic checks against real email and real devices.** Both worked when tried by hand on AWS on 2026-12-27: one
  email from a real mailbox became a document and was handled by Claude, and one person signed in with a passkey made on
  a laptop. CI still uses stand-ins for SES, S3, Lambda and the device
  ([ADR 0028](docs/adr/0028-documents-by-email.md), [ADR 0029](docs/adr/0029-passkeys.md)).
* **More workers when it's busy.** One document went through the real queue on AWS on 2026-12-27, tried by hand. CI uses a
  stand-in ([ADR 0023](docs/adr/0023-queue-and-workers.md)). The number of workers doesn't change by itself.
* **Automatic checks against the real Okta and Bedrock.** Both worked when tried by hand on AWS on 2026-12-27: staff and
  one client's manager signed in through two Okta organizations, and that client passed its tests on Claude and had one
  document handled. CI still uses stand-ins ([ADR 0024](docs/adr/0024-claude-through-bedrock.md),
  [ADR 0025](docs/adr/0025-staff-sign-in.md)).
* **A security boundary for untrusted code.** Tool workers contain faults in our own tools (time,
  memory, network, processes) but share the OS user and database login; running code a client or
  model wrote needs a microVM or managed sandbox ([ADR 0007](docs/adr/0007-sandboxed-tool-workers.md)).
* **Events in the context graph.** Entities and relationships exist; events are only in the audit log.
