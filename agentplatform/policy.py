"""Policy engine: a deterministic decision for every tool call, made outside the model.

The model only proposes. Nothing it writes in a prompt or an argument can widen what a call
is allowed to do, because every input to this decision comes from the verified credential
and the tenant's config, not from the model.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from .config import TenantConfig
from .identity import RunCredential
from .tools import TOOLS

# Arguments that would let a caller pick identity or tenant. Always rejected.
IDENTITY_KEYS = {"tenant", "tenant_id", "user", "user_id", "as_user", "org", "org_id"}


@dataclass(frozen=True)
class Decision:
    allow: bool
    reason: str
    security: bool = False  # a denial that suggests manipulation; the run goes to human review


def decide(cred: RunCredential, cfg: TenantConfig, agent: str, tool: str,
           args: dict[str, Any], now: float | None = None) -> Decision:
    now = time.time() if now is None else now
    if cred.tenant_id != cfg.id:
        return Decision(False, "credential tenant does not match tenant config", security=True)
    if now >= cred.expires_at:
        return Decision(False, "run credential expired")
    if tool not in TOOLS:
        return Decision(False, f"unknown tool '{tool}'")
    if tool not in cred.tools:
        return Decision(False, "tool is outside this run's scope")
    agent_cfg = cfg.agents.get(agent)
    if agent_cfg is None or not agent_cfg.enabled or tool not in agent_cfg.tools:
        return Decision(False, "tool is not enabled for this agent in this tenant")
    if not cred.roles & set(cfg.roles.get(tool, [])):
        return Decision(False, f"user roles {sorted(cred.roles)} may not use {tool}")
    smuggled = IDENTITY_KEYS & {k.lower() for k in args}
    if smuggled:
        return Decision(False, f"arguments may not set identity or tenant: {sorted(smuggled)}", security=True)
    try:
        TOOLS[tool].args_model.model_validate(args)
    except ValidationError as exc:
        return Decision(False, f"invalid arguments: {exc.errors()[0]['msg']}")
    return Decision(True, "allowed")
