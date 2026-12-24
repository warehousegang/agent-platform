"""Where tool calls run: in the API process, or in a sandboxed worker process per call.

``TOOL_EXECUTION=worker`` (the default) runs every tool call in a fresh ``agentplatform.worker``
process with a wall-clock kill, memory and CPU limits, no network except the database, a
scrubbed environment and its own temp directory. ``TOOL_EXECUTION=inprocess`` keeps the old
behaviour (tools run inside the API process), for debugging and for comparing the two.

The worker gets only the run credential, the tool name and the arguments. It verifies the
credential itself and takes the tenant from it; see agentplatform/worker.py.

Workers are single-use. To keep the interpreter start and imports (about 0.3 s) off the request
path, ``SANDBOX_PREWARM`` spare workers (default 2) are started ahead of time; each waits, no
tenant bound and no limits applied yet, for its one request. ``SANDBOX_PREWARM=0`` turns that off.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import graph
from .db import tenant_tx
from .identity import RunCredential
from .registry import TOOLS, ValidationFailed

MODES = ("worker", "inprocess")
PACKAGE_PARENT = str(Path(__file__).resolve().parent.parent)
BOOT = "import sys; from agentplatform.worker import main; sys.exit(main())"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_TOOL_SECONDS = 10.0
DEFAULT_TOOL_MEMORY_MB = 256


class ToolStopped(Exception):
    """The sandbox killed or refused a tool call. The run ends as ``failed`` with this reason."""


@dataclass(frozen=True)
class Limits:
    wall_seconds: float = DEFAULT_TOOL_SECONDS
    memory_mb: int = DEFAULT_TOOL_MEMORY_MB

    @classmethod
    def from_budgets(cls, budgets: Any) -> Limits:
        return cls(float(getattr(budgets, "max_tool_seconds", DEFAULT_TOOL_SECONDS)),
                   int(getattr(budgets, "max_tool_memory_mb", DEFAULT_TOOL_MEMORY_MB)))


@dataclass(frozen=True)
class Outcome:
    result: dict
    blocked: bool = False  # the tool tried network, a process or native code; nothing was written


def mode() -> str:
    value = os.environ.get("TOOL_EXECUTION", "worker").strip().lower() or "worker"
    if value not in MODES:
        raise RuntimeError(f"TOOL_EXECUTION must be one of {MODES}, not '{value}'")
    return value


def run_tool(cred: RunCredential, name: str, args: dict, limits: Limits) -> Outcome:
    """Run one allowed tool call. Raises ValidationFailed (write gate) or ToolStopped (sandbox)."""
    if mode() == "inprocess":
        tool = TOOLS[name]
        parsed = tool.args_model.model_validate(args)
        with tenant_tx(cred.tenant_id, cred.documents) as conn:
            return Outcome(graph.run_with_links(cred, conn, tool, parsed))

    request = {"credential": cred.token, "tool": name, "args": args}
    tool = TOOLS.get(name)
    if tool is not None and tool.secret_prefix:
        request["secrets"] = connector_secrets(cred.tenant_id, tool)
    if tool is not None and tool.env:
        request["env"] = {k: os.environ[k] for k in tool.env if k in os.environ}
    response = call_worker({**request,
                            "limits": {"cpu_seconds": int(limits.wall_seconds) + 1,
                                       "memory_mb": limits.memory_mb}},
                           limits.wall_seconds)
    if response.get("ok"):
        return Outcome(response.get("result"))
    kind, reason = response.get("kind"), str(response.get("reason", ""))
    if kind == "validation_failed":
        raise ValidationFailed(reason)
    if kind == "blocked":
        return Outcome({"status": "blocked", "reason": reason}, blocked=True)
    if kind == "error":
        return Outcome({"status": "error", "reason": reason})
    raise ToolStopped(f"refused by the sandbox: {reason}" if kind == "refused" else reason)


def connector_secrets(tenant_id: str, tool) -> dict[str, str]:
    """Only the secret this tenant's config names for this tool, and only if its name has the
    tool's prefix. The worker gets no other secret; the tool still picks and checks it itself."""
    with tenant_tx(tenant_id) as conn:
        row = conn.execute(
            """SELECT coalesce(config->>'kind', 'client') AS kind, config->'connectors'->%s AS c
                 FROM platform.tenants WHERE id = platform.current_tenant()""", (tool.name,)).fetchone()
    settings = (row or {}).get("c") or {}
    name = settings.get("eval_secret" if row and row["kind"] == "eval" else "secret")
    if not name or not name.startswith(tool.secret_prefix) or name not in os.environ:
        return {}  # the tool reports the missing secret cleanly
    return {name: os.environ[name]}


# ---------------------------------------------------------------------------- worker processes

def worker_env() -> dict[str, str]:
    """Only what the worker needs: the runtime DSN and the key to verify run credentials."""
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "SANDBOX_WORKER": "1",
           "DATABASE_URL": os.environ.get("DATABASE_URL", "")}
    if os.environ.get("PLATFORM_SIGNING_SECRET"):
        env["PLATFORM_SIGNING_SECRET"] = os.environ["PLATFORM_SIGNING_SECRET"]
    builtin = {"agentplatform.tools"}
    extra = sorted({t.fn.__module__ for t in TOOLS.values()} - builtin)
    extra = [m for m in extra if not m.startswith("agentplatform.")]
    if extra:  # tool modules registered outside the package (tests, plugins)
        env["SANDBOX_TOOL_MODULES"] = ",".join(extra)
    return env


def _python_path() -> list[str]:
    return [PACKAGE_PARENT] + [p for p in sys.path if p and os.path.isabs(p) and p != PACKAGE_PARENT]


@dataclass
class _Worker:
    proc: subprocess.Popen
    workdir: str
    key: tuple

    def discard(self) -> None:
        if self.proc.poll() is None:
            _kill(self.proc)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()
        shutil.rmtree(self.workdir, ignore_errors=True)


def _spawn(env: dict[str, str]) -> _Worker:
    workdir = tempfile.mkdtemp(prefix="tool-worker-")
    boot = f"import sys; sys.path[:0] = {_python_path()!r}; " + BOOT
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", boot],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=workdir, env={**env, "HOME": workdir, "TMPDIR": workdir},
        close_fds=True, start_new_session=True)
    return _Worker(proc, workdir, tuple(sorted(env.items())))


def _kill(proc: subprocess.Popen) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)  # the whole process group, in case it forked anyway
    proc.wait()


_lock = threading.Lock()
_spares: list[_Worker] = []


def _take(env: dict[str, str]) -> _Worker:
    key = tuple(sorted(env.items()))
    want = int(os.environ.get("SANDBOX_PREWARM", "2") or 0)
    with _lock:
        for stale in [w for w in _spares if w.key != key or w.proc.poll() is not None]:
            _spares.remove(stale)
            stale.discard()
        worker = _spares.pop(0) if _spares else _spawn(env)
        while len(_spares) < want:
            _spares.append(_spawn(env))
    return worker


@atexit.register
def _shutdown() -> None:
    with _lock:
        while _spares:
            _spares.pop().discard()


def call_worker(request: dict, wall_seconds: float) -> dict:
    """Send one request to a fresh worker; kill it at ``wall_seconds``. Raises ToolStopped."""
    worker = _take(worker_env())
    started = time.monotonic()
    try:
        try:
            out, err = worker.proc.communicate(json.dumps(request).encode() + b"\n", timeout=wall_seconds)
        except subprocess.TimeoutExpired:
            _kill(worker.proc)
            raise ToolStopped(f"killed by the sandbox: time limit {wall_seconds:g}s exceeded") from None
        code = worker.proc.returncode
        elapsed = time.monotonic() - started
        if code == 3:  # worker.EXIT_MEMORY
            raise ToolStopped("killed by the sandbox: memory limit exceeded")
        if code is not None and code < 0:
            sig = signal.Signals(-code).name
            what = "CPU time limit exceeded" if sig == "SIGXCPU" else f"worker died with {sig}"
            raise ToolStopped(f"killed by the sandbox: {what} after {elapsed:.1f}s")
        if len(out) > MAX_RESPONSE_BYTES:
            raise ToolStopped("stopped by the sandbox: response too large")
        try:
            return json.loads(out.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
            raise ToolStopped(f"worker failed (exit {code}): {tail[0][:300]}") from None
    finally:
        worker.discard()
