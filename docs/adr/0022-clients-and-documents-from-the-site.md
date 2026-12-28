# 22. Clients are added, and documents are uploaded and tracked, from the site

**Status:** accepted

## Context
A client could only be added with a file and the command line. A document could only arrive through the API or as
an email. And no page answered the first question a client's staff ask: where is my document?

## Decision
**Adding a client**
* **An engineer fills in a form in the FDE console.** The values go into the same template the command line uses,
  so there is one kind of client. The engineer is assigned to it.
* **Nothing is in use until it has passed.** The config checks run, then the eval suite in throwaway sandboxes with
  the offline model. Only a config that passes the gate is stored (ADR 0019).
* **It can only add.** An ID that exists is refused, including when two people send the same one at once. Changing
  a client still goes through its file, a review and the release gate.
* **Who added it is in the client's audit log**, written in the same transaction.

**Documents**
* **Staff upload a file or paste text, and pick who may read it.** They need a role under `ingest_documents`, and
  must include a role of their own, because the agent acts as them and sees only what they may.
* **An upload is claimed like an incoming message** (ADR 0016), keyed by its content. Sent twice, it's one document
  and one run. A failed attempt can be tried again, three times at most.
* **A document's state isn't stored.** It's worked out from its newest run when the page is drawn: waiting, in
  progress, needs review, done, or didn't finish. A second copy of the truth could disagree with the log.
* **Two existing rules decide what's shown.** A document is listed only for someone with a role on it, and one they
  may not read looks the same as one that doesn't exist. What a run did with it follows the run trail's rule.

The public demo shows the list and both forms, and refuses every write.

## Consequences
* **A client added from the console isn't in the repo**, so CI's eval gate doesn't test later releases against it
  until its file is added to `tenants/`. The console shows the config to copy. This needs a better answer before
  many clients are added this way.
* The gate runs inside the request, with one trial per scenario and the offline model. It takes a few seconds here.
  It says nothing about how a real model does with this client.
* The agent also runs inside the request, so the person waits. A queue is the next step.
* Only plain text and saved emails could be read at first. [ADR 0033](0033-pdf-and-word-files.md) added PDF and Word.
* A new client's staff can't sign in with a password or a link. They need their identity provider in the config
  (ADR 0010), which the form doesn't ask for yet, or a token from the command line. An engineer can't sign in for
  them, because that would show the engineer the client's data.
* The list reads one client's whole log of document reads each time. That's fast for thousands of documents and
  would need a stored link for hundreds of thousands.
* The command line's template had no context graph, so a new client failed the shared suite with an error. It has
  one now.
