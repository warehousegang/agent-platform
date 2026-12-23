# 14. A run can be replayed from its log

**Status:** accepted

## Context
The audit log said what happened, but a run couldn't be worked out again from it. It didn't hold the
rules in force, what the model proposed before a budget stopped it, or how tokens were split. Two
questions had no answer: does the log add up to what the run reported, and would today's rules have
decided differently?

## Decision
* **Record what was known.** A new `context` column on the append-only audit log holds, at the start,
  the instructions, tool list and the parts of the client's config that decide what a run may do. Each
  model step holds what was proposed, before anything is decided. A review holds the reviewer's roles and
  the last event they had to go on.
* **One loop.** `runtime.drive` is the run loop with the model, tools, clock and log passed in. A live run
  gives it the real ones, and a replay gives it recorded ones. There's no second copy to drift.
* **The rules really run again.** Budgets and the policy engine are worked out afresh. Only the model's
  proposals, the tool results and the clock come from the log.
* **Two replays.** Under the recorded rules, every decision, token count, cost and the ending must match.
  Under today's config and the user's current roles, the replay names the first decision that changes.
* **It stops at the first difference.** After that, what the model would have done isn't known, so
  nothing is guessed.
* **No side effects.** The replay works on plain data, its credential is unsigned, so no tool worker
  would accept it, and its transaction is read-only.
* **Same viewers as the trail** (`trails.py`). Someone who can't read the run can't replay it. The recorded
  rules and instructions are never sent to anyone.

## Consequences
* Config is recorded, code isn't. A replay uses today's policy and loop code, so after a code change a
  mismatch under the recorded rules can mean the code changed, not that the log is wrong.
* Validators aren't run again, because they read data that has changed since. A refused write replays as
  refused.
* A replay says what the rules would decide about the same proposals. It doesn't say what a model would
  propose under new instructions. The page says when they've changed, and evals answer that question.
* Each run stores a few more kilobytes. Runs from before this can't be replayed, and say so.
* The log can't be edited through the app or by the owner's normal statements, but it isn't signed.
  Someone who controls the database server could still disable the trigger.
