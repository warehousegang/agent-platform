# 16. An email or webhook starts a run, limited to the document it brought

**Status:** accepted

## Context
The demo button was the only trigger. A real client has forms arriving by email. That means a machine
calling us, content a stranger wrote, and senders that deliver the same message twice. It also exposed a
gap: a run found its documents by text search, so a run for one new form processed every form that matched.

## Decision
* **One address per client:** `POST /v1/ingest/<client id>`, as JSON or a raw email, with the client's own
  token. The config names the host variable that holds the token (`INGEST_TOKEN_...`), and two clients can't
  name the same one. Unset or under 32 characters means closed. Every refusal reads the same.
* **It acts as a declared service user** (`ingest.run_as`), with that user's roles and nothing more. The
  token can't read anything back or call another route.
* **The message is data.** It's stored as a document. The agent's task is a fixed sentence, so a sender
  never writes instructions into it. Policy, validated writes and budgets apply as they do to any run.
* **The run sees one document.** The run credential lists the documents it covers, and the tool worker sets
  that list on its transaction. A restrictive row-level policy hides every other document, so a tool that
  forgets to filter is limited too. It only narrows: tenancy and roles still apply. The demo button and
  `POST /v1/runs` (`document_ids`) can use the same limit.
* **Once per message.** The message id is unique per client. A repeat gets the first answer. The same id
  with different content is refused. If a run fails, the sender is asked to send again, up to three attempts,
  using the document already stored.
* **Limits:** 1 MB a request, 50,000 characters, and an hourly count per client (`max_per_hour`).
* **Closed on the public demo.** `DEMO_MODE` refuses it whatever is configured.

## Consequences
* The run happens inside the request, so a sender waits for it (up to the client's wall-clock budget).
  A queue with its own workers is a separate step.
* An attempt that dies mid-run is taken over after five minutes. If it died after saving a contact, the
  retry saves the same contact again, which updates it instead of adding a second one.
* Only the plain-text part of an email is read. Attachments are counted in the answer and ignored, and an
  email with only HTML is refused.
* The `From` address proves nothing. The token identifies the client's mail system, not the sender.
* The document limit covers documents. An agent that also has `get_entity` still sees the context graph its
  roles allow.
* Tested with requests in the documented shapes, not with a real email provider. Most providers post their
  own format, so one needs a small adapter or a forwarding rule that sends one of these two.
