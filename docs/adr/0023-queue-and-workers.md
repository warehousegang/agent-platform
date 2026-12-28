# 23. Agents run in their own worker, fed by a queue

**Status:** accepted

## Context
The agent ran inside the request that brought the document (ADR 0016, ADR 0022). Whoever sent it waited for the
whole run, a burst from one client took the site's capacity from everyone, and a restart lost whatever was running.

## Decision
* **Store first, then queue.** An upload or an email is saved, a note goes on an SQS queue, and the caller gets an
  answer at once: a 202 for an email, the document's page for a person. A worker, `python -m agentplatform.queue_worker`,
  takes the note and runs the agent.
* **Only where there's a queue.** Without `RUN_QUEUE_URL` everything works as before. The public demo doesn't set it.
* **The note holds nothing but a pointer:** the client's id and a row number, signed with the platform's secret. The
  document, and who the run acts as, stay in Postgres behind row-level security. Someone who could write to the queue
  still couldn't start a run or pick a client.
* **The row decides, not the note.** SQS can deliver a note twice, late or to two workers. The worker locks the client's
  rows and claims this one, as a redelivered email always has. A note whose work is done is thrown away.
* **The run keeps its sender's roles.** They're stored with the row as the session had them, and the runtime cuts them
  down to what the person has when it runs. Losing a role while a document waits takes effect.
* **Three attempts, whatever went wrong.** A failed run is tried again after 30 seconds, then 60. If a worker dies, the
  note comes back after five and a half minutes, just after the attempt counts as dead. By then that attempt's
  five-minute credential has expired, so two attempts can't both write.
* **Nothing disappears quietly.** If the note can't be sent, the sender is told and trying again works. A document that
  waits over five minutes can be started from its page. A note nobody can deal with ends in a dead-letter queue, which
  raises an alarm, as does a note that waits ten minutes.
* **A fair turn per client.** Each note carries its client as the message group, which is how a standard SQS queue
  keeps one client's backlog from delaying the others.
* **A worker holds less.** It has no database owner login and refuses to start with one. On AWS the app may only add
  notes, and the worker may only take them. Nothing can connect to it.

In Terraform it's one setting, `workers`. At 0, the default, none of this is created.

## Consequences
* **It ran on AWS on 2026-12-27:** one uploaded document went through SQS to the worker and completed in seconds. The
  tests in CI use a stand-in for SQS that checks each call against the API's own definition. Retries, the dead-letter
  queue and a worker that dies halfway have only been tried there.
  Fair turns are SQS's work, so the tests only show that each note names its client.
* While AWS runs in demo mode it accepts no documents, so workers would have nothing to do. Turn them on with sign-in.
* A worker does one run at a time and the number of workers is fixed. Each costs about $18 a month left running.
* Runs started through the API or the demo button still happen inside the request.
* When a worker dies, its document is picked up again, but the dead run stays "running" in the run list.
* Replacing the signing secret makes waiting notes unreadable. Those documents have to be started from their page.
