# 37. Engineers get short-lived AWS logins

**Status:** accepted

## Context
Everyone who works on the system signs in to the site through the staff provider, but AWS itself has one user with full
rights. An engineer who only needs the logs would have to be given that, and nobody could take it back from one person.

## Decision
* **People sign in to AWS through the staff provider,** using IAM Identity Center. Who belongs to which group is decided
  there. What each group may do is decided in Terraform (`engineers.tf`), so changing it takes a pull request.
* **Two levels.** An engineer sees whether the system is healthy: the app's logs, alarms, containers, queue lengths and
  the database's state. An admin can do everything.
* **An hour at a time.** After that AWS asks the provider again. No AWS password or key is made for anyone.
* **An engineer is refused clients' data outright:** secrets, saved mail, queued messages, the database, a shell in a
  running container and switching to another role. AWS puts a refusal above any permission, so giving engineers more later
  can't open these by accident.
* **Nobody is given access until `aws_logins` names the two groups.** Client data still goes through the site, where
  engineers see settings and health only.

## Consequences
* Identity Center needs AWS Organizations, so the account becomes the head of an organization of one. Both are free.
  Larger companies put each environment in an account of its own under it. There's one account here.
* The logs name clients, run numbers and people's user ids, and an error's details could quote a value from a document.
  An engineer can read those.
* Someone taken out of a group keeps a login that's already open until its hour is over.
* The old user with full rights stays, for when the provider is down. It isn't limited to an hour, and an admin could
  still make new users and keys.
* The first setup is by hand, because AWS and the provider have to trust each other before Terraform can look up a group.
* CI runs this against a stand-in for AWS. With real AWS and Okta it was tried by hand on 2026-12-29: one person signed in
  at both levels. The engineer saw the app's logs and couldn't list the secrets. The admin could.
