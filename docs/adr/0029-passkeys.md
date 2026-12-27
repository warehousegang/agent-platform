# 29. A client without an identity provider signs in with an invite link and a passkey

**Status:** accepted. Adds to [ADR 0010](0010-per-client-oidc.md), which had every client sign in through its own
provider.

## Context
Setting up an identity provider is work for someone in IT. A company of five people often has neither.
The owner of the platform decided on 2026-12-27 that such a client may sign in without one. What ADR 0010 protects still
has to hold: nothing the browser sends picks the client, and only people the client lists get in.

## Decision
* **An admin makes a link for one listed person.** They open it, make a passkey on their device, and sign in with that
  from then on. The device checks their fingerprint, face or PIN every time. There is no password to steal or reset.
* **The client comes from the stored passkey.** It belongs to the one person the link was made for. Their roles are the
  ones they're listed with at that moment, and someone who's no longer listed can't sign in.
* **Only `platform_admin` makes links.** Whoever opens a link signs in as that person, so an engineer who could make one
  could see a client's documents ([ADR 0006](0006-fdes-are-the-platforms-customer.md)). One person may hold both roles,
  as in [ADR 0026](0026-connecting-a-clients-sign-in.md).
* **A link works once, for seven days.** Its secret part comes after a `#`, which browsers don't send, so it's in no
  request log. Opening it doesn't use it up, so a mail scanner that previews links can't break it. We store only a hash.
* **One passkey per person.** A new link ends the old link and passkey at once, which is also how a lost phone is locked
  out. An admin can also stop someone's sign-in without a new link.
* **A client with its own provider can't use this.** From the moment one is connected, its links and passkeys stop.
  Otherwise someone its IT has removed could still get in.
* **Each answer counts once,** within ten minutes, in the browser that was asked, at this site's address. A page that
  imitates ours gets nothing it can use. The checks are done by the `webauthn` library, not by our own code.
* **Every step is in the client's append-only log:** links, new passkeys, sign-ins, refusals and stops.
* **The app's own database role can't touch the three new tables.** Only the control plane can.

A passkey works only at the address it was made at. So the site can now have its own address (`site_domain` in
Terraform), and it should have it before the first link goes out.

## Consequences
* **We vouch for these people ourselves.** With a provider, the client's IT decides who gets in. Here an admin does, and
  a link sent to the wrong person lets them in. The log shows who made it and when it was used.
* Links are copied and sent by hand. The platform doesn't send email.
* Someone already signed in stays in for up to an hour after their passkey is ended, as with a provider.
* A second device needs the passkey to sync to it, or a phone to scan the code the browser shows.
* The admin sees the email addresses of a client's staff, to send each link to the right person. Engineers still don't.
* Staff of the platform keep signing in through their own provider ([ADR 0025](0025-staff-sign-in.md)).
* The tests use a stand-in for the device. The pages were also tried in Chromium with its simulated one, and on
  2026-12-27 one was made on a real laptop, on AWS. No phone has been tried.
