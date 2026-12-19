"""The tool registry: every tool and connector an agent can call, with the metadata FDEs need.

A tool is registered once and reused by every client that enables it in config. Registration
enforces the platform's rules up front, so a tool that breaks them can't be loaded at all:

* Arguments are a Pydantic model with ``extra="forbid"`` and no identity fields (tenant, user).
* A tool that writes must have a deterministic ``validator`` that runs before the write.
* Every tool supplies ``contract_args``, so the contract harness (tests/test_tool_contracts.py)
  can attack it with another tenant's data automatically.

``status`` is how field patterns become platform primitives: an FDE ships a connector as
``experimental`` for one client; once it's proven, the platform team promotes it to ``stable``
with ``agentplatform tool promote``. Promotion is a durable, append-only record in the database
(see promotion.py), not an edit to this field, so code can only declare a connector experimental.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

from .identity import RunCredential

IDENTITY_FIELDS = {"tenant", "tenant_id", "user", "user_id", "as_user", "org", "org_id"}


class ValidationFailed(Exception):
    """A proposed write failed the deterministic gate. Nothing was written."""


class RegistryError(Exception):
    pass


@dataclass(frozen=True)
class ContractContext:
    """What the contract harness hands a tool so it can build attack arguments."""

    own_document_id: str
    other_tenant_document_id: str


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[RunCredential, Any, BaseModel], dict]
    writes: bool = False
    validator: Callable[[RunCredential, Any, BaseModel], None] | None = None
    owner: str = "platform"
    status: Literal["experimental", "stable"] = "stable"
    contract_args: Callable[[ContractContext], dict] | None = field(default=None, compare=False)
    # Connectors that call a client system: the required prefix of the per-client secret's name.
    secret_prefix: str | None = None
    # Connectors only: the base URLs this tool may reach. The sandbox worker opens the network to
    # these hosts, for this one call, and to nothing else (ADR 0007). Read at call time.
    egress: Callable[[], list[str]] | None = field(default=None, compare=False)
    # Non-secret environment variables the worker passes through to this tool (e.g. a test base URL).
    env: tuple[str, ...] = ()

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": self.args_model.model_json_schema(), "writes": self.writes}

    def run(self, cred: RunCredential, conn, args: BaseModel) -> dict:
        """Validator first (for writes), then the tool, in the same tenant transaction."""
        if self.validator is not None:
            self.validator(cred, conn, args)
        return self.fn(cred, conn, args)


TOOLS: dict[str, Tool] = {}


def check_tool(tool: Tool) -> list[str]:
    problems = []
    if tool.args_model.model_config.get("extra") != "forbid":
        problems.append("args model must forbid extra fields (extra='forbid')")
    names = {k.lower() for k in tool.args_model.model_fields}
    if names & IDENTITY_FIELDS:
        problems.append(f"args may not include identity fields {sorted(names & IDENTITY_FIELDS)}")
    if tool.writes and tool.validator is None:
        problems.append("a tool that writes needs a deterministic validator")
    if tool.contract_args is None:
        problems.append("contract_args is required so the contract harness can test it")
    if tool.status == "stable" and tool.owner != "platform":
        problems.append("only `agentplatform tool promote` makes a connector stable; declare it experimental")
    if not tool.description.strip():
        problems.append("description is required (the model reads it)")
    return problems


def register(tool: Tool) -> Tool:
    problems = check_tool(tool)
    if problems:
        raise RegistryError(f"tool '{tool.name}' can't be registered: " + "; ".join(problems))
    if tool.name in TOOLS and TOOLS[tool.name] is not tool:
        raise RegistryError(f"tool '{tool.name}' is already registered")
    TOOLS[tool.name] = tool
    return tool


def load_all() -> dict[str, Tool]:
    """Import every tool module so the registry is complete."""
    from . import tools  # noqa: F401  (imports connectors too)

    return TOOLS
