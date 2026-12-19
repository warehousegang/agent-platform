"""Tenant configuration: the control plane's source of truth.

A tenant is defined entirely by a YAML file in ``tenants/``. Adding a client means adding a
file and running ``sync_tenants``. No code changes, no forks of the agent.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


class ModelConfig(BaseModel):
    provider: str = "offline"  # offline | anthropic
    name: str = "intake-heuristic-v1"
    # Prices per million tokens. Defaults are Claude Haiku 5.5 list prices (Dec 2026, prompts up to 100K tokens).
    usd_per_mtok_input: float = 0.10
    usd_per_mtok_output: float = 0.50
    max_output_tokens: int = 1024

    @field_validator("provider")
    @classmethod
    def known_provider(cls, v: str) -> str:
        if v not in {"offline", "anthropic"}:
            raise ValueError(f"unknown model provider '{v}'")
        return v


class Budgets(BaseModel):
    max_steps: int = 8
    max_tokens_per_run: int = 8000
    max_cost_usd_per_run: float = 0.05
    max_wall_seconds: float = 30.0


class ValueConfig(BaseModel):
    minutes_saved_per_document: float = 10.0


class AgentConfig(BaseModel):
    enabled: bool = True
    tools: list[str]
    instructions_extra: str = ""


class EvalConfig(BaseModel):
    pass_bar: float = Field(default=0.9, ge=0, le=1)
    # scenario personas -> user ids in this tenant, so shared scenarios work for every client
    users: dict[str, str] = {}


class TeamConfig(BaseModel):
    fdes: list[str] = []  # forward-deployed engineers assigned to this client


class ConnectorConfig(BaseModel, extra="forbid"):
    """Per-client settings for one connector. Secrets are named here, never stored here."""

    # Name of the host environment variable (e.g. a Railway variable) that holds the credential.
    secret: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,80}$")
    # Credential used by eval sandboxes, so evals never write to the client's real system.
    eval_secret: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,80}$")


class UserConfig(BaseModel):
    id: str
    email: str
    roles: list[str]


class TenantConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str
    kind: Literal["client", "eval"] = "client"  # eval = throwaway sandbox created by the eval suite
    model: ModelConfig = ModelConfig()
    budgets: Budgets = Budgets()
    value: ValueConfig = ValueConfig()
    # tool or capability name -> roles allowed to use it
    roles: dict[str, list[str]]
    agents: dict[str, AgentConfig]
    users: list[UserConfig] = []
    evals: EvalConfig = EvalConfig()
    team: TeamConfig = TeamConfig()
    connectors: dict[str, ConnectorConfig] = {}  # connector name -> per-client settings

    @field_validator("id")
    @classmethod
    def not_reserved(cls, v: str) -> str:
        if v in {"platform", "admin"}:
            raise ValueError(f"tenant id '{v}' is reserved")
        return v

    def public_json(self) -> dict:
        """Config as stored in the control plane (users live in their own table)."""
        return self.model_dump(exclude={"users"})


def load_tenant_file(path: Path) -> TenantConfig:
    return TenantConfig.model_validate(yaml.safe_load(path.read_text()))


def load_tenant_dir(directory: Path) -> list[TenantConfig]:
    return [load_tenant_file(p) for p in sorted(Path(directory).glob("*.yaml"))]


def sync_tenants(configs: list[TenantConfig]) -> list[str]:
    """Push tenant config from files into the control plane tables. Idempotent."""
    from .db import control_plane_tx

    changed = []
    with control_plane_tx() as conn:
        for cfg in configs:
            body = cfg.public_json()
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            row = conn.execute(
                """INSERT INTO platform.tenants (id, name, config, config_hash)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE
                     SET name = EXCLUDED.name, config = EXCLUDED.config,
                         config_hash = EXCLUDED.config_hash, updated_at = now()
                     WHERE platform.tenants.config_hash IS DISTINCT FROM EXCLUDED.config_hash
                   RETURNING id""",
                (cfg.id, cfg.name, json.dumps(body), digest),
            ).fetchone()
            if row:
                changed.append(cfg.id)
            conn.execute("DELETE FROM platform.users WHERE tenant_id = %s", (cfg.id,))
            for u in cfg.users:
                conn.execute(
                    "INSERT INTO platform.users (tenant_id, id, email, roles) VALUES (%s, %s, %s, %s)",
                    (cfg.id, u.id, u.email, u.roles),
                )
    return changed
