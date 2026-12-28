"""What the app needs to be right on AWS (ADR 0020), checked without AWS.

RDS gives you a database owner that can create roles but isn't a superuser, and CloudFront ends HTTPS
before the app sees the request. The Terraform itself is tested in infra/aws/tests/.
"""

import uuid

import psycopg
import pytest
from conftest import PG_ADMIN_PASSWORD, PG_ADMIN_USER, _dsn
from fastapi.testclient import TestClient
from psycopg import sql

from agentplatform import web
from agentplatform.api import app
from agentplatform.config import load_tenant_dir, sync_tenants
from agentplatform.db import apply_schema, tenant_tx
from agentplatform.demo import ROOT, run_demo_agents
from agentplatform.models import OfflineIntakeModel
from agentplatform.serve import check_runtime_role, runtime_dsn_from_owner
from agentplatform.web import RateLimiter

PASSWORD = "only-for-this-test"


@pytest.fixture
def rds_like(monkeypatch, tmp_path):
    """A database owned by a login like an RDS master user, with its own runtime role."""
    tag = uuid.uuid4().hex[:8]
    owner, runtime, db = f"owner_{tag}", f"runtime_{tag}", f"rds_{tag}"
    admin = _dsn(PG_ADMIN_USER, PG_ADMIN_PASSWORD, "postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN CREATEROLE CREATEDB PASSWORD {}").format(
            sql.Identifier(owner), sql.Literal(PASSWORD)))
        conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(db), sql.Identifier(owner)))
    # app_runtime belongs to the whole server and the other tests use it, so this one gets another name
    (tmp_path / "db").mkdir()
    schema = (ROOT / "db" / "schema.sql").read_text().replace("app_runtime_dev", PASSWORD)
    (tmp_path / "db" / "schema.sql").write_text(schema.replace("app_runtime", runtime))
    with monkeypatch.context() as m:
        m.setenv("AGENT_PLATFORM_ROOT", str(tmp_path))
        m.setenv("OWNER_DATABASE_URL", _dsn(owner, PASSWORD, db))
        m.setenv("DATABASE_URL", _dsn(runtime, PASSWORD, db))
        yield owner, runtime, db
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {db} WITH (FORCE)")
        conn.execute(f"DROP ROLE {runtime}")
        conn.execute(f"DROP ROLE {owner}")


def test_schema_and_isolation_hold_when_the_owner_is_not_a_superuser(rds_like):
    owner, runtime, db = rds_like
    apply_schema()
    apply_schema()  # every start applies it again
    with psycopg.connect(_dsn(owner, PASSWORD, db), autocommit=True) as conn:
        assert conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone() == (False,)
        # what serve.prepare does on every start: the owner sets the runtime role's password
        conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(runtime), sql.Literal(PASSWORD)))
    check_runtime_role(_dsn(runtime, PASSWORD, db))
    with psycopg.connect(_dsn(runtime, PASSWORD, db)) as conn:
        assert conn.execute("SELECT pg_has_role(current_user, %s, 'MEMBER')", (owner,)).fetchone() == (False,)

    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    outcomes = []
    run_demo_agents(OfflineIntakeModel, out=outcomes.append)  # two clients, and one attack across them
    assert ["completed" in o for o in outcomes] == [True, True, False] and "needs_review" in outcomes[2]
    with psycopg.connect(_dsn(runtime, PASSWORD, db)) as conn:
        assert conn.execute("SELECT count(*) FROM platform.documents").fetchone() == (0,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM platform.audit_events")
    for tenant in ("northwind-hvac", "brightsmile-dental"):
        with tenant_tx(tenant) as conn:
            rows = conn.execute("SELECT DISTINCT tenant_id FROM platform.documents").fetchall()
            assert [r["tenant_id"] for r in rows] == [tenant]


def test_runtime_connection_keeps_the_owner_dsns_tls_settings():
    """The owner's password comes from PGPASSWORD, so its DSN has none. Workers get only the runtime DSN."""
    tls = "sslmode=verify-full&sslrootcert=/app/db/rds-global-bundle.pem"
    assert (runtime_dsn_from_owner(f"postgresql://switchyard_owner@db.example.com:5432/switchyard?{tls}", "pw")
            == f"postgresql://app_runtime:pw@db.example.com:5432/switchyard?{tls}")


def test_the_image_ships_the_certificates_the_terraform_points_at():
    """The Dockerfile copies db/, so the bundle has to be there under the name app.tf uses."""
    assert "BEGIN CERTIFICATE" in (ROOT / "db" / "rds-global-bundle.pem").read_text()
    assert "sslrootcert=/app/db/rds-global-bundle.pem" in (ROOT / "infra" / "aws" / "app.tf").read_text()


def test_no_nat_gateway():
    """It would cost more than the app does, so there's none unless it's asked for (ADR 0031)."""
    infra = ROOT / "infra" / "aws"
    network = (infra / "network.tf").read_text()
    made = [block for f in infra.glob("*.tf") for block in f.read_text().split("\nresource ")
            if block.startswith('"aws_nat_gateway"')]
    assert len(made) == 1 and "count         = local.nat\n" in made[0] and "nat   = var.nat_gateway ? 1 : 0" in network
    setting = (infra / "variables.tf").read_text().split('variable "nat_gateway"')[1].split("\n}")[0]
    assert "default     = false" in setting


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    return TestClient(app)


def _sign_in(client):
    return client.post("/demo/login", data={"persona": "dana"}, follow_redirects=False)


def test_cookies_are_secure_when_the_public_url_is_https(demo, monkeypatch):
    assert "secure" not in _sign_in(demo).headers["set-cookie"].lower()  # plain http on a laptop still works
    monkeypatch.setenv("PLATFORM_PUBLIC_URL", "https://demo.example.com")
    assert "secure" in _sign_in(demo).headers["set-cookie"].lower()


def test_visitor_address_comes_from_the_configured_header(demo, monkeypatch):
    monkeypatch.setenv("VISITOR_ADDRESS_HEADER", "CloudFront-Viewer-Address")
    monkeypatch.setattr(web, "demo_limiter", RateLimiter(per_visitor_per_hour=1))
    _sign_in(demo)

    def run(**headers):
        return demo.post("/demo/run", headers=headers, follow_redirects=False).status_code

    first, other = {"CloudFront-Viewer-Address": "203.0.113.7:4000"}, {"CloudFront-Viewer-Address": "2001:db8::1:9"}
    assert run(**first) == 303
    assert run(**{"CloudFront-Viewer-Address": "203.0.113.7:5000", "X-Forwarded-For": "198.51.100.1"}) == 429
    assert run(**other) == 303
    assert run() == 303 and run(**{"X-Forwarded-For": "198.51.100.2"}) == 429  # no header: one shared cap
