# 3. Agents act as the user through short-lived, per-run credentials

**Status:** accepted

## Decision
Each run mints a credential bound to one tenant, one user, one run and an explicit tool list,
valid for five minutes. Tools trust only this credential, never request bodies or model
output. Roles are read from the control plane at run start, not taken from the user's token.

## Consequences
* A leaked credential is narrow and expires fast.
* The audit trail always names the human on whose behalf the agent acted.
* Dev signs with HS256. Production should use asymmetric keys from a token service, and an
  identity provider per client for users.
