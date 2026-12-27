# 30. Client tests started from the site take turns

**Status:** accepted

## Context
Tests started from the site run beside the page, in the web app ([ADR 0027](0027-moving-a-client-to-claude.md)). On
2026-12-27 three clients were tested at once on AWS, where the app has half a CPU, and all three were refused. The one
tested alone earlier that day had passed. One of the three passed every test elsewhere, on its own. One of the tests that
failed can hardly fail except by being cut short, because code refuses the write it checks for. So the likely cause is
the runs' time limits, reached because the tests shared the processor. The page gave only counts, so this can't be proven.

## Decision
* **One client at a time on each server.** A lock in the web app covers both adding a client and switching it to Claude.
  It's local to the process on purpose: the processor is what's shared, and a second copy of the app has its own.
* **The time limits stay.** They are part of every run's budget, and the gate must test what the client will get.
* **Waiting isn't testing.** The page says a client is waiting. Its 15 minutes, after which a test counts as cut off,
  start when its turn comes. While it waits, the app marks it every 30 seconds, so one left by a restart still ends.
* **Every failure says why.** The engineer sees the first reason for each failed test, such as a time limit. These come
  from the shared tests' invented documents. A corrected mistake comes from the client's own documents, so it shows only
  its count.
* **The server's size is a setting,** `app_cpu` in Terraform. The default is unchanged.

## Consequences
* Several clients take longer in all, and the last one waits for the rest.
* Whoever waits isn't guaranteed to go in order. With a few clients this doesn't matter.
* Visitors' pages and incoming documents still share the processor with a test, so a busy moment can still slow one down.
  `app_cpu` is the answer to that, or running the tests on a separate worker, which isn't built.
