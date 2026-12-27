# 26. An engineer asks to connect a client's identity provider, and an admin approves

**Status:** accepted

## Context
A client can be added from the site ([ADR 0022](0022-clients-and-documents-from-the-site.md)), but its staff couldn't
sign in: their identity provider still had to go in a config file. The provider decides who is who, so whoever picks it
could pick one they control and sign in as the client's staff. An engineer doing that alone would get past the rule that
engineers never see a client's data ([ADR 0006](0006-fdes-are-the-platforms-customer.md)).

## Decision
* **Two roles, two steps.** An engineer assigned to the client enters the provider's address, the client ID and the
  client's group names. Nothing changes until someone with `platform_admin` approves it on the portfolio page.
* **One person may hold both roles** and do both steps. That's a choice about who gets both, made in the staff list.
  The log shows the same name twice.
* **The admin approves exactly what they saw.** A request is never edited. A new one replaces the one that's waiting, and
  approving the old one is then refused.
* **No secret is entered.** The platform signs in to the provider with its own key
  ([ADR 0025](0025-staff-sign-in.md)). The page shows the two addresses the client's IT needs.
* **Mistakes are caught when asking.** The provider's description is fetched, so a mistyped address is refused with
  the reason. A provider that belongs to another client or to staff is refused then, and checked again on approval.
* **Every step is in the client's append-only log:** who asked, who approved or declined, and the provider and groups.
* **Groups still only narrow.** The people and their roles come from when the client was added.
* **Only for clients added from the site.** One with a file in `tenants/` keeps its sign-in there, or the next load of the
  file would undo it.

## Consequences
* The admin has to know that the address really is the client's. The page says what's at stake but can't check it.
* The tests don't run again when a provider is connected. They never use it (ADR 0010), so the result would be the same.
* A provider can be replaced but not disconnected from the site, and people can't be added or removed there yet.
* The site keeps the open request in the database it already has. Nobody is notified, so an admin has to look.
* Not tried with a real Okta yet, like the rest of the sign-in without a secret.
