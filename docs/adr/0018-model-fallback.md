# 18. When the model is down, fixed rules finish what they can and a person checks it

**Status:** accepted

## Context
If the model provider was down, a run ended as `failed` and nothing got done, not even for a form with the
contact plainly labeled. An ingested message was retried up to three times and then left unprocessed.

## Decision
* **A client turns it on** with `model: {fallback: rules}`. It's off by default, and configs without it keep
  their hash.
* **The rules take over where the model stopped.** They read the run's transcript, so finished steps aren't
  repeated. They take over at most once in a run, and only after the provider's error.
* **They have no more power than the model.** They propose steps through the same interface, so policy,
  validation, budgets, the sandbox and the audit log apply unchanged. They use no tokens.
* **They don't try to understand text.** They save a contact only from a plain form: every line labeled, one
  contact, one email, and no notes. Any other document is left for a person.
* **A run they finish always goes to review**, and says why.
* **Evals and corrections never use them.** The gate judges the model, so a model that's down fails it.
* **The log says who proposed each step**, and a fallback run replays like any other (ADR 0014).

## Measured
On the 20 messy documents of ADR 0013, the first version, which trusted any labeled contact, saved 9: 6 right
and 3 wrong. The wrong ones were a form with a correction written below it, a trade show invitation and an
account being closed. So the rules now leave anything with text they don't recognize. That version saves 1 of
the 20, correctly, and leaves 19.

The rule was tightened after seeing those mistakes, so "none wrong" isn't an independent result. What it shows is
the trade: on messy documents this fallback mostly sorts work for a person. It helps with plain forms.

## Consequences
* An ingested message whose run the rules finish counts as received, so the sender isn't asked to send it again.
  Documents left over wait in the review queue. Nothing runs them again when the model is back.
* With a fallback on, the provider gets 10 seconds and one retry per step, so a hang doesn't use up the run. A
  slow provider can still reach the client's time limit first, and the run then stops as before.
* It covers the provider failing. It doesn't cover a model that answers badly.
* Only `document_intake` has rules. The labels they know are English and fixed in code.
* Tested with a model that raises the provider's error, not during a real outage.
* No client in this repo has it on, because the demo's clients don't use a real model.
