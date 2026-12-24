# 17. Coding agents are checked against the rules, not trusted to follow them

**Status:** accepted

## Context
Most changes here are written by coding agents. AGENTS.md tells them the rules, but nothing checked that they
followed them. An agent under pressure to get tests passing can edit the test. And "prove a guarantee by
breaking it" was done by hand on each pull request, then lost, so a later change could quietly leave a
guarantee with no test that notices.

## Decision
Two commands, run by the agent before it opens a pull request, and again in CI.

* **`python harness/check.py` compares a change with AGENTS.md.** It flags:
  * an existing test or eval case that was edited, removed, replaced or skipped, or a lower pass bar;
  * a database protection removed, or a new grant or policy that relaxes one;
  * a module that starts using the owner's connection, which sees every client;
  * a change to AGENTS.md, CI or the harness.

  Adding tests, eval cases, tables and breaks is never flagged. A finding means a person decides. There is no
  way to mark one as accepted in the change itself, because the agent could do that too.
* **`python harness/prove.py` breaks each guarantee on purpose.** `harness/guarantees.toml` lists lines of
  protection, what to replace each with, and the test that must fail. Every guarantee needs at least one. A
  test that still passes fails the job, and so does an entry that no longer matches the code or a test that
  can't start.
* **A pull request can't change the rules it's checked against.** The `rules` workflow uses
  `pull_request_target`, so GitHub runs main's copy of the workflow and of `check.py`. That event is unsafe if
  it runs the pull request's code, so it doesn't: `check.py` reads commits with git, as text, uses only the
  standard library, and the job has read-only access.

## Tried on past changes
Run over pull requests 10 to 17: seven had no findings. The other, #12, really did rewrite test helpers and
eval documents, on purpose, because the real CRM refuses the addresses they used. That's the case where a
person should look. Eight pull requests by one agent is a small sample.

## Consequences
* The `rules` workflow needs a repository setting. Since December 2, 2026 GitHub
  [blocks `pull_request_target`](https://github.blog/changelog/2026-11-02-pull_request_target-blocked-by-default-december-2)
  in public repositories unless an Actions event policy allows it. Allow it for `.github/workflows/rules.yml`
  only. Its first run, on #19, failed at startup without running anything, which fits that block. The plain
  `pull_request` event needs no setting, but then a pull request could edit the workflow that checks it.
* A red `rules` check doesn't block a merge by itself. The person merging decides, or makes it required in the
  repository's settings.
* `check.py` matches text and syntax, not meaning. It can miss a relaxed rule written in a way it doesn't know,
  such as a policy rebuilt by new SQL, or a new test helper that makes other tests weaker. `prove.py` and the
  tests are the second line.
* `prove.py` runs from the pull request, since it has to run that code. A change to it is flagged by `check.py`.
* One break per line of protection shows that a test notices that break, not that the guarantee is complete.
* Not built: running a coding agent on a ticket. That runs code a model wrote, which needs a real sandbox first
  (ADR 0007).
