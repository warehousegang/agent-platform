"""Sandboxed tool worker: runs exactly one tool call in its own process, then exits.

    python -m agentplatform.worker      (started by ``agentplatform.sandbox``, never by hand)

Protocol: one JSON request line on stdin, one JSON response line on stdout.

    request:  {"credential": "<run JWT>", "tool": "read_document", "args": {...},
               "limits": {"cpu_seconds": 11, "memory_mb": 256}}
    response: {"ok": true, "result": {...}}
              {"ok": false, "kind": "refused" | "validation_failed" | "blocked" | "error", "reason": "..."}

What the worker trusts: only the signed run credential, which it verifies itself with the key
in its own environment. Tenant, user and roles come from the verified claims and nothing else;
a request that carries any other field is refused. Arguments are re-checked against the tool's
schema and for identity keys, even though the policy engine already did.

What it enforces, in-process (see docs/adr/0007-sandboxed-tool-workers.md for what this does
not stop and what a production backend adds):

* memory: ``RLIMIT_AS`` set to the worker's startup footprint plus ``memory_mb``;
* CPU: ``RLIMIT_CPU`` (the parent also kills the process at the wall-clock limit);
* network: an audit hook refuses socket connects, sends and name lookups to anything but the
  database host and port, and refuses spawning processes and loading native libraries;
* files: the working directory is a fresh temp dir, core dumps are off and file size is capped.

Any blocked attempt fails the call and rolls back its transaction, even if the tool caught the
error and carried on.
"""

from __future__ import annotations

import importlib
import json
import os
import resource
import sys
from typing import Any

EXIT_MEMORY = 3  # the tool ran out of its memory allowance
REQUEST_KEYS = {"credential", "tool", "args", "limits", "secrets", "env"}
IDENTITY_KEYS = {"tenant", "tenant_id", "user", "user_id", "as_user", "org", "org_id"}
MAX_FILE_BYTES = 64 * 1024 * 1024

# Audit events that start processes or load native code. Refused outright inside the worker.
BLOCKED_EVENTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
                  "os.forkpty", "pty.spawn", "ctypes.dlopen", "sys.remote_exec"}
LOOKUP_EVENTS = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex",
                 "socket.gethostbyaddr", "socket.getnameinfo"}
SEND_EVENTS = {"socket.connect", "socket.sendto", "socket.sendmsg"}


class SandboxViolation(PermissionError):
    """A tool tried something the sandbox does not allow (network, processes, native code)."""


class Refused(Exception):
    pass


def db_endpoints(dsn: str) -> tuple[set[str], set[tuple[str, int]], set[str]]:
    """Hosts, (host, port) pairs and unix-socket paths the worker may reach: the database only."""
    from psycopg.conninfo import conninfo_to_dict

    info = conninfo_to_dict(dsn)
    hosts = [h for h in str(info.get("host") or "localhost").split(",") if h]
    port = int(str(info.get("port") or "5432").split(",")[0])
    names, pairs, sockets = set(), set(), set()
    for host in hosts:
        if host.startswith("/"):
            sockets.add(os.path.join(host, f".s.PGSQL.{port}"))
        else:
            names.add(host)
            pairs.add((host, port))
    if info.get("hostaddr"):
        pairs.add((str(info["hostaddr"]), port))
    return names, pairs, sockets


def install_guard(endpoints: tuple[set[str], set[tuple[str, int]], set[str]], violations: list[str]) -> None:
    """Refuse network and process access except the database. Audit hooks can't be removed."""
    names, pairs, sockets = endpoints

    def allowed_address(addr: Any) -> bool:
        if isinstance(addr, str):  # AF_UNIX
            return addr in sockets
        if isinstance(addr, tuple) and len(addr) >= 2:
            return (str(addr[0]), int(addr[1])) in pairs
        return False

    def refuse(what: str) -> None:
        violations.append(what)
        raise SandboxViolation(f"sandbox blocked {what}")

    def hook(event: str, args: tuple) -> None:
        if event in SEND_EVENTS:
            addr = args[1] if len(args) > 1 else None
            if addr is not None and not allowed_address(addr):
                refuse(f"network access to {addr!r}")
        elif event in LOOKUP_EVENTS:
            host = args[0] if args else None
            if isinstance(host, bytes):
                host = host.decode(errors="replace")
            if host not in names:
                refuse(f"name lookup of {host!r}")
        elif event in BLOCKED_EVENTS:
            refuse(event)

    sys.addaudithook(hook)


def _vm_bytes() -> int:
    try:
        with open("/proc/self/statm") as fh:
            return int(fh.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return 0


def apply_limits(limits: dict) -> None:
    cpu = int(limits.get("cpu_seconds") or 0)
    if cpu > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    memory_mb = int(limits.get("memory_mb") or 0)
    base = _vm_bytes()
    if memory_mb > 0 and base:  # Linux; elsewhere RLIMIT_AS isn't enforced, see the ADR
        cap = base + memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))


def load_tools() -> dict:
    from .registry import load_all

    tools = load_all()
    # Tool modules the API process has loaded beyond the built-ins (set by the sandbox launcher).
    for name in filter(None, os.environ.get("SANDBOX_TOOL_MODULES", "").split(",")):
        try:
            importlib.import_module(name)
        except Exception as exc:  # its tools stay unknown here, so calls to them are refused
            print(f"worker: could not import tool module {name}: {exc}", file=sys.stderr)
    return tools


def _open_for_tool(tool, request: dict, endpoints: tuple) -> tuple:
    """A connector's declared secret, env and hosts, for this one single-use worker, before the guard.

    Secrets must carry the tool's prefix and env names must be ones the tool declared, so a caller
    can't hand a tool anything else. The tool's own egress list (from the registry, not the
    request) decides which hosts open; they are resolved here, before the guard goes up.
    """
    import socket
    import urllib.parse

    secrets, env = request.get("secrets") or {}, request.get("env") or {}
    if not isinstance(secrets, dict) or not isinstance(env, dict):
        raise Refused("secrets and env must be objects")
    if secrets and (not tool.secret_prefix or any(not str(k).startswith(tool.secret_prefix) for k in secrets)):
        raise Refused("secret names must carry the tool's prefix")
    if set(env) - set(tool.env):
        raise Refused("env may only carry names the tool declared")
    os.environ.update({str(k): str(v) for k, v in {**env, **secrets}.items()})
    if tool.egress is None:
        return endpoints
    names, pairs, sockets = (set(x) for x in endpoints)
    for url in tool.egress():
        parts = urllib.parse.urlsplit(url)
        if not parts.hostname:
            continue
        port = parts.port or (443 if parts.scheme == "https" else 80)
        names.add(parts.hostname)
        pairs.add((parts.hostname, port))
        try:
            for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM):
                pairs.add((str(info[4][0]), port))
        except OSError:
            pass  # unreachable host: the tool reports the connection error itself
    return names, pairs, sockets


def handle(request: dict, tools: dict, endpoints: tuple) -> dict:
    from . import graph
    from .db import tenant_tx
    from .identity import AuthError, verify_run_credential
    from .registry import ValidationFailed

    if not isinstance(request, dict) or set(request) - REQUEST_KEYS or not {"credential", "tool"} <= set(request):
        raise Refused(f"request may only carry {sorted(REQUEST_KEYS)}")
    try:
        cred = verify_run_credential(str(request["credential"]))
    except AuthError as exc:
        raise Refused(str(exc)) from exc
    name, args = request["tool"], request.get("args") or {}
    if name not in tools:
        raise Refused(f"unknown tool '{name}'")
    if name not in cred.tools:
        raise Refused("tool is outside this run's scope")
    if not isinstance(args, dict) or IDENTITY_KEYS & {str(k).lower() for k in args}:
        raise Refused("arguments may not set identity or tenant")
    tool = tools[name]
    try:
        parsed = tool.args_model.model_validate(args)
    except ValueError as exc:
        raise Refused(f"invalid arguments: {exc}") from exc

    endpoints = _open_for_tool(tool, request, endpoints)
    violations: list[str] = []
    install_guard(endpoints, violations)
    try:
        with tenant_tx(cred.tenant_id, cred.documents) as conn:  # both from the verified credential only
            result = graph.run_with_links(cred, conn, tool, parsed)  # write + its graph links, one tx
            if violations:  # the tool swallowed the error; still roll back and fail the call
                raise SandboxViolation(f"sandbox blocked {violations[0]}")
    except ValidationFailed as exc:
        return {"ok": False, "kind": "validation_failed", "reason": str(exc)}
    except MemoryError:
        raise
    except Exception as exc:
        if violations:
            return {"ok": False, "kind": "blocked", "reason": f"sandbox blocked {violations[0]}"[:500]}
        return {"ok": False, "kind": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]}
    return {"ok": True, "result": result}


def main() -> int:
    # Keep the protocol channel private: anything the tool prints goes to stderr instead.
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    tools = load_tools()  # imported before limits, while the worker waits for its one request
    endpoints = db_endpoints(os.environ["DATABASE_URL"])
    out_of_memory = (json.dumps({"ok": False, "kind": "memory", "reason": "memory limit exceeded"}) + "\n").encode()

    line = sys.stdin.readline()
    if not line:
        return 0  # a pre-started spare that was never used
    try:
        request = json.loads(line)
        apply_limits(request.get("limits") or {} if isinstance(request, dict) else {})
        response = handle(request, tools, endpoints)
    except MemoryError:
        os.write(out.fileno(), out_of_memory)
        os._exit(EXIT_MEMORY)
    except Refused as exc:
        response = {"ok": False, "kind": "refused", "reason": str(exc)[:500]}
    except Exception as exc:  # a malformed request
        response = {"ok": False, "kind": "refused", "reason": f"bad request: {type(exc).__name__}"}
    try:
        out.write(json.dumps(response, default=str) + "\n")
        out.flush()
    except MemoryError:
        os.write(out.fileno(), out_of_memory)
        os._exit(EXIT_MEMORY)
    sys.stderr.flush()
    os._exit(0)  # single-use: skip interpreter teardown, which costs more than the call itself


if __name__ == "__main__":
    sys.exit(main())
