"""Database access.

Two connection paths, on purpose:

* ``tenant_tx`` is the data plane. It connects as ``app_runtime`` (no RLS bypass) and binds
  exactly one tenant to the transaction with ``SET LOCAL``. The tenant always comes from a
  verified credential, never from model output or request bodies.
* ``control_plane_tx`` connects as the schema owner. Only the control plane uses it: syncing
  tenant config and the platform-admin scoreboard.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

RUNTIME_DSN_ENV = "DATABASE_URL"
OWNER_DSN_ENV = "OWNER_DATABASE_URL"


def _dsn(env: str) -> str:
    value = os.environ.get(env)
    if not value:
        raise RuntimeError(f"{env} is not set")
    return value


@contextmanager
def tenant_tx(tenant_id: str) -> Iterator[psycopg.Connection]:
    """A transaction in which only ``tenant_id``'s rows exist."""
    if not tenant_id or tenant_id == "*":
        raise ValueError("a concrete tenant id is required")
    with psycopg.connect(_dsn(RUNTIME_DSN_ENV), row_factory=dict_row) as conn, conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
        yield conn


@contextmanager
def control_plane_tx() -> Iterator[psycopg.Connection]:
    with psycopg.connect(_dsn(OWNER_DSN_ENV), row_factory=dict_row) as conn, conn.transaction():
        yield conn


def apply_schema() -> None:
    sql = (Path(__file__).resolve().parent.parent / "db" / "schema.sql").read_text()
    with psycopg.connect(_dsn(OWNER_DSN_ENV), autocommit=True) as conn:
        conn.execute(sql)
