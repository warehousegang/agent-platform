# 7. Tools run in a sandboxed worker process per call

**Status:** accepted (first backend); the untrusted-code backend is proposed below

## Context
Tools ran inside the API process. A tool that hung held a request until the run's wall-clock
budget, which is only checked between steps, so a hang inside a call was never interrupted. A
tool that leaked memory took the API down with it. Every tool could reach anything the API could
reach: the owner DSN, the network, other requests' state. We also want, later, tools that run
code the model or a client wrote, and those need a real isolation boundary.

## Decision
Each allowed tool call runs in a fresh `python -m agentplatform.worker`-style process
(`agentplatform/sandbox.py` starts it, `agentplatform/worker.py` is the worker). One JSON request
on stdin, one JSON response on stdout, then the process exits. It is never reused.

**What the worker trusts.** Only the signed run credential (ADR 0003). It verifies it itself,
with the key from its own environment, and takes tenant, user and roles from the verified
claims. A request that carries any field besides credential, tool, args and limits is refused.
It re-checks that the tool is in the credential's scope, that the arguments match the tool's
schema, and that they don't name a tenant or user, even though the policy engine already did.
Then it opens its own `tenant_tx(credential.tenant_id)`. Forged, expired, out-of-scope and
smuggled-tenant requests are refused (tests/test_sandbox.py).

**Limits per call**, from the tenant's budgets (`max_tool_seconds`, default 10 s;
`max_tool_memory_mb`, default 256 MB):

| Limit | How | Outcome |
|---|---|---|
| Wall time | The parent kills the worker's process group at the limit | run `failed`, "time limit Ns exceeded" |
| Memory | `RLIMIT_AS` = startup footprint + allowance, set before the request is handled | run `failed`, "memory limit exceeded" |
| CPU | `RLIMIT_CPU` = wall limit + 1 s (backstop; the wall kill usually comes first) | run `failed` |
| Network | Audit hook refuses `socket.connect`/`sendto`/`sendmsg` and name lookups to anything but the database host and port | call fails as `blocked`, its transaction rolls back, run goes to `needs_review` |
| Processes, native code | Audit hook refuses `subprocess`, `os.system`, `exec*`, `fork`, `posix_spawn`, `ctypes.dlopen` | same as network |
| Environment | Only `DATABASE_URL` (the `app_runtime` role), the credential key, `PATH`, `LANG`; never the owner DSN | |
| Files | Fresh temp working dir and `HOME` per call, deleted afterwards; core dumps off; 64 MB file-size cap | |

A blocked attempt fails the call even if the tool catches the error and carries on: the worker
records every violation and rolls back the transaction. Every outcome is in the `tool_call`
audit event, and a kill also lands in `runs.stop_reason` and the `run_ended` event.

`TOOL_EXECUTION=worker` is the default; `TOOL_EXECUTION=inprocess` keeps the old path for
debugging and comparison. The whole suite passes in both modes.

**Cost.** Starting Python and importing the tools takes about 0.3 s, so two spare workers are
started ahead of time and wait, with no tenant bound and no limits applied, for their one
request (`SANDBOX_PREWARM`, default 2). Measured on the 2-core dev box, median of 13 calls to
`search_documents`: in-process about 7 ms; worker with a warm spare about 21–23 ms (so about
15 ms overhead, mostly the extra database connection and process exit); calls fired
back-to-back faster than spares can warm, 30–180 ms; no prewarm, 270–330 ms. A real model step
takes far longer than a spare takes to warm, so runs see the warm number. If that changes, a
fork server (one pre-imported zygote that forks a child per call) brings it to a few ms.

## What this does not stop
This backend contains **faults in our own tools**. It is not a security boundary against
hostile code, and nothing here should be read as one:

* The audit hook only sees Python-level calls. C extensions bypass it (libpq itself opens its
  socket in C, which is why the database works). Code that can load native code some other way,
  or exploit the interpreter, can reach the network.
* The worker runs as the same OS user as the API, in the same filesystem, PID and network
  namespaces. It can read files the API can read, including `/proc/<api pid>/environ`, which
  holds the owner DSN. Keeping that DSN out of the worker's own environment stops accidents,
  not an attacker.
* The worker holds `DATABASE_URL` for `app_runtime`. RLS still holds, but code that can run
  arbitrary SQL can call `set_config('app.tenant_id', …)` for another tenant. First-party tools
  don't, and the contract harness checks them; untrusted code would.
* Run credentials are HS256, so the worker holds a key that can also mint them.
* `RLIMIT_AS` needs Linux; elsewhere the memory limit isn't enforced (macOS ignores it).

## Next step: tools that run untrusted code
Before any tool executes model- or client-written code, add a second backend behind the same
`sandbox.run_tool` call:

1. **Isolation:** a microVM (Firecracker) or a user-space kernel (gVisor `runsc`), or a managed
   code sandbox, one per call or per run, destroyed after. Separate kernel or syscall filter,
   own filesystem, own PID namespace, non-root user, read-only image.
2. **Network policy enforced outside the process:** default deny at the VM or network-namespace
   level, with an explicit egress allow-list per tool. No route to the database at all.
3. **No database credential inside the sandbox.** Untrusted code gets data only through a
   broker in the trusted worker that calls first-party tools on its behalf, under the run
   credential and the policy engine. The tenant can then never be chosen by the code.
4. **Asymmetric run credentials** (ADR 0003's production note): the sandbox and the broker hold
   only the public key.
5. **Hard resource limits from the hypervisor or cgroups** (memory, CPU, PIDs, disk), and the
   same audit events and stop reasons as today, so runs and the scoreboard don't change.

## Consequences
* A hung or memory-hungry tool can no longer stall or crash the API; the run says why it ended.
* A tool no longer shares memory with other requests, the owner DSN isn't in its environment,
  and network calls from Python fail.
* About 15 ms more per tool call when a spare is warm, and two idle Python processes per API
  process.
* Tools must return JSON-serializable results (values are sent with `default=str`).
* Tool modules registered outside the package are imported in the worker by module name
  (`SANDBOX_TOOL_MODULES`); a module the worker can't import makes its tools "unknown" there.
