import time

from agentplatform.config import TenantConfig
from agentplatform.identity import Principal, mint_run_credential, verify_run_credential
from agentplatform.policy import decide

CFG = TenantConfig.model_validate({
    "id": "acme",
    "name": "Acme",
    "roles": {"search_documents": ["staff"], "crm_upsert_contact": ["manager"]},
    "agents": {"document_intake": {"tools": ["search_documents", "crm_upsert_contact"]}},
})


def cred(roles=("staff",), tools=("search_documents",), tenant="acme", ttl=300):
    return mint_run_credential(Principal("u1", tenant, frozenset(roles)), set(tools), ttl=ttl)


def test_allows_in_scope_call():
    assert decide(cred(), CFG, "document_intake", "search_documents", {"query": "x"}).allow


def test_denies_tool_outside_run_scope():
    d = decide(cred(), CFG, "document_intake", "crm_upsert_contact", {})
    assert not d.allow and "scope" in d.reason


def test_denies_wrong_role():
    c = cred(tools=("search_documents", "crm_upsert_contact"))
    d = decide(c, CFG, "document_intake", "crm_upsert_contact",
               {"name": "a", "email": "a@b.co", "source_document_id": "x"})
    assert not d.allow and "may not use" in d.reason


def test_denies_identity_in_arguments():
    d = decide(cred(), CFG, "document_intake", "search_documents", {"query": "x", "Tenant_ID": "other"})
    assert not d.allow and "identity or tenant" in d.reason


def test_denies_expired_credential():
    c = cred()
    d = decide(c, CFG, "document_intake", "search_documents", {"query": "x"}, now=time.time() + 3600)
    assert not d.allow and "expired" in d.reason


def test_denies_credential_for_other_tenant():
    d = decide(cred(tenant="other"), CFG, "document_intake", "search_documents", {"query": "x"})
    assert not d.allow


def test_tampered_credential_is_rejected():
    import pytest

    from agentplatform.identity import AuthError
    token = cred().token
    with pytest.raises(AuthError):
        verify_run_credential(token[:-2] + ("aa" if not token.endswith("aa") else "bb"))
