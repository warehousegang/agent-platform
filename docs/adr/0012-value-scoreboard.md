# 12. Value figures are net of review time and say what they rest on

**Status:** accepted

## Context
The scoreboard multiplied documents by a fixed number of minutes from the client's YAML. It ignored
the time people spend checking the agent's work, and nothing on the page said the minutes were an
assumption. A number like that doesn't survive its first question from a client.

## Decision
* **Hours saved are net.** Unique documents saved, times the client's agreed minutes, minus review
  time. The result can be negative, and is shown that way.
* **A corrected run's documents aren't saved.** When the newest correction (ADR 0015) names something other than
  what the run saved, its documents are left out of hours saved and cost per outcome, and the page says how
  many. They count again when a later run on the same document isn't corrected, or the correction is withdrawn. *(Added
  with FAC-174.)*
* **Every flagged run costs time.** The reviewer can enter the minutes they spent with their
  decision. If they leave it blank, or nobody has looked yet, `value.minutes_per_review` counts
  instead. An ignored queue therefore never looks like savings.
* **Errors caught** are writes a validator refused plus tool calls policy blocked, read from the
  append-only audit log. They're attempts stopped, not proof each would have caused harm.
* **Cost per outcome** is all model spend, failed runs included, divided by unique documents saved.
  With no outcomes there is no figure, rather than $0.
* **Every figure has a basis:** `measured`, `entered` by a person, `assumed`, or `simulated`. A
  figure built from several inputs takes the weakest one. Assumptions show their value and
  `value.baseline_source`. The API returns the same labels as the pages.
* **Runs record their model.** The offline model's token counts are estimates, so its costs are
  simulated. Runs from before this was recorded count as simulated too: a real run may be
  undersold, but a simulated one is never presented as measured.

## Consequences
* The three fictional clients say their minutes are invented. Their hours saved show how the
  calculation works, not a result.
* Entering less time than the assumption raises net hours, because a person's figure replaces a
  guess. It's self-reported, and each entry is on the audit log with a name.
* A correction is about a whole run. If one contact of several was wrong, all of that run's documents are left out,
  which undersells rather than oversells. Two runs that made the same mistake need a correction each.
* The time spent correcting a run isn't asked for, so it isn't counted.
* People's time isn't turned into dollars. That needs an hourly rate, which would be one more
  assumption.
* `client check` warns when a client's minutes have no stated source.
* `minutes_saved` in the API keeps its old meaning (before review time); `net_minutes_saved` is new.
