# 19. Evals test a config without loading it

**Status:** accepted

## Context
`client eval` pushed the config from `tenants/` into the control plane, then tested it. So a config that failed the
gate was already in use in that database, for real runs. The gate decided nothing there. CI hid this, because
it starts from an empty database.

## Decision
* **Testing never loads.** The suite already runs in throwaway sandbox clients cloned from the file, and corrections
  run on plain data, so neither needs the real client's config changed. Evals now leave it alone, pass or fail.
* **Loading is its own step:** `agentplatform client sync`, or a deploy. A pass doesn't load anything, because
  a run on the offline model or with k=1 would then change a live client.
* **A result says which config it's about.** When the tested config isn't the one in use, its hash is kept with the
  result. The onboarding checklist and connector promotion ignore that result until that config is loaded, and the
  console's history marks it.

## Consequences
* To change a live client: edit, `client eval`, then `client sync`.
* `client sync` still doesn't require a passing eval. It's a person's step.
* A client that was never loaded can be tested, but the result isn't recorded, and the command says so. CI's
  database is empty, so CI records nothing.
* Connector promotion still wants an eval newer than the config, so it asks for a rerun after the sync.
* The hash leaves out users, as it always has. A change to a user's roles alone looks like the same config.
