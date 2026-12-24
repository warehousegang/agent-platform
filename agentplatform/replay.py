"""Replay a finished run from the audit log (ADR 0014).

The run goes through the same loop as when it was live (``runtime.drive``), but the model's proposals,
the tool results and the clock come from the log. The budgets and the policy engine really run again,
so a replay answers two questions:

* under the rules recorded with the run, does the log add up to what the run reported?
* under the client's rules today, what is the first thing that would be decided differently?

No model or tool is called. ``replay_run`` also makes its transaction read-only.
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from . import fallback, policy, sandbox
from .config import TenantConfig
from .identity import Principal, RunCredential
from .models import Final, ModelError, ModelStep, ToolCall
from .registry import ValidationFailed
from .runtime import drive, read_tenant_config, system_prompt
from .trails import load_trail

RUN_EVENTS = ("run_started", "model_step", "model_fallback", "tool_call", "run_ended")
MODEL_ERROR = "model error: "


class ReplayError(Exception):
    """A run that can't be replayed for this viewer, with the HTTP status that describes it."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _Difference(Exception):
    pass


def replay_run(conn, p: Principal, run_id: str) -> dict:
    """Both replays of one run, for someone who may read its trail."""
    conn.execute("SET TRANSACTION READ ONLY")
    trail = load_trail(conn, p, run_id)
    if trail is None:
        raise ReplayError(404, "run not found")
    run, events = trail
    if run["content_hidden"]:
        raise ReplayError(403, "this run used roles you don't have, so you can't replay it")
    more = conn.execute(
        """SELECT r.roles, e.id, e.context FROM platform.runs r
             JOIN platform.audit_events e ON e.run_id = r.id WHERE r.id = %s""", (run["id"],)).fetchall()
    context = {m["id"]: m["context"] for m in more}
    log = [{**e, "context": context[e["id"]]} for e in events if e["event_type"] in RUN_EVENTS]
    if not log or any(e["context"] is None for e in log):
        raise ReplayError(409, "this run is from before replays were recorded, so it can't be replayed")
    if log[-1]["event_type"] != "run_ended":
        raise ReplayError(409, "this run hasn't finished, so it can't be replayed")

    roles = frozenset(more[0]["roles"])
    user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (run["user_id"],)).fetchone()
    now = read_tenant_config(conn, p.tenant_id)
    then = TenantConfig.model_validate(log[0]["context"]["rules"])
    return {"run_id": run["id"], "recorded": replay(run, log, then, roles),
            "today": replay(run, log, now, roles & frozenset(user["roles"]) if user else None, today=True)}


def replay(run: dict, log: list[dict], cfg: TenantConfig, roles: frozenset[str] | None, today: bool = False) -> dict:
    """One pass over the log. Works on plain data only, so it can't reach a model, a tool or the database."""
    agent, start, ended = run["agent"], log[0], log[-1]
    out: dict[str, Any] = {"same": False, "step": None, "difference": None, "steps": 0, "status": None,
                           "instructions_changed": False}
    if roles is None:
        return {**out, "difference": "the user is no longer registered, so the run wouldn't start"}
    agent_cfg = cfg.agents.get(agent)
    if agent_cfg is None or not agent_cfg.enabled:
        return {**out, "difference": "the agent is no longer enabled, so the run wouldn't start"}
    if today:
        out["instructions_changed"] = system_prompt(cfg, agent) != start["context"]["system"]

    failed_over = next((i for i, e in enumerate(log) if e["event_type"] == "model_fallback"), None)
    model = _RecordedModel([e for e in log if e["event_type"] == "model_step"], ended["reason"] or "",
                           log[failed_over] if failed_over is not None else None,
                           sum(e["event_type"] == "model_step" for e in log[:failed_over or 0]))
    calls = iter([e for e in log if e["event_type"] == "tool_call"])
    clock = iter(ended["context"]["clock"])
    # Never signed, so no tool would accept it. It only tells the policy engine who was asking.
    cred = RunCredential("", run["id"], cfg.id, run["user_id"], roles, frozenset(agent_cfg.tools), expires_at=1)
    current: dict[str, Any] = {}

    def decide(call: ToolCall) -> policy.Decision:
        d = policy.decide(cred, cfg, agent, call.name, call.args, now=0)
        was = current["event"] = next(calls, None)
        if was is None:
            raise _Difference(f"the run would go on to {call.name}, but its log stops here")
        if (d.allow, d.reason) != (was["decision"] == "allow", was["reason"]):
            raise _Difference(f"{call.name} was {_said(was['decision'] == 'allow', was['reason'])}, "
                              f"now {_said(d.allow, d.reason)}")
        return d

    def execute(call: ToolCall) -> sandbox.Outcome:
        was = current["event"]
        kind, result = was["context"]["outcome"], was["result"]
        if kind == "validation_failed":
            raise ValidationFailed(result["reason"])
        if kind == "stopped":
            raise sandbox.ToolStopped(result["reason"])
        return sandbox.Outcome(result, blocked=kind == "blocked")

    def record(**event) -> None:
        if today:  # prices may have changed; only decisions are compared
            return
        was = {"model_step": lambda: model.last, "model_fallback": lambda: model.failure}.get(
            event["event_type"], lambda: current["event"])()
        for key, value in event.items():
            same = _money(value) == _money(was[key]) if key == "cost_usd" else _plain(value) == _plain(was[key])
            if not same:
                name, kind = key.replace("_usd", ""), event["event_type"].replace("_", " ")
                raise _Difference(f"the log's {name} for this {kind} doesn't match what the run's rules give")

    try:
        end = drive(cfg, system=start["context"]["system"], task=start["input"]["task"],
                    tools=start["context"]["tools"], model=model, decide=decide, execute=execute,
                    record=record, elapsed=lambda: next(clock, 0.0),
                    backup=model if fallback.for_agent(cfg, agent) else None)
        reported = {"status": run["status"], "stop reason": run["stop_reason"]}
        reached = {"status": end.status, "stop reason": end.stop_reason}
        if not today:
            reported |= {"tokens": run["tokens_used"], "cost": _money(run["cost_usd"]),
                         "logged ending": _plain([ended["result"], ended["reason"]])}
            reached |= {"tokens": end.tokens, "cost": _money(end.cost),
                        "logged ending": _plain([{"status": end.status, "output": end.output}, end.stop_reason])}
        for key, value in reported.items():
            if reached[key] != value:
                raise _Difference(f"{key} was {value}, now {reached[key]}")
        if model.used < len(model.steps) or next(calls, None) is not None:
            raise _Difference("the log goes on after the run ends")
    except _Difference as exc:
        return {**out, "step": model.used, "difference": str(exc), "steps": model.used}
    return {**out, "same": True, "steps": end.steps, "status": end.status}


class _RecordedModel:
    """Proposes what the real model proposed, in order, and then what the fallback did if it took over."""

    name = "replay"

    def __init__(self, steps: list[dict], ending: str, failure: dict | None = None, failed_after: int = 0):
        self.steps, self.ending, self.used = steps, ending, 0
        self.failure, self.failed_after, self.failed = failure, failed_after, False

    @property
    def last(self) -> dict:
        return self.steps[self.used - 1]

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        if self.failure is not None and not self.failed and self.used == self.failed_after:
            self.failed = True
            raise ModelError(self.failure["reason"])
        if self.used == len(self.steps):
            if self.ending.startswith(MODEL_ERROR):
                raise ModelError(self.ending[len(MODEL_ERROR):])
            raise _Difference("the run would go on, but its log stops here")
        self.used += 1
        c = self.last["context"]
        proposed = c["proposed"]
        action = Final(proposed["final"]) if "final" in proposed else ToolCall(proposed["tool"], proposed["args"])
        return ModelStep(action, c["input_tokens"], c["output_tokens"])


def _said(allow: bool, reason: str) -> str:
    return "allowed" if allow else f"denied ({reason})"


def _plain(value: Any) -> Any:
    """As it reads back from the log."""
    return json.loads(json.dumps(value, default=str))


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.000001"), ROUND_HALF_UP)
