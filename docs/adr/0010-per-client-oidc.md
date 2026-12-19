# 10. Each client's users sign in through that client's own identity provider (OIDC)

**Status:** accepted

## Context
Users sign in with platform-issued tokens, or with one click in the public demo. Enterprise
clients want their own identity provider (IdP) to decide who gets in, so leavers lose access the
moment IT disables them. Because many clients share one platform, the hard part isn't OIDC
itself. It's making sure a token from one client's IdP can never become a session in another
client, and that an IdP can't hand out more power than the control plane allows.

## Decision
* **Config.** A tenant's YAML gets an optional `sso:` block: `issuer`, `client_id`,
  `client_secret_env` (the *name* of an environment variable, never the secret), `groups_claim`
  (default `groups`), `scopes` and `role_map` (IdP group → platform roles). Issuers must be https
  (plain http only on localhost, for the fake IdP). The config model forbids extra keys, so an
  inline `client_secret:` won't load.
  ```yaml
  sso:
    issuer: https://login.acme.example
    client_id: switchyard
    client_secret_env: ACME_OIDC_CLIENT_SECRET
    role_map: {ops-team: [ops_manager], counter: [counter_staff]}
  ```
* **One issuer, one tenant.** Issuers are unique across tenants, checked when the tenant
  directory loads, again against the control plane in `sync_tenants`, and by a unique index on
  `platform.tenants`. Eval sandboxes drop the `sso` block.
* **Flow.** Authorization code with PKCE (S256), `state` and `nonce`. `/sso/{tenant}/login` keeps
  the state (hashed), nonce and PKCE verifier server-side in `platform.sso_flows`, bound to the
  browser by an HttpOnly, `SameSite=Lax`, ten-minute cookie on `/sso`. `/sso/callback` deletes the
  flow on first use, whether or not the sign-in then succeeds, so a state can't be replayed and a
  stolen callback link can't be finished in another browser. We chose a server-side table over a
  signed cookie because a cookie alone can't be made single use.
* **Verification.** The code is exchanged at the IdP's token endpoint (client secret via HTTP
  Basic). The ID token is verified with PyJWT against the IdP's JWKS: algorithm pinned to RS256 or
  ES256 (checked before any key lookup, so `none` and `HS*` never get further, and the key's own
  algorithm must match), issuer, audience (`azp` when there are several), `exp`/`iat` with 30
  seconds of leeway, and the nonce. No hand-rolled crypto.
* **The tenant comes from the issuer.** After the code exchange, the token's issuer is looked up
  in the control plane. The token is verified with *that* tenant's keys, issuer and client id, and
  that tenant must be the one the flow started for. The `/sso/{tenant}` path only chooses which IdP
  to send the user to. Tenant or role claims inside the token are ignored.
* **User policy: declared users only.** The token's email (case-insensitive) must match a user
  declared in that tenant's YAML. If the token has `email_verified`, it must be true. There is no
  just-in-time provisioning: a new person is added to the YAML like today.
* **Roles: the IdP narrows, the control plane caps.** Roles are the user's IdP groups mapped
  through `role_map`, intersected with the user's declared roles. Unknown groups, or a groups
  claim that isn't a list, map to nothing. No roles means no sign-in. The runtime now intersects
  the session's roles with the declared roles at run start too, so a narrowed session stays narrow
  inside agent runs (before, a run used the declared roles whatever the session said).
* **Session.** After verification the platform's normal user session is issued
  (`identity.issue_user_token`, one hour, HttpOnly cookie), so the rest of the app is unchanged.
* **Demo.** `DEMO_MODE` closes every `/sso` route (404) and hides the option, so the live demo is
  unchanged. The login page shows a "Company ID" form only when at least one client has SSO.
* **Errors.** A missing secret or unreachable IdP is a 503 with a plain message, logged with the
  variable's name, and nobody is sent to the IdP. Refused tokens are 400 or 403 with no session.
* **Callback URL.** `PLATFORM_PUBLIC_URL` (when set) builds the redirect URI, for deployments
  behind a proxy; otherwise it comes from the request.

## Consequences
* Tested only against an in-process fake IdP (`tests/fake_idp.py`: RSA or EC keys, discovery,
  JWKS, token endpoint that checks client credentials, redirect URI and PKCE). No real provider
  has been tried yet; expect small differences (groups claim names, overage claims in large
  directories) when the first client connects.
* Users still have to be declared in YAML. That's deliberate for now: every person who can act
  inside a client is visible in reviewed config. SCIM or just-in-time provisioning would be a
  later decision.
* Sign-ins are logged to the application log, not the audit table (which is per run).
* The session lasts an hour and isn't revoked when the IdP disables someone mid-session. Logout
  doesn't sign the user out of their IdP.
* Only `client_secret_basic` is supported; `private_key_jwt` and public clients aren't.
* Typing a company ID reveals whether that client has SSO (it redirects). Client ids aren't
  secret, and the page never lists clients.
