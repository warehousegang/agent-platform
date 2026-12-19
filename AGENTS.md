# Rules for coding agents working in this repo

* Never weaken tenancy. Don't add `BYPASSRLS`, don't disable or relax RLS policies, and don't
  query tenant tables from the data plane without `tenant_tx`.
* Tenant and user come only from a verified credential. Never add tool arguments for tenant,
  user or org.
* Every new tool needs: a Pydantic args model with `extra="forbid"`, a role entry in tenant
  config, a policy test, and an isolation test. Writes need a deterministic validator.
* Never edit or delete existing tests to make a change pass. Add tests; don't weaken them.
* `ruff check .` and `pytest -q` must pass before a PR.
* Keep client-specific behavior in `tenants/*.yaml`. Don't fork agents per client.
* Record architecture decisions as a new file in `docs/adr/`.
