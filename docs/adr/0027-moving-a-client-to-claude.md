# 27. A client moves to Claude from the site, if its own tests pass on Claude

**Status:** accepted

## Context
A client added from the site ([ADR 0022](0022-clients-and-documents-from-the-site.md)) starts on the offline practice
model, which follows a script. The tests it passed on the way in ran on that model, so they say nothing about how Claude
does with it. The only way to change the model was a config file, which a client added from the site doesn't have.

## Decision
* **An assigned engineer clicks one button** on the client's page. An admin isn't asked: unlike a sign-in provider
  ([ADR 0026](0026-connecting-a-clients-sign-in.md)), this gives nobody access to anything.
* **The gate decides, not the engineer.** The client's config with only the model changed runs through the shared tests
  and its own, three times each, in throwaway sandboxes with sample documents. It switches only on a pass. Otherwise it
  stays exactly as it was, and the page lists what failed.
* **The deployment picks the model.** It's named in `CLIENT_MODEL`, which Terraform sets to the first approved Bedrock
  model. The form carries no choices, so nobody can pick another model or a lower price. A Bedrock model whose price the
  platform doesn't know isn't offered, because its budgets couldn't be kept.
* **One question first.** If Claude doesn't answer, the page says so with the reason, rather than blaming the client.
* **It runs beside the page,** in the web app, because it takes longer than a page may. If a restart cuts it off, it
  counts as failed after 15 minutes and can be started again.
* **What passed is what's used.** If the client's settings changed during the test, the result isn't applied.
* **The start and the result are in the client's append-only log,** with who asked.
* **Only for clients added from the site,** for the same reason as in ADR 0026.

**Adding a client no longer waits either.** Its tests ran inside the request, and on AWS they outlasted the 60 seconds
a page gets, so the engineer saw an error although the client was added. They now run beside the page too. The page
waits 20 seconds for a result and shows it as before. After that, the list of clients shows that it's being tested, or
why it wasn't added, with a link back to the form as it was typed. That form is kept in the control plane, holds the
addresses that were typed, and is cleared once the client is added. The rule from ADR 0022 stands: only a client that
passed is ever in use.

## Consequences
* A test costs real money: about 10 short runs on Claude, each within the client's budget.
* Moving back to the practice model, or to another Claude model, has no button. Changing `CLIENT_MODEL` offers the new
  model to every client, one at a time, each with its own test.
* The tests are the shared ones until somebody adds tests for this client, so a pass means it handles the platform's
  standard cases, not this client's own paperwork.
* The web app does the test's work, so pages may be slower while one runs. Since
  [ADR 0030](0030-client-tests-take-turns.md) only one runs at a time.
