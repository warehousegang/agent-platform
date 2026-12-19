"""The FDE side: command line, config checks, onboarding status and the FDE console."""

import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from agentplatform import cli
from agentplatform.api import app
from agentplatform.config import TenantConfig, load_tenant_dir, sync_tenants
from agentplatform.db import control_plane_tx
from agentplatform.evals import record_results, run_suite, summarize
from agentplatform.identity import Principal, issue_user_token
from agentplatform.models import OfflineIntakeModel
from agentplatform.onboarding import check_config, client_status
from agentplatform.runtime import run_agent

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A scratch copy of tenants/ and evals/ so CLI scaffolding never touches the repo."""
    shutil.copytree(ROOT / "tenants", tmp_path / "tenants")
    shutil.copytree(ROOT / "evals", tmp_path / "evals")
    (tmp_path / "agentplatform" / "connectors").mkdir(parents=True)
    shutil.copytree(ROOT / "db", tmp_path / "db")
    monkeypatch.setenv("AGENT_PLATFORM_ROOT", str(tmp_path))
    return tmp_path


def test_client_new_scaffolds_a_config_that_passes_checks(workspace, capsys):
    assert cli.main(["client", "new", "acme-corp", "--name", "Acme", "--fde", "alex"]) == 0
    assert (workspace / "tenants" / "acme-corp.yaml").exists()
    assert (workspace / "evals" / "tenants" / "acme-corp" / "01-smoke.yaml").exists()
    assert cli.main(["client", "check", "acme-corp"]) == 0
    assert "passes all checks" in capsys.readouterr().out


def test_client_new_refuses_to_overwrite_and_bad_ids(workspace):
    assert cli.main(["client", "new", "northwind-hvac", "--fde", "alex"]) == 1
    assert cli.main(["client", "new", "Bad Name", "--fde", "alex"]) == 1


def test_check_reports_each_problem_with_its_fix(workspace, capsys):
    cli.main(["client", "new", "acme-corp", "--fde", "alex"])
    path = workspace / "tenants" / "acme-corp.yaml"
    raw = yaml.safe_load(path.read_text())
    raw["roles"]["crm_upsert_contact"] = []
    raw["agents"]["document_intake"]["tools"].append("no_such_tool")
    raw["evals"]["users"]["writer"] = "nobody"
    path.write_text(yaml.safe_dump(raw))
    assert cli.main(["client", "check", "acme-corp"]) == 1
    out = capsys.readouterr().out
    assert "has no roles" in out and "unknown tool 'no_such_tool'" in out and "isn't a user" in out
    assert out.count("fix:") >= 3


def test_sync_refuses_a_config_with_errors(workspace):
    path = workspace / "tenants" / "broken.yaml"
    path.write_text("id: broken\nname: Broken\nroles: {}\nagents: {}\n")
    assert cli.main(["client", "sync", "broken"]) == 1


def test_real_model_with_a_low_token_budget_gets_a_warning():
    cfg = TenantConfig.model_validate({**yaml.safe_load((ROOT / "tenants/northwind-hvac.yaml").read_text())})
    cfg.model.provider, cfg.budgets.max_tokens_per_run = "anthropic", 8000
    assert any("token budget" in f.message for f in check_config(cfg))


def test_tool_new_scaffolds_a_connector(workspace):
    assert cli.main(["tool", "new", "erp_lookup", "--owner", "alex"]) == 0
    assert cli.main(["tool", "new", "erp_update", "--owner", "alex", "--writes"]) == 0
    lookup = (workspace / "agentplatform/connectors/erp_lookup.py").read_text()
    update = (workspace / "agentplatform/connectors/erp_update.py").read_text()
    assert 'status="experimental"' in lookup and "contract_args" in lookup and "validator" not in lookup
    assert "validator=validate_erp_update" in update and "raise ValidationFailed" in update
    assert cli.main(["tool", "new", "erp_lookup", "--owner", "alex"]) == 1  # no overwrite


def test_onboarding_status_tracks_the_checklist(make_tenant, add_doc):
    cfg = make_tenant()
    with control_plane_tx() as conn:
        before = client_status(conn, cfg)
    assert [done for _, _, done in before["checklist"]] == [True, True, False, False, False]
    assert before["time_to_first_value_s"] is None

    add_doc(cfg.id, "Dealer application", "Dealer application\nCompany: A\nContact: Jo Park\nEmail: jo@a.example")
    run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
              OfflineIntakeModel())
    summary = summarize(run_suite([cfg], k=1), [cfg])
    summary["model"] = "offline"
    record_results(summary, 1)
    with control_plane_tx() as conn:
        after = client_status(conn, cfg)
    assert after["live"] and after["time_to_first_value_s"] >= 0


def fde_client(user="alex"):
    client = TestClient(app)
    client.post("/login", data={"token": issue_user_token(user, "platform", ["fde"])})
    return client


def test_fde_sees_only_assigned_clients(make_tenant):
    mine = make_tenant(team={"fdes": ["alex"]})
    other = make_tenant(team={"fdes": ["sam"]})
    page = fde_client().get("/fde")
    assert page.status_code == 200 and mine.id in page.text and other.id not in page.text
    assert fde_client().get(f"/fde/clients/{mine.id}").status_code == 200
    assert fde_client().get(f"/fde/clients/{other.id}").status_code == 404


def test_fde_console_shows_metadata_not_client_data(make_tenant, add_doc):
    cfg = make_tenant(team={"fdes": ["alex"]})
    add_doc(cfg.id, "Secret memo", "CANARY-fde-91 confidential body")
    detail = fde_client().get(f"/fde/clients/{cfg.id}").text
    assert "CANARY-fde-91" not in detail and "Secret memo" not in detail
    assert "dana@northwind.example" not in detail  # user ids yes, emails no
    assert "1 documents" in detail


def test_fde_cannot_open_client_pages_or_audit_trails(make_tenant, add_doc):
    cfg = make_tenant(team={"fdes": ["alex"]})
    add_doc(cfg.id, "App", "Dealer application\nContact: Jo\nEmail: jo@a.example")
    run = run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                    OfflineIntakeModel())
    client = fde_client()
    assert client.get(f"/runs/{run.run_id}").status_code == 403
    assert client.get("/tenant", follow_redirects=False).headers["location"] == "/"
    assert client.get("/admin").status_code == 403


def test_non_fdes_cannot_open_the_console(make_tenant):
    cfg = make_tenant()
    tenant_user = TestClient(app)
    tenant_user.post("/login", data={"token": issue_user_token("dana", cfg.id, ["ops_manager"])})
    assert tenant_user.get("/fde").status_code == 403


def test_catalog_shows_reuse_across_clients():
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    page = fde_client().get("/fde/catalog").text
    assert "crm_upsert_contact" in page and "northwind-hvac" in page and "lakeshore-logistics" in page


def test_upgrade_backfills_created_date_so_time_to_first_value_is_never_negative(make_tenant, add_doc):
    """A client with runs from before created_at existed must not show a negative time."""
    from agentplatform.db import apply_schema

    cfg = make_tenant()
    add_doc(cfg.id, "App", "Dealer application\nContact: Jo Park\nEmail: jo@a.example")
    run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
              OfflineIntakeModel())
    with control_plane_tx() as conn:  # simulate the column being added after the runs happened
        conn.execute("UPDATE platform.tenants SET created_at = now() + interval '1 hour' WHERE id = %s", (cfg.id,))
    apply_schema()
    with control_plane_tx() as conn:
        status = client_status(conn, cfg)
    assert status["time_to_first_value_s"] is not None and status["time_to_first_value_s"] >= 0


def test_eval_suite_refuses_to_run_with_no_scenarios(make_tenant, tmp_path):
    with pytest.raises(FileNotFoundError, match="no shared eval scenarios"):
        run_suite([make_tenant()], k=1, evals_dir=tmp_path)
