# 5. Public demo on Railway, read-only, offline model, sleeps when idle

**Status:** hosting retired on 2026-12-27. The public copy on Railway was taken down, and a tour on the author's site
replaced it. `DEMO_MODE` and its limits stay as described here.

## Context
The platform needs a link people can open, not just a repo. It must cost close to nothing when
nobody is looking, never spend AI credits on strangers' clicks, and never weaken tenancy to make
the demo easier.

## Decision
* **Host:** Railway, one app service (this repo's Dockerfile) plus Railway Postgres, with
  Serverless (sleep when idle) turned on for the app. Railway stops a service after about 10
  minutes without traffic and doesn't bill compute while it sleeps. The app opens a database
  connection per request and holds none open, so it can actually go to sleep.
* **Cost:** Railway's Hobby plan is $5 a month and includes $5 of usage. With the app asleep
  most of the time, the demo should stay inside that, so the expected bill is the $5 plan fee.
  Railway's Free plan may cover it at $0, but its included usage is small; check current limits.
* **Access:** `DEMO_MODE=1` shows a landing page with one-click sign-in as a fictional client
  user or the platform admin. Tokens are minted server-side with roles from the control plane
  and kept in an HttpOnly cookie.
* **No spend, no writes:** demo runs always use the offline model, whatever the tenant YAML
  says. The JSON API's tenant routes are closed in demo mode. The "Run the intake agent" button
  is capped at 10 runs per visitor per hour and 300 per day.
* **Refuse unsafe starts:** `agentplatform.serve` exits if the signing secret is missing, the
  dev default or shorter than 32 characters, or if the runtime database role is a superuser or
  can bypass RLS (checked against the live database).
* **Secrets:** only in Railway variables. None in the repo.

## Consequences
* The first visit after an idle period waits for a cold start.
* Rate limits are in memory, so they reset when the service restarts or sleeps. That's fine for
  a demo with no spend. A real deployment would keep them in Postgres or Redis.
* Demo data grows by at most 300 documents a day.
