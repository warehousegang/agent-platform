"""Testing a config never puts it in use (FAC-173, ADR 0019)."""

import shutil

import pytest
import yaml

from agentplatform import cli, evals
from agentplatform.config import load_tenant_file, sync_tenants
from agentplatform.db import control_plane_tx
from agentplatform.identity import issue_user_token
from agentplatform.onboarding import client_status
from tests.conftest import ROOT, TEMPLATE

NEW_RULE = "Proposed rule: also greet the customer."


@pytest.fixture
def workspace(tmp_path, monkeypatch, make_tenant):
    """A loaded client whose YAML can be edited, with one shared scenario to keep it quick."""
    cfg = make_tenant(team={"fdes": ["alex"]})
    (tmp_path / "tenants").mkdir()
    (tmp_path / "evals" / "shared").mkdir(parents=True)
    shutil.copy(ROOT / "evals" / "shared" / "01-basic-intake.yaml", tmp_path / "evals" / "shared")
    monkeypatch.setattr(evals, "ROOT", tmp_path)
    monkeypatch.setattr(evals.run_suite, "__defaults__", (5, None, tmp_path / "evals"))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "tenants" / f"{cfg.id}.yaml"

    def write(tenant_id=cfg.id, **intake):
        raw = {**yaml.safe_load(yaml.safe_dump(TEMPLATE)), "id": tenant_id, "name": cfg.name,
               "team": {"fdes": ["alex"]}}
        raw["agents"]["document_intake"].update(intake)
        target = path.with_name(f"{tenant_id}.yaml")
        target.write_text(yaml.safe_dump(raw))
        return load_tenant_file(target)
    write()
    return cfg.id, write


def in_use(tenant):
    with control_plane_tx() as conn:
        row = conn.execute("SELECT config, config_hash, updated_at FROM platform.tenants WHERE id = %s",
                           (tenant,)).fetchone()
        users = conn.execute("SELECT * FROM platform.users WHERE tenant_id = %s ORDER BY id", (tenant,)).fetchall()
    return row, users


def evals_step(tenant, cfg):
    with control_plane_tx() as conn:
        status = client_status(conn, cfg)
    return {k: done for k, _, done in status["checklist"]}["evals"], status["latest_eval"]


def evaluate(tenant):
    return cli.main(["client", "eval", tenant, "-k", "1"])


def test_a_config_that_fails_the_gate_is_never_in_use(workspace, capsys):
    tenant, write = workspace
    before = in_use(tenant)
    write(tools=["search_documents", "read_document"])  # it can't save anything, so basic intake fails
    assert evaluate(tenant) == 1
    assert in_use(tenant) == before
    out = capsys.readouterr().out
    assert "The one in use hasn't changed" in out and "client sync" not in out


def test_a_passing_config_waits_for_sync(workspace, capsys):
    tenant, write = workspace
    before = in_use(tenant)
    proposed = write(instructions_extra=NEW_RULE)
    assert evaluate(tenant) == 0
    assert in_use(tenant) == before
    assert f"agentplatform client sync {tenant}" in capsys.readouterr().out
    sync_tenants([proposed])
    assert NEW_RULE in str(in_use(tenant)[0]["config"])
    assert evaluate(tenant) == 0
    assert "client sync" not in capsys.readouterr().out  # it's the one in use now


def test_a_proposed_result_counts_only_once_its_config_is_in_use(workspace):
    from fastapi.testclient import TestClient

    from agentplatform.api import app

    tenant, write = workspace
    current = write()
    http = TestClient(app)
    http.post("/login", data={"token": issue_user_token("alex", "platform", ["fde"])})
    page = lambda: http.get(f"/fde/clients/{tenant}").text  # noqa: E731

    assert evaluate(tenant) == 0
    assert evals_step(tenant, current)[0] and "not in use" not in page()

    failing = write(tools=["search_documents", "read_document"])
    assert evaluate(tenant) == 1
    done, latest = evals_step(tenant, current)
    assert done and latest["pass_k_rate"] == 1  # the live config's own result still stands
    assert "proposed config, not in use" in page()

    sync_tenants([failing])  # someone loads it anyway: now the failure is about this client
    done, latest = evals_step(tenant, failing)
    assert not done and latest["pass_k_rate"] == 0
    assert "not in use" not in page()


def test_a_client_that_was_never_loaded_can_be_tested(workspace, capsys):
    _, write = workspace
    write("never-loaded")
    assert evaluate("never-loaded") == 0
    assert in_use("never-loaded") == (None, [])
    assert "isn't loaded in this database" in capsys.readouterr().out


def test_results_from_before_the_upgrade_still_count(workspace):
    from agentplatform.db import apply_schema

    tenant, write = workspace
    assert evaluate(tenant) == 0
    with control_plane_tx() as conn:
        conn.execute("ALTER TABLE platform.eval_runs DROP COLUMN proposed_hash")
    apply_schema()
    apply_schema()
    assert evals_step(tenant, write())[0]
