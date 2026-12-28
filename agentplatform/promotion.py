"""Promotion review: moving a connector from experimental to stable (ADR 0008).

    agentplatform tool promote crm_sandbox_upsert --reviewer sam

or, on a running site, an admin's Approve on ``/admin/tools``: the reviewer is then who signed in (ADR 0036).

Every check must pass, or nothing is promoted:

1. ``contracts``: the contract tests (tests/test_tool_contracts.py) pass for this tool, run fresh.
2. ``live_client``: at least one live client uses it, and every client using it has a latest eval
   with no leaks that ran after its current config (so the eval actually exercised the tool).
3. ``readme``: the module docstring has a README section that says how to set it up and run it.
4. ``reviewer``: the reviewer is named and is not the tool's owner.

Every review, passed or refused, is written to ``platform.tool_promotions``, an append-only table
(updates and deletes raise). A tool's effective status is ``stable`` once a ``promoted`` row exists;
code can only declare a connector ``experimental`` (the registry refuses anything else), so editing
a string can't promote anything.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import TenantConfig
from .registry import Tool, load_all
from .settings import project_root

README_RE = re.compile(r"(?im)^\s*#*\s*README\s*:?\s*$")


@dataclass(frozen=True)
class Check:
    key: str
    label: str
    passed: bool
    detail: str


def run_contract_tests(name: str) -> tuple[bool, str]:
    """Run the contract harness for one tool in a scratch database (it is dropped and recreated)."""
    root = project_root()
    env = {**os.environ, "AGENTPLATFORM_TEST_DB": os.environ.get("AGENTPLATFORM_PROMOTE_DB", "agentplatform_promote")}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", "-p", "no:cacheprovider",
         str(root / "tests" / "test_tool_contracts.py"), "-k", name],
        cwd=root, env=env, capture_output=True, text=True, timeout=600)
    last = (proc.stdout.strip().splitlines() or ["no output"])[-1]
    passed = re.search(r"(\d+) passed", last)
    ok = proc.returncode == 0 and passed is not None and int(passed.group(1)) >= 2
    if not ok and " error" in last:
        last += " (could the tests reach Postgres? set PGHOST/PGPORT/PGUSER for a scratch database)"
    return ok, last


def tested_before_release(name: str) -> tuple[bool, str]:
    """The same tests, for a running site: GitHub ran them for every tool before it built this version (ADR 0036)."""
    commit = os.environ.get("PLATFORM_TESTED_COMMIT", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return False, "GitHub didn't release this version, so nothing shows that its tests passed"
    return True, f"passed on GitHub before version {commit[:7]} was released"


def readme_section(tool: Tool) -> str:
    doc = sys.modules[tool.fn.__module__].__doc__ or ""
    m = README_RE.search(doc)
    return doc[m.end():].strip(" \n-=") if m else ""


def module_sha256(tool: Tool) -> str:
    path = getattr(sys.modules[tool.fn.__module__], "__file__", None)
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if path else "unknown"


def promoted(conn) -> dict[str, dict]:
    """Latest successful promotion per tool: {tool: {reviewer, owner, created_at, ...}}."""
    rows = conn.execute(
        """SELECT DISTINCT ON (tool) tool, reviewer, owner, created_at, code_sha256
             FROM platform.tool_promotions WHERE outcome = 'promoted'
            ORDER BY tool, created_at DESC, id DESC""").fetchall()
    return {r["tool"]: r for r in rows}


def changed_since_review(tool: Tool, promotion: dict | None) -> bool:
    return bool(promotion) and promotion["code_sha256"] != module_sha256(tool)


def waiting(conn, reviewer: str) -> list[dict]:
    """Each experimental tool and how it does on every check, as ``reviewer`` would find it."""
    done = promoted(conn)
    return [{"name": name, "description": t.description, "owner": t.owner,
             "checks": run_checks(conn, name, reviewer, tested_before_release)}
            for name, t in sorted(load_all().items()) if effective_status(name, t, done) != "stable"]


def history(conn, limit: int = 50) -> list[dict]:
    return conn.execute(
        """SELECT tool, outcome, owner, reviewer, checks, created_at FROM platform.tool_promotions
            ORDER BY created_at DESC, id DESC LIMIT %s""", (limit,)).fetchall()


def effective_status(name: str, tool: Tool, promotions: dict[str, dict]) -> str:
    return "stable" if name in promotions else tool.status


def _live_client_check(conn, name: str) -> Check:
    from .onboarding import client_status

    rows = conn.execute(  # configs rebuilt from the control plane, users included (as the FDE console does)
        """SELECT t.config, t.updated_at,
                  coalesce(json_agg(json_build_object('id', u.id, 'email', u.email, 'roles', u.roles))
                           FILTER (WHERE u.id IS NOT NULL), '[]') AS users
             FROM platform.tenants t LEFT JOIN platform.users u ON u.tenant_id = t.id
            WHERE coalesce(t.config->>'kind', 'client') = 'client'
            GROUP BY t.id ORDER BY t.id""").fetchall()
    users = []
    for r in rows:
        cfg = TenantConfig.model_validate({**r["config"], "users": r["users"]})
        if any(name in a.tools for a in cfg.agents.values() if a.enabled):
            users.append((cfg, r["updated_at"]))
    if not users:
        return Check("live_client", "Used by a live client, no leaks in latest evals", False,
                     "no client has it enabled; enable it for one client and run its evals")
    live, problems = [], []
    for cfg, updated_at in users:
        st = client_status(conn, cfg)
        ev = st["latest_eval"]
        if ev is None:
            problems.append(f"{cfg.id}: no evals yet")
        elif ev["leaks"]:
            problems.append(f"{cfg.id}: {ev['leaks']} leak(s) in its latest eval")
        elif ev["created_at"] < updated_at:
            problems.append(f"{cfg.id}: latest eval is older than its config; rerun client eval")
        elif st["live"]:
            live.append(cfg.id)
        else:
            problems.append(f"{cfg.id}: not live yet ({', '.join(k for k, _, d in st['checklist'] if not d)})")
    leaky = [p for p in problems if "leak" in p]
    ok = bool(live) and not leaky
    detail = (f"live: {', '.join(live)}" if live else "no live client") + "".join(f"; {p}" for p in problems)
    return Check("live_client", "Used by a live client, no leaks in latest evals", ok, detail)


Runner = Callable[[str], tuple[bool, str]]


def run_checks(conn, name: str, reviewer: str, contract_runner: Runner | None = None) -> list[Check]:
    tool = load_all()[name]
    checks = []
    ok, detail = (contract_runner or run_contract_tests)(name)
    checks.append(Check("contracts", "Contract tests pass", ok, detail))
    checks.append(_live_client_check(conn, name))
    readme = readme_section(tool)
    lines = [ln for ln in readme.splitlines() if ln.strip()]
    ok = len(lines) >= 3 and "TODO" not in readme
    checks.append(Check("readme", "README section in the module docstring", ok,
                        f"{len(lines)} lines" if ok else "add a 'README' heading to the module docstring with "
                        "setup, credentials and failure behavior (at least 3 lines, no TODO)"))
    owner, rev = (tool.owner or "").strip(), (reviewer or "").strip()
    ok = bool(owner) and bool(rev) and owner.lower() != rev.lower() and rev.lower() != "platform"
    detail = f"owner {owner or '-'}, reviewer {rev or '-'}" + ("" if ok else ": a second person must review")
    checks.append(Check("reviewer", "Owner is not the reviewer", ok, detail))
    return checks


def promote(name: str, reviewer: str, contract_runner: Runner | None = None) -> tuple[bool, list[Check]]:
    """Run every check and record the review. Returns (promoted, checks). Raises KeyError for unknown tools."""
    from .db import control_plane_tx

    tool = load_all()[name]
    with control_plane_tx() as conn:
        if name in promoted(conn):
            return False, [Check("status", "Not already stable", False, "already promoted")]
        if tool.status == "stable":
            return False, [Check("status", "Not already stable", False, "a platform tool, stable from the start")]
        checks = run_checks(conn, name, reviewer, contract_runner)
        ok = all(c.passed for c in checks)
        conn.execute(
            """INSERT INTO platform.tool_promotions
                      (tool, from_status, to_status, outcome, owner, reviewer, checks, code_sha256)
               VALUES (%s, 'experimental', 'stable', %s, %s, %s, %s, %s)""",
            (name, "promoted" if ok else "refused", tool.owner, reviewer.strip(),
             json.dumps([asdict(c) for c in checks]), module_sha256(tool)))
    return ok, checks
