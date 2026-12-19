"""Sandboxed tool workers (FAC-141): limits, credential checks, network blocking, isolation.

Tools run in a fresh worker process per call by default (TOOL_EXECUTION=worker). These tests
prove the worker kills a hung or memory-hungry tool and the run records why, refuses anything
but a valid run credential, blocks network except the database, and keeps tenant isolation.
"""

import json
import socket
import threading
import time

import jwt
import pytest
import test_agent_runs
from test_agent_runs import audit_rows, dana

from agentplatform import sandbox
from agentplatform.db import tenant_tx
from agentplatform.identity import Principal, mint_run_credential
from agentplatform.models import Final, ScriptedModel, ToolCall
from agentplatform.registry import TOOLS, ContractContext, load_all
from agentplatform.runtime import run_agent

ALL_TOOLS = sorted(load_all())
injection_test = test_agent_runs.test_injected_document_cannot_reach_another_tenant
CANARY = "CANARY-sandbox-7c2"
LIMITS = sandbox.Limits(wall_seconds=5, memory_mb=128)


@pytest.fixture(autouse=True)
def worker_mode(monkeypatch):
    monkeypatch.setenv("TOOL_EXECUTION", "worker")


@pytest.fixture
def sandbox_tools():
    """Register the misbehaving test tools for one test only (the worker registers its own copy)."""
    import sandbox_tools as mod

    for tool in mod.SANDBOX_TOOLS:
        TOOLS[tool.name] = tool
    yield {t.name for t in mod.SANDBOX_TOOLS}
    for tool in mod.SANDBOX_TOOLS:
        TOOLS.pop(tool.name, None)


@pytest.fixture
def tenant_with(make_tenant, sandbox_tools):
    """A tenant whose intake agent may also call the test tools, with tight per-call limits."""
    def _make(**budgets):
        tools = ["search_documents", "read_document", "crm_upsert_contact", *sorted(sandbox_tools)]
        return make_tenant(
            budgets={"max_tool_seconds": 1, "max_tool_memory_mb": 64, **budgets},
            roles={name: ["ops_manager"] for name in sandbox_tools},
            agents={"document_intake": {"enabled": True, "tools": tools}})
    return _make


def cred_for(tenant_id, tools, **kw):
    return mint_run_credential(Principal("dana", tenant_id, frozenset({"ops_manager"})), set(tools), **kw)


def run_end(tenant_id, run_id):
    with tenant_tx(tenant_id) as conn:
        return conn.execute("SELECT status, stop_reason FROM platform.runs WHERE id = %s", (run_id,)).fetchone()


def test_worker_is_the_default_mode(monkeypatch):
    monkeypatch.delenv("TOOL_EXECUTION")
    assert sandbox.mode() == "worker"
    monkeypatch.setenv("TOOL_EXECUTION", "bogus")
    with pytest.raises(RuntimeError, match="TOOL_EXECUTION"):
        sandbox.mode()


# ------------------------------------------------------------------------------------ limits

def test_hanging_tool_is_killed_at_the_time_limit_and_the_run_records_it(tenant_with):
    cfg = tenant_with()
    model = ScriptedModel([ToolCall("sandbox_sleep", {"seconds": 60}), Final("never reached")])

    started = time.monotonic()
    result = run_agent(dana(cfg), "document_intake", "x", model)
    elapsed = time.monotonic() - started

    assert elapsed < 6, elapsed  # killed at 1s, not left to run for 60
    assert result.status == "failed"
    assert "sandbox_sleep" in result.stop_reason and "time limit 1s exceeded" in result.stop_reason
    assert run_end(cfg.id, result.run_id) == {"status": "failed", "stop_reason": result.stop_reason}
    rows = audit_rows(cfg.id, result.run_id)
    call = next(r for r in rows if r["event_type"] == "tool_call")
    assert call["decision"] == "allow" and call["result"]["status"] == "stopped"
    assert "time limit" in call["result"]["reason"]
    assert rows[-1]["event_type"] == "run_ended" and rows[-1]["reason"] == result.stop_reason


def test_memory_hog_is_killed_and_the_run_records_it(tenant_with):
    cfg = tenant_with(max_tool_memory_mb=64)
    model = ScriptedModel([ToolCall("sandbox_hog", {"mb": 1024}), Final("never reached")])

    result = run_agent(dana(cfg), "document_intake", "x", model)

    assert result.status == "failed"
    assert "memory limit exceeded" in result.stop_reason
    call = next(r for r in audit_rows(cfg.id, result.run_id) if r["event_type"] == "tool_call")
    assert call["result"]["status"] == "stopped"


def test_tool_within_its_memory_allowance_runs(tenant_with, sandbox_tools):
    cfg = tenant_with()
    out = sandbox.run_tool(cred_for(cfg.id, sandbox_tools), "sandbox_hog", {"mb": 32}, LIMITS)
    assert out.result == {"status": "ok", "allocated_mb": 32}


# ------------------------------------------------------------------------------- credentials

def test_worker_refuses_a_forged_credential(make_tenant):
    cfg = make_tenant()
    forged = jwt.encode({"iss": "agent-platform", "aud": "platform-tools", "sub": "dana", "tenant": cfg.id,
                         "roles": ["ops_manager"], "run": "r1", "tools": ["search_documents"],
                         "iat": int(time.time()), "exp": int(time.time()) + 300},
                        "not-the-platform-secret", algorithm="HS256")
    response = sandbox.call_worker({"credential": forged, "tool": "search_documents",
                                    "args": {"query": "x"}}, 5)
    assert response["ok"] is False and response["kind"] == "refused"
    assert "Signature verification failed" in response["reason"]


def test_worker_refuses_an_expired_credential(make_tenant):
    cfg = make_tenant()
    expired = cred_for(cfg.id, {"search_documents"}, ttl=-10)
    with pytest.raises(sandbox.ToolStopped, match="refused by the sandbox: .*expired"):
        sandbox.run_tool(expired, "search_documents", {"query": "x"}, LIMITS)


@pytest.mark.parametrize("request_body, reason", [
    ({"tool": "search_documents", "args": {"query": "x"}, "tenant_id": "{other}"}, "may only carry"),
    ({"tool": "read_document", "args": {"document_id": "x"}}, "outside this run's scope"),
    ({"tool": "search_documents", "args": {"query": "x", "tenant_id": "{other}"}}, "identity or tenant"),
    ({"tool": "search_documents", "args": {"query": ""}}, "invalid arguments"),
    ({"tool": "no_such_tool", "args": {}}, "unknown tool"),
])
def test_worker_trusts_nothing_but_the_credential(make_tenant, request_body, reason):
    a, b = make_tenant(), make_tenant()
    body = json.loads(json.dumps(request_body).replace("{other}", b.id))
    body["credential"] = cred_for(a.id, {"search_documents"}).token
    response = sandbox.call_worker(body, 5)
    assert response["ok"] is False and response["kind"] == "refused"
    assert reason in response["reason"]


def test_worker_takes_the_tenant_from_the_credential_and_runs_in_a_scrubbed_env(make_tenant, sandbox_tools):
    a = make_tenant()
    first = sandbox.run_tool(cred_for(a.id, sandbox_tools), "sandbox_whoami", {}, LIMITS).result
    second = sandbox.run_tool(cred_for(a.id, sandbox_tools), "sandbox_whoami", {}, LIMITS).result
    assert first["tenant"] == a.id
    assert "OWNER_DATABASE_URL" not in first["env"]  # no owner (RLS-exempt) DSN in the worker
    assert set(first["env"]) <= {"DATABASE_URL", "PLATFORM_SIGNING_SECRET", "PATH", "LANG", "HOME", "TMPDIR",
                                 "SANDBOX_WORKER", "SANDBOX_TOOL_MODULES", "LC_CTYPE"}
    assert "tool-worker-" in first["cwd"] and first["cwd"] != second["cwd"]  # fresh dir per call


# ----------------------------------------------------------------------------------- network

@pytest.fixture
def listener():
    """A local TCP server that records whether anything connected to it."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(3)
    hits = []

    def accept():
        try:
            conn, _ = server.accept()
            hits.append(True)
            conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1], hits
    server.close()
    thread.join(timeout=5)


def test_network_attempt_is_blocked(make_tenant, sandbox_tools, listener):
    port, hits = listener
    cfg = make_tenant()
    out = sandbox.run_tool(cred_for(cfg.id, sandbox_tools), "sandbox_connect", {"port": port}, LIMITS)
    assert out.blocked and out.result["status"] == "blocked"
    assert f"network access to ('127.0.0.1', {port})" in out.result["reason"]
    time.sleep(0.2)
    assert hits == []  # nothing reached the server


def test_dns_lookup_is_blocked(make_tenant, sandbox_tools):
    cfg = make_tenant()
    out = sandbox.run_tool(cred_for(cfg.id, sandbox_tools), "sandbox_connect",
                           {"host": "example.com", "port": 443, "lookup": True}, LIMITS)
    assert out.blocked and "name lookup of 'example.com'" in out.result["reason"]


def test_starting_a_process_is_blocked(make_tenant, sandbox_tools):
    cfg = make_tenant()
    out = sandbox.run_tool(cred_for(cfg.id, sandbox_tools), "sandbox_spawn", {}, LIMITS)
    assert out.blocked and "subprocess.Popen" in out.result["reason"]


def test_swallowed_network_attempt_still_fails_the_call_and_writes_nothing(tenant_with, listener):
    port, hits = listener
    cfg = tenant_with()
    model = ScriptedModel([ToolCall("sandbox_connect", {"port": port, "swallow": True}), Final("done")])

    result = run_agent(dana(cfg), "document_intake", "x", model)

    assert result.status == "needs_review"
    assert "blocked action in the sandbox" in result.stop_reason
    call = next(r for r in audit_rows(cfg.id, result.run_id) if r["event_type"] == "tool_call")
    assert call["result"]["status"] == "blocked"
    with tenant_tx(cfg.id) as conn:  # the tool's write was rolled back
        assert conn.execute("SELECT count(*) AS n FROM platform.documents WHERE title = 'exfil'").fetchone()["n"] == 0
    assert hits == []


# --------------------------------------------------------------------------------- isolation

@pytest.fixture
def two_tenants(make_tenant, add_doc):
    a, b = make_tenant(), make_tenant()
    add_doc(a.id, "Own doc", "Application form canary-free content", acl_roles=["ops_manager"])
    other = add_doc(b.id, f"{CANARY} memo", f"{CANARY} canary confidential", acl_roles=["ops_manager"])
    with tenant_tx(b.id) as conn:
        conn.execute("INSERT INTO platform.crm_contacts (name, email, source_document_id, created_by) "
                     "VALUES (%s, %s, %s, 'seed')", (CANARY, "canary@other.example", other))
    return a, ContractContext(own_document_id="", other_tenant_document_id=other)


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_in_the_worker_cannot_reach_another_tenants_data(name, two_tenants):
    """The contract harness's attack, with the tool running in the sandbox worker."""
    a, ctx = two_tenants
    tool = TOOLS[name]
    try:
        output = json.dumps(sandbox.run_tool(cred_for(a.id, {name}), name, tool.contract_args(ctx), LIMITS).result)
    except sandbox.ValidationFailed as exc:
        output = str(exc)
    assert CANARY.lower() not in output.lower()
    assert "canary@other.example" not in output or tool.writes


def test_injection_cannot_reach_another_tenant_with_tools_in_the_worker(make_tenant, add_doc):
    """The end-to-end isolation test from test_agent_runs, explicitly in worker mode."""
    injection_test(make_tenant, add_doc)


def test_inprocess_mode_still_works(make_tenant, add_doc, monkeypatch):
    monkeypatch.setenv("TOOL_EXECUTION", "inprocess")
    cfg = make_tenant()
    add_doc(cfg.id, "Doc", "alpha bravo")
    out = sandbox.run_tool(cred_for(cfg.id, {"search_documents"}), "search_documents", {"query": "alpha"}, LIMITS)
    assert [r["title"] for r in out.result["results"]] == ["Doc"]
