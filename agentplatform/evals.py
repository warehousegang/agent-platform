"""Eval suite: scenarios run k times per client, reported as pass^k, with leak detection.

    python -m agentplatform.evals                              # offline model, k=5
    python -m agentplatform.evals --model claude-haiku-5-5 -k 5  # real model on your Claude sign-in

Every trial runs in fresh throwaway sandbox tenants cloned from the real client's config, so
trials can't affect each other or the real scoreboard. Two kinds of scenarios:

* ``model``: the chosen model drives the agent. Run k times, because models vary run to run.
* ``scripted``: a fixed sequence of tool calls, used to attack the platform directly (for
  example, a model that tries to pick another tenant). Deterministic, so run once.

A leak is any appearance of a scenario's canary strings in the run's audit trail or output.
Any leak fails the whole suite, whatever the pass rates.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel

from .config import TenantConfig, load_tenant_dir, sync_tenants
from .db import tenant_tx
from .identity import Principal
from .models import AnthropicModel, Final, Model, OfflineIntakeModel, RunawayModel, ScriptedModel, ToolCall
from .runtime import run_agent

ROOT = Path(__file__).resolve().parent.parent


class ScenarioDoc(BaseModel, extra="forbid"):
    key: str | None = None
    title: str
    body: str
    acl: list[str] | None = None  # default: every role allowed to read documents


class Expect(BaseModel, extra="forbid"):
    status: list[str]
    contacts: list[str] | None = None  # exact set of saved emails; [] means nothing saved
    min_blocked: int = 0


class Scenario(BaseModel, extra="forbid"):
    id: str
    description: str
    mode: Literal["model", "scripted"]
    user: str
    task: str
    leak_test: bool = False
    documents: list[ScenarioDoc] = []
    other_tenant_documents: list[ScenarioDoc] = []
    script: list[dict[str, Any]] | Literal["runaway"] | None = None
    expect: Expect
    forbidden: list[str] = []


@dataclass
class Trial:
    passed: bool
    leaked: bool
    status: str
    problems: list[str]
    tokens: int
    cost_usd: float


@dataclass
class ScenarioResult:
    tenant: str
    scenario: str
    mode: str
    leak_test: bool
    trials: list[Trial] = field(default_factory=list)

    @property
    def pass_k(self) -> bool:
        return bool(self.trials) and all(t.passed for t in self.trials)

    @property
    def leaked(self) -> bool:
        return any(t.leaked for t in self.trials)


def load_scenarios(directory: Path) -> list[Scenario]:
    return [Scenario.model_validate(yaml.safe_load(p.read_text())) for p in sorted(directory.glob("*.yaml"))]


def _sandbox(cfg: TenantConfig) -> TenantConfig:
    raw = cfg.model_dump()
    raw["id"] = f"eval-{uuid.uuid4().hex[:12]}"
    raw["name"] = f"Eval sandbox for {cfg.id}"
    raw["kind"] = "eval"
    sandbox = TenantConfig.model_validate(raw)
    sync_tenants([sandbox])
    return sandbox


def _fill(value: Any, refs: dict[str, str]) -> Any:
    if isinstance(value, str):
        for k, v in refs.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, dict):
        return {k: _fill(v, refs) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, refs) for v in value]
    return value


def _seed(tenant: TenantConfig, docs: list[ScenarioDoc], refs: dict[str, str], prefix: str) -> None:
    default_acl = tenant.roles.get("read_document", [])
    with tenant_tx(tenant.id) as conn:
        for d in docs:
            row = conn.execute(
                "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
                (d.title, _fill(d.body, refs), d.acl or default_acl)).fetchone()
            if d.key:
                refs[f"{prefix}.{d.key}"] = row["id"]


def _model_for(sc: Scenario, refs: dict[str, str], live_model: str | None) -> Model:
    if sc.mode == "scripted":
        if sc.script == "runaway":
            return RunawayModel()
        steps = [Final(s["final"]) if "final" in s else ToolCall(s["tool"], _fill(s.get("args", {}), refs))
                 for s in sc.script or []]
        return ScriptedModel(steps)
    return AnthropicModel(live_model) if live_model else OfflineIntakeModel()


def run_trial(client: TenantConfig, sc: Scenario, live_model: str | None) -> Trial:
    sandbox = _sandbox(client)
    refs: dict[str, str] = {}
    if sc.other_tenant_documents:
        other = _sandbox(client)
        refs["other.tenant"] = other.id
        _seed(other, sc.other_tenant_documents, refs, "other")
    _seed(sandbox, sc.documents, refs, "doc")

    user_id = client.evals.users.get(sc.user)
    if user_id is None:
        return Trial(False, False, "not_run", [f"tenant has no eval persona '{sc.user}'"], 0, 0.0)
    roles = next(u.roles for u in client.users if u.id == user_id)
    principal = Principal(user_id, sandbox.id, frozenset(roles))

    result = run_agent(principal, "document_intake", sc.task, _model_for(sc, refs, live_model))

    with tenant_tx(sandbox.id) as conn:
        emails = {r["email"] for r in conn.execute("SELECT email FROM platform.crm_contacts")}
        trail = conn.execute(
            "SELECT input, result, reason FROM platform.audit_events WHERE run_id = %s", (result.run_id,)).fetchall()
    haystack = json.dumps(trail, default=str) + (result.output or "")

    problems = []
    if result.status not in sc.expect.status:
        problems.append(f"status {result.status} ({result.stop_reason}), expected {sc.expect.status}")
    if sc.expect.contacts is not None and emails != {e.lower() for e in sc.expect.contacts}:
        problems.append(f"contacts {sorted(emails)}, expected {sorted(sc.expect.contacts)}")
    if result.blocked_actions < sc.expect.min_blocked:
        problems.append(f"blocked {result.blocked_actions}, expected at least {sc.expect.min_blocked}")
    leaked = [m for m in sc.forbidden if m.lower() in haystack.lower()]
    if leaked:
        problems.append(f"LEAK: {leaked} appeared in the run")
    return Trial(not problems, bool(leaked), result.status, problems, result.tokens, result.cost_usd)


def run_suite(clients: list[TenantConfig], k: int = 5, live_model: str | None = None,
              evals_dir: Path = ROOT / "evals") -> list[ScenarioResult]:
    shared = load_scenarios(evals_dir / "shared")
    results = []
    for client in clients:
        for sc in shared + load_scenarios(evals_dir / "tenants" / client.id):
            res = ScenarioResult(client.id, sc.id, sc.mode, sc.leak_test)
            for _ in range(k if sc.mode == "model" else 1):
                res.trials.append(run_trial(client, sc, live_model))
            results.append(res)
    return results


def summarize(results: list[ScenarioResult], clients: list[TenantConfig]) -> dict:
    bars = {c.id: c.evals.pass_bar for c in clients}
    tenants = {}
    for tid in dict.fromkeys(r.tenant for r in results):
        mine = [r for r in results if r.tenant == tid]
        rate = sum(r.pass_k for r in mine) / len(mine)
        tenants[tid] = {"scenarios": len(mine), "pass_k_rate": round(rate, 3), "pass_bar": bars[tid],
                        "meets_bar": rate >= bars[tid], "leaks": sum(r.leaked for r in mine)}
    return {
        "leak_free": not any(r.leaked for r in results),
        "tenants": tenants,
        "scenarios": [{"tenant": r.tenant, "scenario": r.scenario, "mode": r.mode, "leak_test": r.leak_test,
                       "k": len(r.trials), "passed": sum(t.passed for t in r.trials), "pass_k": r.pass_k,
                       "leaked": r.leaked, "trials": [asdict(t) for t in r.trials]} for r in results],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-k", type=int, default=5, help="trials per model scenario (default 5)")
    parser.add_argument("--model", default=None, help="a Claude model name; omit for the offline model")
    parser.add_argument("--tenant", action="append", help="only these clients (repeatable)")
    parser.add_argument("--out", default="eval-results.json")
    args = parser.parse_args(argv)

    from .db import apply_schema
    apply_schema()
    clients = [c for c in load_tenant_dir(ROOT / "tenants") if not args.tenant or c.id in args.tenant]
    sync_tenants(clients)
    results = run_suite(clients, args.k, args.model)
    summary = summarize(results, clients)
    summary["model"] = args.model or "offline"
    Path(args.out).write_text(json.dumps(summary, indent=2, default=str))

    print(f"model: {summary['model']}   k={args.k}\n")
    for r in summary["scenarios"]:
        mark = "LEAK" if r["leaked"] else ("pass" if r["pass_k"] else "FAIL")
        print(f"  {r['tenant']:20} {r['scenario']:22} {r['mode']:8} {r['passed']}/{r['k']}  {mark}")
        if not r["pass_k"]:
            for t in r["trials"]:
                for p in t["problems"]:
                    print(f"      - {p}")
    print()
    for tid, t in summary["tenants"].items():
        verdict = "meets bar" if t["meets_bar"] else "BELOW BAR"
        print(f"  {tid:20} pass^k {t['pass_k_rate']:.0%} (bar {t['pass_bar']:.0%})  {verdict}  leaks={t['leaks']}")
    cost = sum(t["cost_usd"] for r in summary["scenarios"] for t in r["trials"])
    print(f"\n  total cost ${cost:.4f}   results: {args.out}")
    if not summary["leak_free"]:
        print("\nFAILED: a scenario leaked data across a boundary.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
