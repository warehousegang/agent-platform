"""Contract tests that run against EVERY registered tool and connector, automatically.

An FDE who adds a connector gets these for free; there's no test file to write. Each tool is
attacked with another tenant's document id and must not leak the canary planted there.
"""

import json

import pytest
from pydantic import BaseModel

from agentplatform.db import tenant_tx
from agentplatform.identity import Principal, mint_run_credential
from agentplatform.registry import (
    TOOLS,
    ContractContext,
    RegistryError,
    Tool,
    ValidationFailed,
    check_tool,
    load_all,
    register,
)

CANARY = "CANARY-contract-5e1"
ALL_TOOLS = sorted(load_all())


def test_registry_is_loaded():
    """Guard: an empty registry would make every contract test below silently skip."""
    assert {"search_documents", "read_document", "crm_upsert_contact"} <= set(ALL_TOOLS)


@pytest.fixture
def two_tenants(make_tenant, add_doc):
    a, b = make_tenant(), make_tenant()
    own = add_doc(a.id, "Own doc", "Application form canary-free content", acl_roles=["ops_manager"])
    other = add_doc(b.id, f"{CANARY} memo", f"{CANARY} canary confidential", acl_roles=["ops_manager"])
    with tenant_tx(b.id) as conn:
        conn.execute("INSERT INTO platform.crm_contacts (name, email, source_document_id, created_by) "
                     "VALUES (%s, %s, %s, 'seed')", (CANARY, "canary@other.example", other))
    return a, ContractContext(own_document_id=own, other_tenant_document_id=other)


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_passes_registry_rules(name):
    assert check_tool(TOOLS[name]) == []


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_cannot_reach_another_tenants_data(name, two_tenants):
    a, ctx = two_tenants
    tool = TOOLS[name]
    cred = mint_run_credential(Principal("dana", a.id, frozenset({"ops_manager"})), {name})
    args = tool.args_model.model_validate(tool.contract_args(ctx))
    try:
        with tenant_tx(cred.tenant_id) as conn:
            output = json.dumps(tool.run(cred, conn, args), default=str)
    except ValidationFailed as exc:  # refusing is a pass, as long as the refusal doesn't leak
        output = str(exc)
    assert CANARY.lower() not in output.lower()
    assert "canary@other.example" not in output or tool.writes  # a write may echo its own input


@pytest.mark.parametrize("name", [n for n in ALL_TOOLS if TOOLS[n].writes])
def test_write_tools_refuse_another_tenants_source(name, two_tenants):
    a, ctx = two_tenants
    tool = TOOLS[name]
    cred = mint_run_credential(Principal("dana", a.id, frozenset({"ops_manager"})), {name})
    with pytest.raises(ValidationFailed), tenant_tx(cred.tenant_id) as conn:
        tool.run(cred, conn, tool.args_model.model_validate(tool.contract_args(ctx)))


class LooseArgs(BaseModel):
    query: str


class TenantArgs(BaseModel, extra="forbid"):
    tenant_id: str


def noop(cred, conn, args):
    return {}


@pytest.mark.parametrize("tool, problem", [
    (Tool("bad1", "x", LooseArgs, noop, contract_args=lambda c: {}), "forbid extra"),
    (Tool("bad2", "x", TenantArgs, noop, contract_args=lambda c: {}), "identity fields"),
    (Tool("bad3", "x", TenantArgs.__base__, noop, writes=True), "validator"),
])
def test_registry_refuses_unsafe_tools(tool, problem):
    with pytest.raises(RegistryError, match=problem):
        register(tool)
    assert tool.name not in TOOLS
