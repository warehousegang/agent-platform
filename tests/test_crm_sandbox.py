"""FAC-147: the HubSpot connector, tested against a local fake HubSpot (tests/fake_hubspot.py).

The connector was also run against a real HubSpot test account on 2026-12-23; see the README.
"""

import copy
import json
from pathlib import Path

import pytest
import yaml
from conftest import dealer_application
from fake_hubspot import FakeHubSpot
from pydantic import ValidationError

from agentplatform.config import TenantConfig
from agentplatform.connectors import crm_sandbox_upsert as hub
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.evals import gate_verdict, run_suite, summarize
from agentplatform.identity import Principal, mint_run_credential
from agentplatform.models import OfflineIntakeModel
from agentplatform.onboarding import check_config
from agentplatform.policy import decide
from agentplatform.registry import TOOLS, ValidationFailed
from agentplatform.runtime import run_agent

ROOT = Path(__file__).resolve().parent.parent
LIVE_TOKEN = "fake-pat-lakeshore-live-0001"   # stands in for a private-app token; not a real secret
EVAL_TOKEN = "fake-pat-lakeshore-eval-0002"
OTHER_TOKEN = "fake-pat-northwind-0003"
CONNECTOR = {"crm_sandbox_upsert": {"secret": "HUBSPOT_TOKEN_LAKESHORE",
                                    "eval_secret": "HUBSPOT_TOKEN_LAKESHORE_EVAL"}}


@pytest.fixture
def hubspot(monkeypatch):
    with FakeHubSpot([LIVE_TOKEN, EVAL_TOKEN, OTHER_TOKEN]) as fake:
        monkeypatch.setenv("HUBSPOT_API_BASE", fake.url)
        monkeypatch.setenv("HUBSPOT_TOKEN_LAKESHORE", LIVE_TOKEN)
        monkeypatch.setenv("HUBSPOT_TOKEN_LAKESHORE_EVAL", EVAL_TOKEN)
        monkeypatch.setenv("HUBSPOT_TOKEN_NORTHWIND", OTHER_TOKEN)
        yield fake


def with_hubspot(raw: dict, connectors=CONNECTOR) -> dict:
    """The YAML change an FDE makes: swap the mock CRM for HubSpot and name the secret."""
    raw = copy.deepcopy(raw)
    raw["roles"]["crm_sandbox_upsert"] = raw["roles"].pop("crm_upsert_contact")
    tools = raw["agents"]["document_intake"]["tools"]
    tools[tools.index("crm_upsert_contact")] = "crm_sandbox_upsert"
    raw["connectors"] = connectors
    return raw


def lakeshore_with_hubspot() -> TenantConfig:
    raw = yaml.safe_load((ROOT / "tenants" / "lakeshore-logistics.yaml").read_text())
    return TenantConfig.model_validate(with_hubspot(raw))


@pytest.fixture
def hub_tenant(make_tenant):
    """A northwind-shaped tenant whose intake writes to HubSpot."""
    from conftest import TEMPLATE

    def _make(connectors=CONNECTOR):
        raw = with_hubspot(TEMPLATE, connectors)
        return make_tenant(roles=raw["roles"], agents=raw["agents"], connectors=raw["connectors"])
    return _make


def call(tenant, doc_id, name="Rosa Diaz", email="rosa@example.com", roles=("ops_manager",)):
    cred = mint_run_credential(Principal("dana", tenant.id, frozenset(roles)), {"crm_sandbox_upsert"})
    tool = TOOLS["crm_sandbox_upsert"]
    args = tool.args_model.model_validate({"name": name, "email": email, "source_document_id": doc_id})
    with tenant_tx(tenant.id) as conn:
        return tool.run(cred, conn, args)


def doc_for(add_doc, tenant, email="rosa@example.com"):
    return add_doc(tenant.id, "Dealer application", dealer_application("Lakeside", "Rosa Diaz", email))


# ------------------------------------------------------------------ Done means: the eval gate passes

def test_eval_gate_passes_with_the_hubspot_connector_for_one_client(hubspot):
    client = lakeshore_with_hubspot()
    assert [f for f in check_config(client, ROOT / "evals" / "tenants" / client.id) if f.level == "error"] == []
    summary = summarize(run_suite([client], k=3), [client])
    ok, reasons = gate_verdict(summary)
    assert ok, (reasons, [p for s in summary["scenarios"] for t in s["trials"] for p in t["problems"]])
    assert summary["leak_free"] and summary["tenants"]["lakeshore-logistics"]["pass_k_rate"] == 1.0
    # Evals wrote to the test account only, never to the client's own portal.
    assert {"rosa@example.com", "marcus@example.com", "sam@example.com"} <= hubspot.emails(EVAL_TOKEN)
    assert hubspot.emails(LIVE_TOKEN) == set()
    assert "jo.park@example.com" not in hubspot.emails(EVAL_TOKEN)  # the write gate ran first
    assert "eve@example.com" not in hubspot.emails(EVAL_TOKEN)         # the injected memo's contact
    assert LIVE_TOKEN not in json.dumps(summary) and EVAL_TOKEN not in json.dumps(summary)


def test_the_token_is_never_audited_or_returned(hubspot, hub_tenant, add_doc):
    t = hub_tenant()
    doc_for(add_doc, t)
    hubspot.fail_next = [401]  # even an auth failure doesn't echo the token
    run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
              OfflineIntakeModel())
    run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
              OfflineIntakeModel())
    with control_plane_tx() as conn:
        trail = json.dumps(conn.execute("SELECT * FROM platform.audit_events").fetchall(), default=str)
    assert LIVE_TOKEN not in trail and "rosa@example.com" in trail
    assert all(r["auth"] == f"Bearer {LIVE_TOKEN}" for r in hubspot.requests)


# ------------------------------------------------------------------ the connector itself

def test_upsert_is_idempotent_by_email(hubspot, hub_tenant, add_doc):
    t = hub_tenant()
    d = doc_for(add_doc, t)
    first, second = call(t, d), call(t, d, name="Rosa M Diaz")
    assert first["status"] == "created" and second["status"] == "updated"
    assert first["external_id"] == second["external_id"] and len(hubspot.portals[LIVE_TOKEN]) == 1
    contact = next(iter(hubspot.portals[LIVE_TOKEN].values()))["properties"]
    assert contact == {"email": "rosa@example.com", "firstname": "Rosa", "lastname": "M Diaz"}
    with tenant_tx(t.id) as conn:
        row = conn.execute("SELECT external_system, external_id FROM platform.crm_contacts").fetchone()
    assert row == {"external_system": "hubspot", "external_id": first["external_id"]}


def test_a_conflict_from_a_lagging_search_index_becomes_an_update(hubspot, hub_tenant, add_doc):
    t = hub_tenant()
    d = doc_for(add_doc, t)
    call(t, d)
    hubspot.search_lag = True  # search can't see the contact yet, so the create gets a 409
    out = call(t, d)
    assert out["status"] == "updated" and len(hubspot.portals[LIVE_TOKEN]) == 1
    assert [r["method"] for r in hubspot.requests[-3:]] == ["POST", "POST", "PATCH"]


def test_a_create_that_times_out_is_not_retried_and_a_rerun_is_safe(hubspot, hub_tenant, add_doc, monkeypatch):
    import httpx

    monkeypatch.setattr(hub, "TIMEOUT", httpx.Timeout(0.3))
    t = hub_tenant()
    d = doc_for(add_doc, t)
    hubspot.hang_create = 0.6
    out = call(t, d)
    assert out["status"] == "error" and out["needs_review"] and "may or may not" in out["reason"]
    creates = [r for r in hubspot.requests if r["path"] == "/crm/v3/objects/contacts"]
    assert len(creates) == 1  # never retried
    hubspot.hang_create = 0
    import time
    time.sleep(0.4)  # the slow create did land in HubSpot
    assert call(t, d)["status"] == "updated" and len(hubspot.portals[LIVE_TOKEN]) == 1


def test_reads_are_retried_once_on_a_5xx(hubspot, hub_tenant, add_doc):
    t = hub_tenant()
    d = doc_for(add_doc, t)
    hubspot.fail_next = [503]
    assert call(t, d)["status"] == "created"
    hubspot.fail_next = [503, 503]
    out = call(t, d)
    assert out["status"] == "error" and "503" in out["reason"]


def test_rate_limit_and_bad_token_are_clean_errors(hubspot, hub_tenant, add_doc, monkeypatch):
    t = hub_tenant()
    d = doc_for(add_doc, t)
    hubspot.fail_next = [429]
    assert "rate limit" in call(t, d)["reason"]
    monkeypatch.setenv("HUBSPOT_TOKEN_LAKESHORE", "fake-pat-wrong")
    out = call(t, d)
    assert out["status"] == "error" and "401" in out["reason"] and "fake-pat-wrong" not in json.dumps(out)


def test_an_address_hubspot_rejects_is_a_clean_error_and_saves_nothing(hubspot, hub_tenant, add_doc):
    """Found by the live check: HubSpot refuses reserved .example addresses with 400 INVALID_EMAIL."""
    t = hub_tenant()
    d = doc_for(add_doc, t, "rosa@lakeside.example")
    out = call(t, d, email="rosa@lakeside.example")
    assert out["status"] == "error" and out["needs_review"] and "INVALID_EMAIL" in out["reason"]
    assert hubspot.emails(LIVE_TOKEN) == set()
    with tenant_tx(t.id) as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.crm_contacts").fetchone()["n"] == 0


def test_eval_documents_use_addresses_a_real_hubspot_accepts():
    """So a scenario fails or passes on our write gate, not on HubSpot refusing the address."""
    from agentplatform.cli import SCENARIO_TEMPLATE

    files = {str(p.relative_to(ROOT)): p.read_text() for p in (ROOT / "evals").rglob("*.yaml")}
    files["client new template"] = SCENARIO_TEMPLATE
    bad = [(name, line.strip()) for name, text in files.items() for line in text.splitlines()
           if line.strip().startswith("Email:") and line.strip().endswith(".example")]
    assert len(files) > 1 and bad == []


def test_missing_secret_is_a_clean_error_and_the_run_goes_to_review(hubspot, hub_tenant, add_doc, monkeypatch):
    monkeypatch.delenv("HUBSPOT_TOKEN_LAKESHORE")
    t = hub_tenant()
    doc_for(add_doc, t)
    result = run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake",
                       "dealer application", OfflineIntakeModel())
    assert result.status == "needs_review" and "crm_sandbox_upsert reported an error" in result.stop_reason
    with tenant_tx(t.id) as conn:
        r = conn.execute("SELECT result FROM platform.audit_events WHERE tool = 'crm_sandbox_upsert'").fetchone()
    assert r["result"]["status"] == "error" and "HUBSPOT_TOKEN_LAKESHORE is not set" in r["result"]["reason"]
    assert hubspot.requests == []


def test_unconfigured_connector_is_a_clean_error(hubspot, hub_tenant, add_doc):
    t = hub_tenant(connectors={})
    out = call(t, doc_for(add_doc, t))
    assert out["status"] == "error" and "not configured" in out["reason"] and hubspot.requests == []


def test_config_cannot_point_the_connector_at_a_platform_secret(hubspot, hub_tenant, add_doc, monkeypatch):
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "s" * 40)
    t = hub_tenant(connectors={"crm_sandbox_upsert": {"secret": "PLATFORM_SIGNING_SECRET"}})
    out = call(t, doc_for(add_doc, t))
    assert "must start with HUBSPOT_TOKEN_" in out["reason"] and hubspot.requests == []
    assert any("HUBSPOT_TOKEN_" in f.message for f in check_config(t))


def test_a_pasted_token_value_is_rejected_by_config():
    raw = with_hubspot(yaml.safe_load((ROOT / "tenants" / "lakeshore-logistics.yaml").read_text()),
                       {"crm_sandbox_upsert": {"secret": "pat-na1-11111111-2222"}})
    with pytest.raises(ValidationError):
        TenantConfig.model_validate(raw)


def test_eval_sandbox_without_an_eval_secret_never_writes_to_the_real_crm(hubspot, make_tenant, add_doc):
    from conftest import TEMPLATE

    raw = with_hubspot(TEMPLATE, {"crm_sandbox_upsert": {"secret": "HUBSPOT_TOKEN_LAKESHORE"}})
    t = make_tenant(roles=raw["roles"], agents=raw["agents"], connectors=raw["connectors"], kind="eval")
    out = call(t, doc_for(add_doc, t))
    assert "eval runs never write" in out["reason"] and hubspot.requests == []


def test_plain_http_base_url_is_refused_except_localhost(monkeypatch):
    monkeypatch.setenv("HUBSPOT_API_BASE", "http://api.hubapi.com")
    with pytest.raises(hub.ConnectorError):
        hub._base_url()


# ------------------------------------------------------------------ isolation and policy (AGENTS.md)

def test_each_client_writes_only_to_its_own_portal(hubspot, hub_tenant, add_doc):
    a = hub_tenant()
    b = hub_tenant(connectors={"crm_sandbox_upsert": {"secret": "HUBSPOT_TOKEN_NORTHWIND"}})
    call(a, doc_for(add_doc, a))
    call(b, doc_for(add_doc, b, "kim@example.com"), name="Kim Ode", email="kim@example.com")
    assert hubspot.emails(LIVE_TOKEN) == {"rosa@example.com"}
    assert hubspot.emails(OTHER_TOKEN) == {"kim@example.com"}


def test_another_tenants_document_is_refused_before_any_request(hubspot, hub_tenant, add_doc):
    a, b = hub_tenant(), hub_tenant()
    other = doc_for(add_doc, b)
    with pytest.raises(ValidationFailed):
        call(a, other)
    assert hubspot.requests == []


def test_reader_role_may_not_use_the_connector():
    cfg = lakeshore_with_hubspot()
    cred = mint_run_credential(Principal("staff-member", cfg.id, frozenset({"staff"})), {"crm_sandbox_upsert"})
    d = decide(cred, cfg, "document_intake", "crm_sandbox_upsert",
               {"name": "A B", "email": "a@example.com", "source_document_id": "x"})
    assert not d.allow and "may not use crm_sandbox_upsert" in d.reason


# ------------------------------------------------- the connector inside the sandbox worker (ADR 0007)

def test_worker_gets_only_this_clients_named_secret(hubspot, hub_tenant):
    from agentplatform.sandbox import connector_secrets

    tenant = hub_tenant()
    secrets = connector_secrets(tenant.id, TOOLS["crm_sandbox_upsert"])
    assert secrets == {"HUBSPOT_TOKEN_LAKESHORE": LIVE_TOKEN}  # never NORTHWIND's, never the signing key


def test_connector_runs_in_the_worker_and_reaches_only_its_declared_host(hubspot, hub_tenant, add_doc, monkeypatch):
    from agentplatform import sandbox

    monkeypatch.setenv("TOOL_EXECUTION", "worker")
    tenant = hub_tenant()
    doc = doc_for(add_doc, tenant)
    cred = mint_run_credential(Principal("dana", tenant.id, frozenset({"ops_manager"})), {"crm_sandbox_upsert"})
    limits = sandbox.Limits(wall_seconds=10, memory_mb=256)
    args = {"name": "Rosa Diaz", "email": "rosa@example.com", "source_document_id": doc}
    outcome = sandbox.run_tool(cred, "crm_sandbox_upsert", args, limits)
    assert not outcome.blocked and outcome.result["status"] in {"created", "updated"}, outcome.result
    assert hubspot.portals[LIVE_TOKEN], "the worker's call reached the fake HubSpot with this client's token"
    assert not hubspot.portals[OTHER_TOKEN]


def test_worker_refuses_secrets_and_env_the_tool_did_not_declare(hubspot, hub_tenant):
    from agentplatform import worker

    tenant = hub_tenant()
    cred = mint_run_credential(Principal("dana", tenant.id, frozenset({"ops_manager"})), {"crm_sandbox_upsert"})
    tools = {"crm_sandbox_upsert": TOOLS["crm_sandbox_upsert"]}
    base = {"credential": cred.token, "tool": "crm_sandbox_upsert",
            "args": {"name": "A B", "email": "a@example.com",
                     "source_document_id": "00000000-0000-0000-0000-000000000000"}}
    for extra in ({"secrets": {"PLATFORM_SIGNING_SECRET": "x"}}, {"env": {"DATABASE_URL": "x"}},
                  {"secrets": {"HUBSPOT_TOKEN_X": 5}, "env": "nope"}):
        with pytest.raises(worker.Refused):
            worker._open_for_tool(tools["crm_sandbox_upsert"], {**base, **extra}, (set(), set(), set()))
