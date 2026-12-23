# 11. A client's own staff review flagged runs, and a review is a record, not an action

**Status:** accepted

## Context
A run ends as `needs_review` when a write failed validation, the agent tried to set a tenant or
identity, a tool tried a blocked action, or a connector call failed. Until now nobody was asked to
look. Before email or webhooks can start runs with no person watching, those runs need somewhere to
go. The risk is that "approve" becomes a way around the controls that flagged the run.

## Decision
* **A decision is a record.** `/reviews` lists a client's flagged runs with their reasons. Approve
  means "a person looked and accepts this outcome"; reject means they don't. Neither runs a tool,
  repeats a refused write, or changes `runs.status`, so policy and validators can't be bypassed and
  the scoreboard's pass rate can't be improved by clicking.
* **Who may decide.** A new capability, `review_runs`, names the roles in the client's YAML. The
  reviewer must also hold every role the run used, the same rule that decides who can read its
  trail, so nobody approves what they can't see. Roles come from the control plane, narrowed by the
  session. Platform admins and FDEs can't open the queue: it's client data.
* **One decision per run, append-only.** `platform.run_reviews` has row-level security, a unique key
  on the run (which also settles two people clicking together), a trigger that refuses changes even
  from the schema owner, and a foreign key that includes `tenant_id`. A note is required.
* **Audited in the same transaction.** Each decision writes a `run_reviewed` audit event with the
  reviewer and note. The reviewer's choice is in `result`, not the log's `decision` column, which
  means policy allow or deny and feeds the "blocked actions" count.
* **The public demo shows the queue and refuses decisions**, like its other write paths.

## Consequences
* A reviewer needs the roles of the people whose runs they review. Two fictional clients had
  nobody who did: Northwind gains a reviewer who holds both roles, and Lakeshore's lead now also
  holds the staff role. `client check` warns when nobody can
  review flagged runs, or when no reviewer covers a user.
* Reviewing your own run is allowed and labeled "own run", because a small client may have only one
  person with the role. Requiring a second person would be a per-client setting.
* A decision can't be changed. Correcting one would need a second, linked record.
* Not built: fixing and retrying a refused write from the queue. If added, it must be a new governed
  run that passes the policy engine and the validator again, never a direct write. Also not built:
  notifications, and a JSON API for decisions.
