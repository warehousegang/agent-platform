"""FAC-146: a connector can't be promoted while any check fails, and promotions are durable and auditable."""

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from promo_tools import LookupArgs, lookup

from agentplatform import cli, promotion
from agentplatform.api import app
from agentplatform.connectors.mock_crm import upsert_contact
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.evals import record_results, run_suite, summarize
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import OfflineIntakeModel
from agentplatform.registry import TOOLS, RegistryError, Tool, register
from agentplatform.runtime import run_agent

PASS = lambda name: (True, "4 passed in 1.0s")  # noqa: E731  (the real runner is tested below)
FAIL = lambda name: (False, "1 failed, 3 passed in 1.0s")  # noqa: E731


@pytest.fixture
def new_tool():
    """A fresh experimental connector owned by alex, with a README in its module docstring."""
    made = []

    def _make(fn=lookup):
        name = f"promo_{uuid.uuid4().hex[:8]}"
        made.append(register(Tool(name, "Look up a document title.", LookupArgs, fn, owner="alex",
                                  status="experimental",
                                  contract_args=lambda ctx: {"document_id": ctx.other_tenant_document_id})))
        return name
    yield _make
    for t in made:
        TOOLS.pop(t.name, None)


@pytest.fixture
def client_using(make_tenant, add_doc):
    """A client with the tool enabled, a completed run and (optionally) a recorded eval."""
    def _make(tool: str, evals=True, leaks=0):
        cfg = make_tenant(roles={tool: ["ops_manager"]}, agents={"document_intake": {
            "enabled": True, "tools": ["search_documents", "read_document", "crm_upsert_contact", tool]}})
        add_doc(cfg.id, "Dealer application", "Dealer application\nCompany: A\nContact: Jo Park\nEmail: jo@a.example")
        run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                  OfflineIntakeModel())
        if evals:
            summary = summarize(run_suite([cfg], k=1), [cfg])
            summary["model"] = "offline"
            summary["tenants"][cfg.id]["leaks"] = leaks
            record_results(summary, 1)
        return cfg
    return _make


def records(tool):
    with control_plane_tx() as conn:
        return conn.execute("SELECT * FROM platform.tool_promotions WHERE tool = %s ORDER BY id", (tool,)).fetchall()


def failed(checks):
    return [c.key for c in checks if not c.passed]


def test_promotes_when_every_check_passes_and_the_catalog_shows_who_and_when(new_tool, client_using, capsys):
    tool = new_tool()
    client_using(tool)
    ok, checks = promotion.promote(tool, "sam", contract_runner=PASS)
    assert ok and failed(checks) == [], checks
    [rec] = records(tool)
    assert (rec["outcome"], rec["owner"], rec["reviewer"]) == ("promoted", "alex", "sam")
    assert {c["key"] for c in rec["checks"]} == {"contracts", "live_client", "readme", "reviewer"}

    fde = TestClient(app)
    fde.post("/login", data={"token": issue_user_token("alex", "platform", ["fde"])})
    page = fde.get("/fde/catalog").text
    row = page[page.index(f"<code>{tool}</code>"):].split("</tr>")[0]
    assert "stable" in row and "by sam" in row and f"{rec['created_at']:%Y-%m-%d}" in row
    assert "Promotion reviews" in page

    assert cli.main(["catalog"]) == 0
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith(tool))
    assert "stable" in line and "sam" in line
    again, _ = promotion.promote(tool, "sam", contract_runner=PASS)
    assert not again and len(records(tool)) == 1  # promoting twice is refused, not double-recorded


@pytest.mark.parametrize("case, expect_failed", [
    ("contracts_fail", ["contracts"]),
    ("no_client", ["live_client"]),
    ("no_evals", ["live_client"]),
    ("leak_in_latest_eval", ["live_client"]),
    ("no_readme", ["readme"]),
    ("owner_reviews_own_tool", ["reviewer"]),
])
def test_cannot_promote_while_any_check_fails(case, expect_failed, new_tool, client_using):
    tool = new_tool(fn=upsert_contact if case == "no_readme" else lookup)  # mock_crm has no README section
    if case != "no_client":
        client_using(tool, evals=case != "no_evals", leaks=1 if case == "leak_in_latest_eval" else 0)
    reviewer = "Alex" if case == "owner_reviews_own_tool" else "sam"
    ok, checks = promotion.promote(tool, reviewer, contract_runner=FAIL if case == "contracts_fail" else PASS)
    assert not ok and failed(checks) == expect_failed
    [rec] = records(tool)
    assert rec["outcome"] == "refused" and rec["reviewer"] == reviewer  # refusals are on the record too
    with control_plane_tx() as conn:
        assert tool not in promotion.promoted(conn)


def test_one_leaky_client_blocks_promotion_even_if_another_is_live(new_tool, client_using):
    tool = new_tool()
    client_using(tool)
    client_using(tool, leaks=2)
    ok, checks = promotion.promote(tool, "sam", contract_runner=PASS)
    assert not ok and "leak" in next(c.detail for c in checks if c.key == "live_client")


def test_an_eval_older_than_the_config_does_not_count(new_tool, client_using):
    tool = new_tool()
    cfg = client_using(tool)
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.tenants SET updated_at = now() + interval '1 minute' WHERE id = %s", (cfg.id,))
    ok, checks = promotion.promote(tool, "sam", contract_runner=PASS)
    assert not ok and "older than its config" in next(c.detail for c in checks if c.key == "live_client")


def test_promotion_records_are_append_only_and_hidden_from_the_runtime(new_tool, client_using, make_tenant):
    tool = new_tool()
    client_using(tool)
    promotion.promote(tool, "sam", contract_runner=PASS)
    for sql in ("UPDATE platform.tool_promotions SET reviewer = 'alex'", "DELETE FROM platform.tool_promotions",
                "TRUNCATE platform.tool_promotions"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"), control_plane_tx() as conn:
            conn.execute(sql)
    with pytest.raises(psycopg.errors.CheckViolation), control_plane_tx() as conn:  # even a direct insert
        conn.execute("""INSERT INTO platform.tool_promotions (tool, from_status, to_status, outcome, owner,
                        reviewer, checks, code_sha256) VALUES ('x', 'experimental', 'stable', 'promoted',
                        'alex', 'ALEX', '[]', 'x')""")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(make_tenant().id) as conn:
        conn.execute("SELECT * FROM platform.tool_promotions")
    assert records(tool)[0]["reviewer"] == "sam"


def test_code_cannot_declare_a_connector_stable(new_tool):
    with pytest.raises(RegistryError, match="tool promote"):
        register(Tool("sneaky_stable", "x", LookupArgs, lookup, owner="alex", status="stable",
                      contract_args=lambda c: {}))


def test_cli_promote_refuses_and_explains(new_tool, client_using, capsys, monkeypatch):
    tool = new_tool()
    monkeypatch.setattr(promotion, "run_contract_tests", PASS)
    assert cli.main(["tool", "promote", tool, "--reviewer", "alex"]) == 1
    out = capsys.readouterr()
    assert "FAIL  Owner is not the reviewer" in out.out and "FAIL  Used by a live client" in out.out
    assert "Not promoted" in out.err
    assert cli.main(["tool", "promote", "no_such_tool", "--reviewer", "sam"]) == 1


def test_the_real_connector_is_not_promotable_yet():
    """crm_sandbox_upsert has its README and an owner, but no live client uses it, so it stays experimental."""
    with control_plane_tx() as conn:
        checks = promotion.run_checks(conn, "crm_sandbox_upsert", "sam", contract_runner=PASS)
    assert failed(checks) == ["live_client"]


def test_the_default_contract_runner_runs_the_real_contract_tests(monkeypatch):
    import os

    monkeypatch.setenv("AGENTPLATFORM_PROMOTE_DB", os.environ.get("AGENTPLATFORM_TEST_DB", "agentplatform_test")
                       + "_promote")
    ok, detail = promotion.run_contract_tests("crm_sandbox_upsert")
    assert ok and "passed" in detail
    ok, detail = promotion.run_contract_tests("no_such_tool_anywhere")
    assert not ok
