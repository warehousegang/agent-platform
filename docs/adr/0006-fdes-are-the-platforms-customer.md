# 6. FDEs are the platform's customer

**Status:** accepted

## Context
Forward-deployed engineers stand up each client. They'll use the platform only if it's faster
than building from scratch, and they'll extend it constantly, under deadline, at the client.

## Decision
* **One command line for the onboarding path:** `client new | check | sync | eval`. Every config
  problem is reported with its fix, and sync refuses while there are errors.
* **Safety by default when extending:** tools register through a registry that rejects unsafe
  shapes at load time (extra arguments, identity fields, writes without a validator). A contract
  harness attacks every registered tool with another client's data automatically. FDEs don't
  write security tests, and can't forget to.
* **Field to primitive:** new connectors start `experimental` with an owner. The catalog shows
  reuse across clients; the platform team promotes proven ones to `stable`.
* **FDE console, least privilege:** FDEs see only their assigned clients (`team.fdes` in config),
  and only metadata: checklist, config findings, eval history, counts. Client data stays behind
  the client's own access. Assignment is config, so it's reviewed like any other change.
* **Measure the platform by time to first value:** first sync to first completed governed run.

## Consequences
* Onboarding speed and safety don't trade off: the fastest path is also the governed one.
* The console can't be used to browse client data, even by a well-meaning FDE.
* Promotion to `stable` is a human review for now; a lightweight checklist belongs in a later ADR.
