import copy
import os
import uuid
from pathlib import Path

import psycopg
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
PG_HOST = os.environ.get("PGHOST", "localhost")
PG_PORT = os.environ.get("PGPORT", "5432")
PG_ADMIN_USER = os.environ.get("PGUSER", "postgres")
PG_ADMIN_PASSWORD = os.environ.get("PGPASSWORD", "")
TEST_DB = os.environ.get("AGENTPLATFORM_TEST_DB", "agentplatform_test")  # set per worker to run suites in parallel


def _dsn(user: str, password: str, db: str) -> str:
    auth = f"{user}:{password}" if password else user
    return f"postgresql://{auth}@/{db}?host={PG_HOST}&port={PG_PORT}"


@pytest.fixture(scope="session", autouse=True)
def database():
    with psycopg.connect(_dsn(PG_ADMIN_USER, PG_ADMIN_PASSWORD, "postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    os.environ["OWNER_DATABASE_URL"] = _dsn(PG_ADMIN_USER, PG_ADMIN_PASSWORD, TEST_DB)
    os.environ["DATABASE_URL"] = _dsn("app_runtime", "app_runtime_dev", TEST_DB)
    from agentplatform.db import apply_schema
    apply_schema()
    yield


TEMPLATE = yaml.safe_load((ROOT / "tenants" / "northwind-hvac.yaml").read_text())


@pytest.fixture
def make_tenant():
    """Create a tenant from config only, with a unique id per test."""
    from agentplatform.config import TenantConfig, sync_tenants

    def _make(**overrides) -> TenantConfig:
        raw = copy.deepcopy(TEMPLATE)
        raw["id"] = f"t-{uuid.uuid4().hex[:10]}"
        raw["name"] = f"Test tenant {raw['id']}"
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(raw.get(key), dict):
                raw[key].update(value)
            else:
                raw[key] = value
        cfg = TenantConfig.model_validate(raw)
        sync_tenants([cfg])
        return cfg

    return _make


@pytest.fixture
def add_doc():
    from agentplatform.db import tenant_tx

    def _add(tenant_id: str, title: str, body: str, acl_roles=("ops_manager", "counter_staff")) -> str:
        with tenant_tx(tenant_id) as conn:
            return conn.execute(
                "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
                (title, body, list(acl_roles))).fetchone()["id"]

    return _add


def dealer_application(company: str, contact: str, email: str) -> str:
    return (f"Dealer application\nCompany: {company}\nContact: {contact}\nEmail: {email}\n"
            "Territory: Wayne County. Requests net-30 terms on condenser parts.")
