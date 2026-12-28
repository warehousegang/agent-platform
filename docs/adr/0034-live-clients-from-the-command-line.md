# 34. Engineers manage live clients from the command line, through the site

**Status:** accepted

## Context
The command line ([ADR 0006](0006-fdes-are-the-platforms-customer.md)) writes straight to the database. On AWS nothing
outside the network can reach the database, and that should stay so. So the engineers' own tool worked everywhere except
on the clients that matter. A database password on a laptop would also skip every check on who is asking.

## Decision
* **The command line talks to the site, never the database.** `agentplatform live list, pull, check, test, push`. The
  rules are on the server, so an old or changed copy of the command line can't get around them.
* **Signing in happens in the browser**, through the staff provider ([ADR 0025](0025-staff-sign-in.md)). The engineer
  agrees on a page, and a one-time code goes to a port on their own computer. It lasts two minutes, works once, and only
  with a secret that never left the terminal that asked. The token it's traded for lasts an hour. It doesn't work as a
  browser session, and a session doesn't work here. The staff list is read on every call, so taking someone off it locks
  them out at once.
* **A change is used only if the client's tests pass on it.** They run on the server, three times each, with the client's
  real model. `test` does the same and changes nothing.
* **Nothing is overwritten.** A push names the version it started from. If the client has changed since, before or during
  the tests, it's refused, and the engineer fetches the client again.
* **What one engineer can't change alone:** how the client signs in, anything that names a secret (`connectors`,
  `ingest`), who works on the client, an existing person's email, and a lower pass bar. Each would let one person into
  data or systems they shouldn't reach, or loosen the test their own change has to pass.
* **No client data, and no emails**, the same as in the console. Files are kept outside the platform's repo by default.

The older `client check, sync, eval` stay as they are, for a database on the engineer's own computer.

## Consequences
* Adding a client still happens on the site's form. The command line changes clients that exist.
* Settings that one engineer can't change go through the client's file on GitHub
  ([ADR 0035](0035-client-settings-in-github.md)), except sign-in, which an admin approves on the site.
* An engineer can still raise a client's budgets or change which roles use a tool. That's their job, and it's in the
  client's log.
* Tests use one server on one machine and a stand-in for the staff provider. Signing in from a laptop worked
  on AWS on 2026-12-28, tried by hand.
