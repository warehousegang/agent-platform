# 25. Platform staff sign in through their own identity provider, and no secret is shared with it

**Status:** accepted

## Context
Clients' staff can sign in through their own identity provider ([ADR 0010](0010-per-client-oidc.md)). The platform's
own staff couldn't: outside the demo, an FDE or an admin needed a token made on the command line with access to the
signing secret. A site that isn't a demo needs a real way in for them. And each provider meant one more
client secret to copy, store and replace.

## Decision
* **Staff use the same sign-in as clients**, as the party `platform`, at `/sso/platform/login`. Every check of ADR 0010
  applies: PKCE, state, nonce, the token's signature, and the issuer deciding who the token is for.
* **Only listed people.** `PLATFORM_STAFF` names the provider and each person with their roles, `fde` or
  `platform_admin`. It's a setting of the deployment and not a file in the repo, since the repo is public and it holds
  email addresses. If it's incomplete the app doesn't start.
* **Groups are optional for staff.** With a `role_map` they narrow the listed roles, as for clients. Without one, a
  listed person has their listed roles, and the provider decides who may use the app at all.
* **Staff and clients never share a provider.** A client that names the staff's provider is refused. If the
  settings change to clash later, the app doesn't start and staff sign-in stays shut.
* **No shared secret.** Leave `client_secret_env` out and the platform signs a one-minute statement instead
  (`private_key_jwt`). The provider checks it with the public key at `/sso/keys`. The key is derived from the
  platform's signing secret, so there's nothing more to store, and replacing that secret replaces the key. A client's
  secret still works for providers that need one.
* **Ask for groups when they're on offer.** Okta sends groups only if the `groups` scope is requested, and other
  providers refuse a scope they don't know. So it's requested when the provider's own description lists it.
* **A log of its own.** Staff belong to no client, so their sign-ins and refusals go in `platform.staff_sign_ins`, which
  is append-only like the audit log. A refused address isn't written down.
* **On AWS, naming staff is what ends demo mode.** There's no other switch, so the site can't leave demo mode with
  nobody able to sign in. The database then refuses to be deleted, and leaves a copy behind if it ever is.

## Consequences
* **It hasn't been tried with a real Okta.** The tests use a stand-in that follows Okta's documentation on groups and
  signed statements. The first real sign-in may still turn up differences.
* Staff see no more than before: config, health and numbers, never a client's documents.
* Removing someone from the list, or in Okta, doesn't end a session they already have. That lasts up to an hour.
* After the signing secret is replaced, a provider that still remembers the old public key may refuse sign-ins until it
  fetches the new one.
* A client added from the console has no sign-in of its own yet. Setting that up from the console is the next step.
