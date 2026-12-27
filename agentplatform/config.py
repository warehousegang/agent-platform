"""Tenant configuration: the control plane's source of truth.

A tenant is defined entirely by a YAML file in ``tenants/``. Adding a client means adding a
file and running ``sync_tenants``. No code changes, no forks of the agent.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

# Bedrock names a model by an inference profile: where it may run, then the model. us. stays in the US.
BEDROCK_MODEL = re.compile(r"(us|ca|eu|au|jp|in|global)\.anthropic\.claude-[a-z0-9.:-]+")


class ModelConfig(BaseModel):
    provider: str = "offline"  # offline | anthropic | bedrock
    name: str = "intake-heuristic-v1"
    # Prices per million tokens. Defaults are Claude Haiku 5.5 list prices (Dec 2026, prompts up to 100K tokens).
    usd_per_mtok_input: float = 0.10
    usd_per_mtok_output: float = 0.50
    max_output_tokens: int = 1024
    fallback: Literal["rules"] | None = None  # fixed rules finish the run if the model is down (ADR 0018)

    @field_validator("provider")
    @classmethod
    def known_provider(cls, v: str) -> str:
        if v not in {"offline", "anthropic", "bedrock"}:
            raise ValueError(f"unknown model provider '{v}'")
        return v

    @model_validator(mode="after")
    def bedrock_names_and_prices(self) -> ModelConfig:
        named_for_bedrock = BEDROCK_MODEL.fullmatch(self.name) is not None
        if self.provider == "anthropic" and named_for_bedrock:
            raise ValueError(f"'{self.name}' is a Bedrock model id; set provider: bedrock")
        if self.provider != "bedrock":
            return self
        if not named_for_bedrock:
            raise ValueError(f"'{self.name}' isn't a Bedrock model id, such as us.anthropic.claude-haiku-5-5")
        # Budgets are only as good as the prices they use, so a price that's missing or too low is refused.
        prices = {"usd_per_mtok_input", "usd_per_mtok_output"}
        if self.name.endswith(".claude-haiku-5-5"):  # keeping requests in one part of the world costs 10% more
            low_in, low_out = (0.10, 0.50) if self.name.startswith("global.") else (0.11, 0.55)
            if not prices & self.model_fields_set:
                self.usd_per_mtok_input, self.usd_per_mtok_output = low_in, low_out
            if self.usd_per_mtok_input < low_in or self.usd_per_mtok_output < low_out:
                raise ValueError(f"'{self.name}' costs usd_per_mtok_input: {low_in:.2f} and "
                                 f"usd_per_mtok_output: {low_out:.2f}")
        elif not prices <= self.model_fields_set:
            raise ValueError(f"set usd_per_mtok_input and usd_per_mtok_output for '{self.name}'")
        return self


class Budgets(BaseModel):
    max_steps: int = 8
    max_tokens_per_run: int = 8000
    max_cost_usd_per_run: float = 0.05
    max_wall_seconds: float = 30.0
    max_tool_seconds: float = Field(default=10.0, gt=0)   # per tool call, enforced by the sandbox worker
    max_tool_memory_mb: int = Field(default=256, ge=16)


class ValueConfig(BaseModel):
    """What the value scoreboard assumes for this client. Shown next to every figure that uses it (ADR 0012)."""

    minutes_saved_per_document: float = Field(default=10.0, ge=0)
    # Used for a flagged run when the reviewer gave no time, or nobody has reviewed it yet.
    minutes_per_review: float = Field(default=5.0, ge=0)
    # Where these minutes came from, in words a reader can judge.
    baseline_source: str = Field(default="", max_length=200)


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


ENTITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


class EntityTypeConfig(BaseModel, extra="forbid"):
    """One kind of thing in this client's context graph (company, contact, site, ...)."""

    description: str = ""
    acl_roles: list[str] = Field(min_length=1)  # roles that may see entities of this type
    attributes: list[str] = []  # attribute keys entities of this type may carry; others are dropped

    @field_validator("attributes")
    @classmethod
    def attribute_names(cls, v: list[str]) -> list[str]:
        bad = [a for a in v if not ENTITY_NAME_RE.match(a)]
        if bad:
            raise ValueError(f"attribute names must be lower_snake_case: {bad}")
        return v


class ConnectorConfig(BaseModel, extra="forbid"):
    """Per-client settings for one connector. Secrets are named here, never stored here."""

    # Name of the host environment variable (e.g. a Railway variable) that holds the credential.
    secret: str = Field(pattern=r"^[A-Z][A-Z0-9_]{2,80}$")
    # Credential used by eval sandboxes, so evals never write to the client's real system.
    eval_secret: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,80}$")


class IngestConfig(BaseModel, extra="forbid"):
    """Emails and webhooks that start runs for this client (ADR 0016)."""

    # The NAME of an environment variable holding the client's token. Never the token itself.
    secret: str = Field(pattern=r"^INGEST_TOKEN_[A-Z0-9_]{2,60}$")
    run_as: str  # a user declared below; runs get this user's roles
    agent: str = "document_intake"
    acl_roles: list[str] | None = Field(default=None, min_length=1)  # who may read what arrives; default: every reader
    max_per_hour: int = Field(default=60, ge=1, le=10_000)


class UserConfig(BaseModel):
    id: str
    email: str
    roles: list[str]


def check_provider_url(url: str, what: str = "issuer") -> str:
    """OIDC URLs must be https. Plain http is allowed only on loopback, for local fakes and tests."""
    u = urlsplit(url)
    loopback = u.hostname in {"localhost", "127.0.0.1", "::1"}
    if not u.hostname or not (u.scheme == "https" or (u.scheme == "http" and loopback)):
        raise ValueError(f"{what} must be an https URL (http only on localhost)")
    if u.query or u.fragment or u.username or u.password:
        raise ValueError(f"{what} must not carry a query, fragment or credentials")
    return url


class SSOConfig(BaseModel, extra="forbid"):
    """Sign-in through the client's own identity provider (OIDC). See ADR 0010."""

    issuer: str
    client_id: str = Field(min_length=1, max_length=255)
    # The NAME of an environment variable holding the client secret. Never the secret itself.
    # Left out, no secret is shared: the platform signs, and the provider checks that with /sso/keys (ADR 0025).
    client_secret_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,63}$")
    groups_claim: str = "groups"
    scopes: list[str] = ["openid", "email", "profile"]
    # IdP group -> platform roles. Groups not listed here grant nothing.
    role_map: dict[str, list[str]] = {}

    @field_validator("issuer")
    @classmethod
    def issuer_url(cls, v: str) -> str:
        return check_provider_url(v)

    @field_validator("scopes")
    @classmethod
    def has_openid(cls, v: list[str]) -> list[str]:
        if "openid" not in v:
            raise ValueError("scopes must include openid")
        return v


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
    # context graph: entity type -> who may see it (see docs/adr/0009-enterprise-context-graph.md)
    entity_types: dict[str, EntityTypeConfig] = {}

    @field_validator("entity_types")
    @classmethod
    def entity_type_names(cls, v: dict[str, EntityTypeConfig]) -> dict[str, EntityTypeConfig]:
        bad = [t for t in v if not ENTITY_NAME_RE.match(t)]
        if bad:
            raise ValueError(f"entity type names must be lower_snake_case: {bad}")
        return v

    @model_validator(mode="after")
    def entity_roles_exist(self) -> TenantConfig:
        known = {r for rs in self.roles.values() for r in rs} | {r for u in self.users for r in u.roles}
        for name, et in self.entity_types.items():
            unknown = sorted(set(et.acl_roles) - known)
            if unknown:
                raise ValueError(f"entity type '{name}' uses roles no tool or user has: {unknown}")
        return self

    sso: SSOConfig | None = None
    connectors: dict[str, ConnectorConfig] = {}  # connector name -> per-client settings
    ingest: IngestConfig | None = None

    @model_validator(mode="after")
    def ingest_readers_exist(self) -> TenantConfig:
        unknown = set((self.ingest and self.ingest.acl_roles) or []) - set(self.roles.get("read_document", []))
        if unknown:
            raise ValueError(f"ingest.acl_roles may not read documents: {sorted(unknown)}")
        return self

    @field_validator("id")
    @classmethod
    def not_reserved(cls, v: str) -> str:
        if v in {"platform", "admin"}:
            raise ValueError(f"tenant id '{v}' is reserved")
        return v

    def public_json(self) -> dict:
        """Config as stored in the control plane (users live in their own table)."""
        # sso, ingest and model.fallback are left out when unset, so configs without them hash the same as before
        out = self.model_dump(exclude={"users"} | {k for k in ("sso", "ingest") if getattr(self, k) is None})
        if self.model.fallback is None:
            del out["model"]["fallback"]
        return out


def load_tenant_file(path: Path) -> TenantConfig:
    return TenantConfig.model_validate(yaml.safe_load(path.read_text()))


def load_tenant_dir(directory: Path) -> list[TenantConfig]:
    configs = [load_tenant_file(p) for p in sorted(Path(directory).glob("*.yaml"))]
    check_unique_issuers(configs)
    check_unique_ingest(configs)
    return configs


def _issuer_key(issuer: str) -> str:
    return issuer.rstrip("/").lower()


def check_unique_issuers(configs: list[TenantConfig]) -> None:
    """Each identity provider belongs to exactly one client, because the issuer decides the tenant."""
    seen: dict[str, str] = {}
    for cfg in configs:
        if cfg.sso is None:
            continue
        key = _issuer_key(cfg.sso.issuer)
        if key in seen and seen[key] != cfg.id:
            raise ValueError(f"SSO issuer {cfg.sso.issuer} is used by both '{seen[key]}' and '{cfg.id}'")
        seen[key] = cfg.id


def check_unique_ingest(configs: list[TenantConfig]) -> None:
    """Each client has its own ingest token. A shared one would let a client write into another."""
    seen: dict[str, str] = {}
    for cfg in configs:
        if cfg.ingest and seen.setdefault(cfg.ingest.secret, cfg.id) != cfg.id:
            raise ValueError(f"ingest secret {cfg.ingest.secret} is used by both "
                             f"'{seen[cfg.ingest.secret]}' and '{cfg.id}'")


def config_hash(cfg: TenantConfig) -> str:
    """Tells one version of a client's stored config from another."""
    return hashlib.sha256(json.dumps(cfg.public_json(), sort_keys=True).encode()).hexdigest()


class ClientExists(ValueError):
    pass


def sync_tenants(configs: list[TenantConfig], added_by: str | None = None) -> list[str]:
    """Push tenant config into the control plane tables. Idempotent.

    With ``added_by``, every config must be a new client (ADR 0022): one that exists is refused, never
    replaced, and who added it goes in its audit log in the same transaction.
    """
    from .db import control_plane_tx
    from .staff import staff

    check_unique_issuers(configs)
    if ours := staff():
        for cfg in configs:
            if cfg.sso and _issuer_key(cfg.sso.issuer) == _issuer_key(ours.sso.issuer):
                raise ValueError(f"SSO issuer {cfg.sso.issuer} is the one platform staff use")
    check_unique_ingest(configs)
    changed = []
    with control_plane_tx() as conn:
        for cfg in configs:
            if added_by is not None:
                # One at a time, so two people adding the same id can't both be first.
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('client:' || %s, 0))", (cfg.id,))
                if conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (cfg.id,)).fetchone():
                    raise ClientExists(f"there is already a client with the ID '{cfg.id}'")
            if cfg.sso is not None:
                taken = conn.execute(
                    """SELECT id FROM platform.tenants WHERE id <> %s
                         AND lower(rtrim(config->'sso'->>'issuer', '/')) = %s""",
                    (cfg.id, _issuer_key(cfg.sso.issuer))).fetchone()
                if taken:
                    raise ValueError(f"SSO issuer {cfg.sso.issuer} already belongs to '{taken['id']}'")
            if cfg.ingest is not None:
                taken = conn.execute(
                    "SELECT id FROM platform.tenants WHERE id <> %s AND config->'ingest'->>'secret' = %s",
                    (cfg.id, cfg.ingest.secret)).fetchone()
                if taken:
                    raise ValueError(f"ingest secret {cfg.ingest.secret} already belongs to '{taken['id']}'")
            row = conn.execute(
                """INSERT INTO platform.tenants (id, name, config, config_hash)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE
                     SET name = EXCLUDED.name, config = EXCLUDED.config,
                         config_hash = EXCLUDED.config_hash, updated_at = now()
                     WHERE platform.tenants.config_hash IS DISTINCT FROM EXCLUDED.config_hash
                   RETURNING id""",
                (cfg.id, cfg.name, json.dumps(cfg.public_json()), config_hash(cfg)),
            ).fetchone()
            if row:
                changed.append(cfg.id)
            conn.execute("DELETE FROM platform.users WHERE tenant_id = %s", (cfg.id,))
            for u in cfg.users:
                conn.execute(
                    "INSERT INTO platform.users (tenant_id, id, email, roles) VALUES (%s, %s, %s, %s)",
                    (cfg.id, u.id, u.email, u.roles),
                )
            if added_by is not None:
                conn.execute(
                    """INSERT INTO platform.audit_events (tenant_id, user_id, event_type, result)
                       VALUES (%s, %s, 'client_added', %s)""",
                    (cfg.id, added_by, json.dumps({"config_hash": config_hash(cfg), "users": len(cfg.users)})))
    return changed
