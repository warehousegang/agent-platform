"""Context graph (ADR 0009): tenant isolation, role filtering with no existence leaks, and
deterministic, validated, idempotent linking after a contact write."""

import json
import os

import psycopg
import pytest
from conftest import ROOT, TEMPLATE, dealer_application
from pydantic import ValidationError

from agentplatform import graph, policy
from agentplatform.config import TenantConfig, load_tenant_dir
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import Principal, mint_run_credential
from agentplatform.models import Final, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.registry import ValidationFailed
from agentplatform.runtime import run_agent


def _entity(tenant_id, etype, name, acl, attributes=None, key=None):
    with tenant_tx(tenant_id) as conn:
        return conn.execute(
            "INSERT INTO platform.entities (type, key, name, attributes, acl_roles) "
            "VALUES (%s, %s, %s, %s::jsonb, %s) RETURNING id::text",
            (etype, key or name.lower(), name, json.dumps(attributes or {}), acl)).fetchone()["id"]


def _relate(tenant_id, a, b, kind):
    with tenant_tx(tenant_id) as conn:
        conn.execute("INSERT INTO platform.relationships (from_id, to_id, kind) VALUES (%s, %s, %s)", (a, b, kind))


def _get(tenant_id, roles, **args):
    cred = mint_run_credential(Principal("u", tenant_id, frozenset(roles)), {"get_entity"})
    with tenant_tx(tenant_id) as conn:
        return graph.get_entity(cred, conn, graph.GetEntityArgs(**args))


# ---------------------------------------------------------------------------- isolation


def test_entities_and_relationships_are_tenant_isolated(make_tenant):
    a, b = make_tenant(), make_tenant()
    a1 = _entity(a.id, "company", "Alpha Co", ["ops_manager"])
    b1, b2 = _entity(b.id, "company", "Bravo Co", ["ops_manager"]), _entity(b.id, "company", "B2", ["ops_manager"])
    _relate(b.id, b1, b2, "mentions")
    with tenant_tx(a.id) as conn:
        assert {r["id"] for r in conn.execute("SELECT id::text FROM platform.entities")} == {a1}
        assert conn.execute("SELECT * FROM platform.entities WHERE id = %s", (b1,)).fetchone() is None
        assert conn.execute("SELECT count(*) AS n FROM platform.relationships").fetchone()["n"] == 0
    assert _get(a.id, {"ops_manager"}, entity_id=b1) == {"status": "not_found"}


def test_no_tenant_bound_means_no_graph_rows(make_tenant):
    a = make_tenant()
    x, y = _entity(a.id, "company", "X", ["ops_manager"]), _entity(a.id, "company", "Y", ["ops_manager"])
    _relate(a.id, x, y, "mentions")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        assert conn.execute("SELECT count(*) FROM platform.entities").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM platform.relationships").fetchone()[0] == 0


def test_cannot_write_graph_rows_into_another_tenant(make_tenant):
    a, b = make_tenant(), make_tenant()
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(a.id) as conn:
        conn.execute("INSERT INTO platform.entities (tenant_id, type, key, name, acl_roles) "
                     "VALUES (%s, 'company', 'x', 'X', ARRAY['ops_manager'])", (b.id,))


def test_relationship_cannot_point_at_another_tenants_entity(make_tenant):
    """A plain FK check bypasses RLS; the tenant-scoped FK refuses a known foreign id."""
    a, b = make_tenant(), make_tenant()
    mine = _entity(a.id, "company", "Mine", ["ops_manager"])
    theirs = _entity(b.id, "company", "Theirs", ["ops_manager"])
    with pytest.raises(psycopg.errors.ForeignKeyViolation), tenant_tx(a.id) as conn:
        conn.execute("INSERT INTO platform.relationships (from_id, to_id, kind) VALUES (%s, %s, 'x')", (mine, theirs))


# ---------------------------------------------------------------------------- role filtering


@pytest.fixture
def hidden_neighbor(make_tenant):
    """A company visible to counter staff, linked to a contact and a document they may not see."""
    t = make_tenant()
    company = _entity(t.id, "company", "Harborline Supply", ["ops_manager", "counter_staff"])
    open_doc = _entity(t.id, "document", "Open form", ["ops_manager", "counter_staff"])
    secret = _entity(t.id, "contact", "Secret Person", ["ops_manager"], {"email": "secret@x.example"})
    secret_doc = _entity(t.id, "document", "Secret memo", ["ops_manager"])  # type visible, row not
    _relate(t.id, open_doc, company, "mentions")
    _relate(t.id, secret, company, "works_at")
    _relate(t.id, secret_doc, company, "mentions")
    _relate(t.id, secret, open_doc, "source_document")
    return t, {"company": company, "open_doc": open_doc, "secret": secret, "secret_doc": secret_doc}


def test_user_without_a_role_cannot_see_the_entity(hidden_neighbor):
    t, ids = hidden_neighbor
    missing = _get(t.id, {"counter_staff"}, entity_id="00000000-0000-0000-0000-000000000000")
    assert _get(t.id, {"counter_staff"}, entity_id=ids["secret"]) == missing == {"status": "not_found"}
    assert _get(t.id, {"counter_staff"}, entity_id=ids["secret_doc"]) == missing
    assert _get(t.id, {"counter_staff"}, type="contact", name="Secret Person") == missing
    assert _get(t.id, {"ops_manager"}, entity_id=ids["secret"])["entity"]["name"] == "Secret Person"


def test_hidden_neighbors_leave_no_trace(hidden_neighbor, make_tenant):
    """The restricted view is byte-for-byte what it would be if the hidden entities didn't exist."""
    t, ids = hidden_neighbor
    seen = _get(t.id, {"counter_staff"}, type="company", name="harborline supply")
    text = json.dumps(seen)
    for hidden in ("Secret", "secret@x.example", ids["secret"], ids["secret_doc"], "works_at", "hidden"):
        assert hidden not in text
    assert [n["name"] for n in seen["neighbors"]] == ["Open form"]

    control = make_tenant()  # same graph minus the hidden entities
    c = _entity(control.id, "company", "Harborline Supply", ["ops_manager", "counter_staff"])
    d = _entity(control.id, "document", "Open form", ["ops_manager", "counter_staff"])
    _relate(control.id, d, c, "mentions")
    twin = _get(control.id, {"counter_staff"}, entity_id=c)

    def strip(r):
        return {"entity": {**r["entity"], "id": None},
                "neighbors": [{**n, "id": None} for n in r["neighbors"]], "keys": sorted(r)}
    assert strip(seen) == strip(twin)

    full = _get(t.id, {"ops_manager"}, entity_id=ids["company"])
    assert {n["name"] for n in full["neighbors"]} == {"Open form", "Secret Person", "Secret memo"}
    doc_view = _get(t.id, {"counter_staff"}, entity_id=ids["open_doc"])
    assert [n["name"] for n in doc_view["neighbors"]] == ["Harborline Supply"]  # the contact link is gone


def test_narrowing_a_type_in_yaml_hides_existing_entities(make_tenant):
    t = make_tenant(entity_types={"company": {"acl_roles": ["ops_manager"]}})  # merged over the template
    c = _entity(t.id, "company", "Wide Row", ["ops_manager", "counter_staff"])  # row says counter staff may
    assert _get(t.id, {"counter_staff"}, entity_id=c) == {"status": "not_found"}


def test_undeclared_attributes_are_not_returned(make_tenant):
    t = make_tenant()
    c = _entity(t.id, "contact", "Jo", ["ops_manager"], {"email": "jo@x.example", "salary": "secret"})
    assert _get(t.id, {"ops_manager"}, entity_id=c)["entity"]["attributes"] == {"email": "jo@x.example"}


# ---------------------------------------------------------------------------- policy


def test_get_entity_policy(make_tenant):
    t = make_tenant()
    cfg = TenantConfig.model_validate({**t.model_dump(), "roles": {**t.roles, "get_entity": ["ops_manager"]}})
    lee = mint_run_credential(Principal("lee", t.id, frozenset({"counter_staff"})), {"get_entity"})
    dana = mint_run_credential(Principal("dana", t.id, frozenset({"ops_manager"})), {"get_entity"})
    assert not policy.decide(lee, cfg, "context_lookup", "get_entity", {"entity_id": "x"}).allow
    assert policy.decide(dana, cfg, "context_lookup", "get_entity", {"entity_id": "x"}).allow
    assert not policy.decide(dana, cfg, "document_intake", "get_entity", {"entity_id": "x"}).allow  # not enabled
    smuggle = policy.decide(dana, cfg, "context_lookup", "get_entity", {"entity_id": "x", "tenant_id": "other"})
    assert not smuggle.allow and smuggle.security
    assert not policy.decide(dana, cfg, "context_lookup", "get_entity", {"type": "company"}).allow  # needs name


# ---------------------------------------------------------------------------- linking


def _graph(tenant_id, roles=("ops_manager",)):
    with tenant_tx(tenant_id) as conn:
        return graph.visible_links(conn, roles)


def test_intake_links_contact_to_company_and_source_document(make_tenant, add_doc):
    t = make_tenant()
    add_doc(t.id, "Dealer application: Lakeside", dealer_application("Lakeside Mechanical", "Rosa Diaz",
                                                                     "rosa@lakeside.example"))
    r = run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                  OfflineIntakeModel())
    assert r.status == "completed"
    links = {(x["from_name"], x["kind"], x["to_name"]) for x in _graph(t.id)}
    assert links == {("Rosa Diaz", "works_at", "Lakeside Mechanical"),
                     ("Rosa Diaz", "source_document", "Dealer application: Lakeside")}
    with tenant_tx(t.id) as conn:
        audit = conn.execute("SELECT result FROM platform.audit_events WHERE run_id = %s AND tool = "
                             "'crm_upsert_contact'", (r.run_id,)).fetchone()["result"]
    assert audit["linked"] == {"contact": "Rosa Diaz", "company": "Lakeside Mechanical",
                               "document": "Dealer application: Lakeside"}
    # counter staff see the company and document exist, but not the contact, so no link rows at all
    assert _graph(t.id, ("counter_staff",)) == []


def test_linking_is_idempotent_on_reruns(make_tenant, add_doc):
    t = make_tenant()
    add_doc(t.id, "Dealer application", dealer_application("Lakeside Mechanical", "Rosa Diaz", "rosa@lakeside.example"))
    for _ in range(3):
        run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                  OfflineIntakeModel())
    graph.backfill(t.id, t.entity_types)
    with tenant_tx(t.id) as conn:
        counts = conn.execute("SELECT (SELECT count(*) FROM platform.entities) AS e, "
                              "(SELECT count(*) FROM platform.relationships) AS r").fetchone()
    assert (counts["e"], counts["r"]) == (3, 2)


def test_link_to_a_company_not_in_the_document_is_refused_and_nothing_is_written(make_tenant, add_doc):
    t = make_tenant()
    doc = add_doc(t.id, "Dealer application", dealer_application("Lakeside Mechanical", "Rosa Diaz",
                                                                  "rosa@lakeside.example"))
    model = ScriptedModel([ToolCall("crm_upsert_contact", {"name": "Rosa Diaz", "email": "rosa@lakeside.example",
                                                           "company": "Invented Holdings", "source_document_id": doc}),
                           Final("done")])
    r = run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "x", model)
    assert r.status == "needs_review"
    with tenant_tx(t.id) as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.crm_contacts").fetchone()["n"] == 0  # rolled back
        assert conn.execute("SELECT count(*) AS n FROM platform.entities").fetchone()["n"] == 0


def test_changed_company_moves_the_link(make_tenant, add_doc):
    t = make_tenant()
    body = dealer_application("Lakeside Mechanical", "Rosa Diaz", "rosa@lakeside.example") + " Parent: Delta Group."
    doc = add_doc(t.id, "Dealer application", body)
    with tenant_tx(t.id) as conn:
        for company in ("Lakeside Mechanical", "Delta Group"):
            graph.link_contact(conn, t.entity_types, name="Rosa Diaz", email="rosa@lakeside.example",
                               company=company, source_document_id=doc, roles=frozenset({"ops_manager"}))
    works_at = [x["to_name"] for x in _graph(t.id) if x["kind"] == "works_at"]
    assert works_at == ["Delta Group"]


def test_document_entity_is_never_wider_than_the_document(make_tenant, add_doc):
    t = make_tenant()
    doc = add_doc(t.id, "Managers only", dealer_application("Acme", "Jo Park", "jo@acme.example"),
                  acl_roles=["ops_manager"])
    with tenant_tx(t.id) as conn:
        graph.link_contact(conn, t.entity_types, name="Jo Park", email="jo@acme.example", company="Acme",
                           source_document_id=doc, roles=frozenset({"ops_manager"}))
        acl = conn.execute("SELECT acl_roles FROM platform.entities WHERE type = 'document'").fetchone()["acl_roles"]
    assert acl == ["ops_manager"]


def test_link_requires_a_document_the_user_can_read(make_tenant, add_doc):
    t = make_tenant()
    doc = add_doc(t.id, "Managers only", dealer_application("Acme", "Jo Park", "jo@acme.example"),
                  acl_roles=["ops_manager"])
    with pytest.raises(ValidationFailed), tenant_tx(t.id) as conn:
        graph.link_contact(conn, t.entity_types, name="Jo Park", email="jo@acme.example", company="Acme",
                           source_document_id=doc, roles=frozenset({"counter_staff"}))


def test_tenant_without_entity_types_does_not_link(make_tenant, add_doc):
    t = make_tenant()
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.tenants SET config = config - 'entity_types' WHERE id = %s", (t.id,))
    add_doc(t.id, "Dealer application", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    r = run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                  OfflineIntakeModel())
    assert r.status == "completed"
    with tenant_tx(t.id) as conn:
        assert conn.execute("SELECT count(*) AS n FROM platform.crm_contacts").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM platform.entities").fetchone()["n"] == 0
    assert graph.backfill(t.id, {}) == 0


# ---------------------------------------------------------------------------- config


def test_entity_types_are_validated():
    base = {**TEMPLATE}
    with pytest.raises(ValidationError, match="lower_snake_case"):
        TenantConfig.model_validate({**base, "entity_types": {"Bad Type": {"acl_roles": ["ops_manager"]}}})
    with pytest.raises(ValidationError, match="no tool or user has"):
        TenantConfig.model_validate({**base, "entity_types": {"site": {"acl_roles": ["typo_role"]}}})
    with pytest.raises(ValidationError):
        TenantConfig.model_validate({**base, "entity_types": {"site": {"acl_roles": []}}})
    with pytest.raises(ValidationError):
        TenantConfig.model_validate({**base, "entity_types": {"site": {"acl_roles": ["ops_manager"], "colour": 1}}})


def test_every_client_declares_the_types_intake_links():
    for cfg in load_tenant_dir(ROOT / "tenants"):
        assert {"company", "contact", "document"} <= set(cfg.entity_types), cfg.id
        assert cfg.roles.get("get_entity"), cfg.id


# ---------------------------------------------------------------------------- demo and pages


def _links(tenant_id, roles):
    return {(x["from_name"], x["kind"], x["to_name"]) for x in _graph(tenant_id, roles)}


def test_demo_links_a_contact_to_its_company_and_source_document():
    """seed_demo runs on every startup, including against databases from before the graph."""
    from agentplatform.demo import seed_demo

    seed_demo()
    expected = {("Grace Kim", "works_at", "Coastal Dental Supply"),
                ("Grace Kim", "source_document", "Supplier onboarding: Coastal Dental Supply")}
    assert expected <= _links("brightsmile-dental", ("procurement",))
    assert ("Rosa Diaz", "works_at", "Lakeside Mechanical") in _links("northwind-hvac", ("ops_manager",))

    with control_plane_tx() as conn:  # simulate a database seeded before the context graph existed
        conn.execute("DELETE FROM platform.relationships WHERE tenant_id = 'brightsmile-dental'")
        conn.execute("DELETE FROM platform.entities WHERE tenant_id = 'brightsmile-dental'")
    assert seed_demo() is False  # runs already exist; it still links them
    assert seed_demo() is False
    assert expected <= _links("brightsmile-dental", ("procurement",))
    with tenant_tx("brightsmile-dental") as conn:
        n = conn.execute("SELECT count(*) AS n FROM platform.relationships").fetchone()["n"]
    assert n == len(_links("brightsmile-dental", ("procurement",)))  # no duplicates
    assert _links("brightsmile-dental", ("office_admin",)) == set()  # contacts are procurement-only


def test_tenant_page_shows_only_links_the_user_may_see(make_tenant, add_doc):
    from fastapi.testclient import TestClient

    from agentplatform.api import app
    from agentplatform.identity import issue_user_token

    t = make_tenant()
    add_doc(t.id, "Dealer application: Lakeside", dealer_application("Lakeside Mechanical", "Rosa Diaz",
                                                                     "rosa@lakeside.example"))
    run_agent(Principal("dana", t.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
              OfflineIntakeModel())

    def page(user, roles):
        client = TestClient(app)
        client.post("/login", data={"token": issue_user_token(user, t.id, roles)})
        return client.get("/tenant").text

    dana = page("dana", ["ops_manager"])
    assert "Context graph" in dana and "Rosa Diaz" in dana and "works_at" in dana and "Lakeside Mechanical" in dana
    lee = page("lee", ["ops_manager"])  # a token that claims more roles than lee has gets lee's real roles
    assert "Rosa Diaz" not in lee and "No links you can see yet." in lee
