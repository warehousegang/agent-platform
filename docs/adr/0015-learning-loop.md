# 15. A correction becomes a test the agent must pass

**Status:** accepted

## Context
A reviewer's decision was recorded, and nothing learned from it. The same mistake could ship again with
the next prompt, model or config. Reviewers also only saw flagged runs, while the mistakes that matter most
are the ones nothing flagged.

## Decision
* **A reviewer says what should have been saved**, on any finished run they can read, flagged or not. The
  answer is a list of email addresses, or nothing. It doesn't change what was saved, but the scoreboard
  stops counting it (ADR 0012).
* **It has to be possible.** Each address must be in a document the run read, the same check the write gate
  makes. Otherwise no agent could ever pass.
* **The eval gate runs every correction**, k times, against the config being proposed. A corrected mistake
  that still happens fails the gate, whatever the pass rate, until it's fixed or a reviewer withdraws it.
* **The case stays in the client's own data.** The agent gets the documents recorded in that run's log
  (ADR 0014), and writes are simulated. Nothing is copied to a sandbox client or the repo. Eval output,
  the console and the saved results hold run ids and counts only.
* **The same loop and policy engine** as a live run (`runtime.drive`), with the roles the run had.
* **Append-only.** The newest entry for a run counts. Withdrawing is a new entry.

The loop: correct a run, change the client's YAML, run the evals, and merge when the gate passes. The evals don't load the config they test (ADR 0019). Nothing
changes a prompt by itself. A person proposes the change and the gate checks it.

## Consequences
* CI starts from an empty database, so it has no corrections. They run where the client's data is:
  `agentplatform client eval <client>` or `python -m agentplatform.evals` against that database, before a
  release. Nothing forces that step on a deploy yet.
* On a live model, running a case sends the client's documents to the model provider, as a live run does.
* A case has only the documents the run read. If the mistake was not finding a document, a correction can't
  test it. Search returns those documents whatever the query, so search quality isn't tested either.
* Only the saved addresses are checked, not names or companies.
* The offline stand-in can't learn from instructions, so a correction it fails stays failed on that model.
