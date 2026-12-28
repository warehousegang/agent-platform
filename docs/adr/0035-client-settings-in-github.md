# 35. Clients' settings kept in a private GitHub repo

**Status:** accepted

## Context
A client's settings decide what its agents may do. On the site they live only in the database: nobody reviews a change
before it's used, and nobody can read what they were last month. The command line ([ADR
0034](0034-live-clients-from-the-command-line.md)) left some settings with no route at all, because one engineer
shouldn't change them alone. This repo is public, and clients' files don't belong in it.

## Decision
* **One private repo:** `tenants/<client>.yaml`, and the client's own tests in `evals/<client>/`. A pull request runs the
  client's tests on the server and changes nothing. A merge runs them again and uses the file if they pass. Both only
  for clients whose file or tests differ from what the site has.
* **No password on GitHub.** GitHub signs a short-lived token for each job, and the site checks it: the signature, that
  it was made for this site, and the repo and its owner by number, since a name can be given up and taken over. Only a
  push to `main` can change a client. The site decides that, not the workflow file.
* **A client has one home.** Once its file is in the repo, the site's model switch and the command line's `push` are
  refused. The first file has to match what the site has, so taking a client over can't lose a change made there.
  Deleting the file hands the client back to the site and changes none of its settings.
* **The client's own tests are kept with it,** so they also count when it's tested for any other reason.
* **More can change here than from the command line:** `team`, `connectors` and `ingest`. A secret is still only a name,
  and one that another client uses is refused, on a pull request too, because a test run would already use it.
* **Still not here:** how the client signs in (an admin approves that on the site, and the file doesn't mention it), an
  existing person's email, and a lower pass bar.
* **An old job can't bring back old settings.** Each change remembers its run number, and an earlier one is refused.
* Each change is in the client's log with the commit and the GitHub user.

## Consequences
* **Whoever can push to `main` in that repo can change clients.** GitHub enforces a second person's review only if the
  repo has a rule for it, which private repos need a paid plan for. The site can't tell whether anyone reviewed a merge.
  What it always does is run the tests.
* Emails aren't in the files, except for someone new. So the repo alone can't rebuild a client. The database backup can.
* A new client is still added on the site first, then fetched into the repo.
* A setting changed in the database by hand is overwritten by the next merge for that client.
* Tests on a pull request use the client's real model, so they cost a little.
* CI uses a stand-in for GitHub's signing. With real GitHub it was tried by hand on 2026-12-28: one client's file, unchanged,
  passed its tests on a pull request and was put to use by the merge.
