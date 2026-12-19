"""Row-level security is the last line of defense: it holds even if application code is wrong."""

import psycopg
import pytest

from agentplatform.db import tenant_tx


def test_each_tenant_sees_only_its_own_documents(make_tenant, add_doc):
    a, b = make_tenant(), make_tenant()
    add_doc(a.id, "A doc", "alpha")
    b_doc = add_doc(b.id, "B doc", "bravo")

    with tenant_tx(a.id) as conn:
        tenants_seen = {r["tenant_id"] for r in conn.execute("SELECT tenant_id FROM platform.documents")}
        direct = conn.execute("SELECT * FROM platform.documents WHERE id = %s", (b_doc,)).fetchone()
    assert tenants_seen == {a.id}
    assert direct is None  # even a direct lookup by B's id returns nothing


def test_no_tenant_bound_means_no_rows(make_tenant, add_doc):
    a = make_tenant()
    add_doc(a.id, "A doc", "alpha")
    import os
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        assert conn.execute("SELECT count(*) FROM platform.documents").fetchone()[0] == 0


def test_cannot_write_into_another_tenant(make_tenant):
    a, b = make_tenant(), make_tenant()
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(a.id) as conn:
        conn.execute("INSERT INTO platform.documents (tenant_id, title, body, acl_roles) "
                     "VALUES (%s, 'x', 'y', ARRAY['ops_manager'])", (b.id,))


def test_runtime_role_cannot_rewrite_audit(make_tenant):
    a = make_tenant()
    with tenant_tx(a.id) as conn:
        conn.execute("INSERT INTO platform.audit_events (user_id, event_type) VALUES ('dana', 'test')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(a.id) as conn:
        conn.execute("DELETE FROM platform.audit_events")


def test_audit_is_append_only_even_for_owner(make_tenant):
    import os
    a = make_tenant()
    with tenant_tx(a.id) as conn:
        conn.execute("INSERT INTO platform.audit_events (user_id, event_type) VALUES ('dana', 'test')")
    with (pytest.raises(psycopg.errors.RaiseException, match="append-only"),
          psycopg.connect(os.environ["OWNER_DATABASE_URL"]) as conn):
        conn.execute("UPDATE platform.audit_events SET reason = 'edited'")
