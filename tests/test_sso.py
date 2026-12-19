"""Per-client sign-in through each client's own identity provider (OIDC). ADR 0010.

Every test runs against in-process fake IdPs (tests/fake_idp.py); no real provider is needed.
"""

import json
import time

import jwt
import pytest
from fake_idp import FakeIdP, b64url
from fastapi.testclient import TestClient

from agentplatform import sso
from agentplatform.api import app
from agentplatform.config import TenantConfig, check_unique_issuers, sync_tenants
from agentplatform.db import control_plane_tx
from agentplatform.identity import verify_user_token
from agentplatform.web import COOKIE

ROLE_MAP = {"ops-team": ["ops_manager"], "counter": ["counter_staff"]}


@pytest.fixture
def idps():
    sso.reset_caches()
    made = []

    def _make(**kw) -> FakeIdP:
        made.append(FakeIdP(**kw))
        return made[-1]

    yield _make
    for i in made:
        i.stop()
    sso.reset_caches()


@pytest.fixture
def sso_tenant(make_tenant, monkeypatch):
    """A tenant whose users sign in through ``idp``. Every tenant uses the same client id on purpose,
    so audience checks alone can't be what keeps clients apart."""

    def _make(idp: FakeIdP, role_map=None, **overrides) -> TenantConfig:
        env = f"OIDC_SECRET_{idp.kid.upper()}"
        monkeypatch.setenv(env, idp.client_secret)
        return make_tenant(sso={"issuer": idp.issuer, "client_id": idp.client_id, "client_secret_env": env,
                                "role_map": ROLE_MAP if role_map is None else role_map}, **overrides)

    return _make


def start(client: TestClient, tenant_id: str):
    r = client.get(f"/sso/{tenant_id}/login", follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def sign_in(client: TestClient, cfg: TenantConfig, idp: FakeIdP, **claims):
    """Full flow: login -> IdP -> callback. Returns the callback response."""
    code, state = idp.authorize(start(client, cfg.id), **claims)
    return client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False)


def session_of(resp):
    assert resp.status_code == 303, resp.text
    cookie = resp.cookies.get(COOKIE)
    assert cookie and "httponly" in resp.headers["set-cookie"].lower()
    return verify_user_token(cookie)


def refused(resp, status=None):
    assert COOKIE not in resp.cookies, "a refused sign-in must not set a session"
    if status:
        assert resp.status_code == status, resp.text
    else:
        assert resp.status_code in (400, 403), resp.text
    return resp


# ---------------------------------------------------------------------------- the happy path


def test_sign_in_issues_the_platform_session(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    client = TestClient(app)
    location = start(client, cfg.id)
    assert location.startswith(idp.issuer + "/authorize?")
    assert "code_challenge_method=S256" in location and "state=" in location and "nonce=" in location
    assert "ap_sso" in client.cookies  # flow is bound to this browser

    code, state = idp.authorize(location, groups=["ops-team", "counter"])
    resp = client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False)
    p = session_of(resp)
    assert (p.user_id, p.tenant_id, p.roles) == ("dana", cfg.id, frozenset({"ops_manager"}))
    assert idp.pkce_checked == 1  # the IdP saw the right PKCE verifier
    assert client.get("/tenant").status_code == 200  # the rest of the app is unchanged


def test_es256_provider_works(idps, sso_tenant):
    idp = idps(alg="ES256")
    cfg = sso_tenant(idp)
    assert session_of(sign_in(TestClient(app), cfg, idp)).tenant_id == cfg.id


# ---------------------------------------------------------------------------- tenant comes from the issuer


def test_token_from_client_a_idp_cannot_sign_in_to_client_b(idps, sso_tenant):
    idp_a, idp_b = idps(), idps()
    a, b = sso_tenant(idp_a), sso_tenant(idp_b)  # same client id, same user emails
    client = TestClient(app)

    # B's provider hands back a perfectly valid token from A's provider, even with B's nonce.
    idp_b.next_id_token = lambda claims: idp_a.mint({**claims, "iss": idp_a.issuer})
    refused(sign_in(client, b, idp_b), 403)

    # Claiming A's issuer but signed with B's key fails A's signature check.
    idp_b.next_id_token = lambda claims: idp_b.mint({**claims, "iss": idp_a.issuer})
    refused(sign_in(client, b, idp_b))

    # Direct check: A's token doesn't verify against B's provider.
    token = idp_a.mint(idp_a.claims_for("n"))
    with pytest.raises(sso.SSOError):
        sso.verify_id_token(token, b.sso, "n")

    # And A's token through A's own flow works, as A.
    assert session_of(sign_in(client, a, idp_a)).tenant_id == a.id


def test_tenant_claims_in_the_token_are_ignored(idps, sso_tenant):
    idp_a, idp_b = idps(), idps()
    a, b = sso_tenant(idp_a), sso_tenant(idp_b)
    p = session_of(sign_in(TestClient(app), a, idp_a, tenant=b.id, tenant_id=b.id, roles=["platform_admin"]))
    assert p.tenant_id == a.id and p.roles == frozenset({"ops_manager"})


def test_issuer_must_be_unique_across_tenants(idps, sso_tenant):
    idp = idps()
    a = sso_tenant(idp)
    twin = TenantConfig.model_validate({**a.model_dump(), "id": "t-twin-" + idp.kid})
    with pytest.raises(ValueError, match="already belongs to"):
        sync_tenants([twin])  # checked against tenants already in the control plane
    with pytest.raises(ValueError, match="used by both"):
        check_unique_issuers([a, TenantConfig.model_validate({**a.model_dump(), "id": "t-other"})])


# ---------------------------------------------------------------------------- refused tokens


def test_tampered_signature_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)

    def tamper(claims):
        header, _, sig = idp.mint(claims).split(".")
        payload = b64url(json.dumps({**claims, "email": "lee@northwind.example"}).encode())
        return f"{header}.{payload}.{sig}"

    idp.next_id_token = tamper
    refused(sign_in(TestClient(app), cfg, idp))


def test_token_signed_by_an_unknown_key_is_refused(idps, sso_tenant):
    idp, stranger = idps(), idps()
    cfg = sso_tenant(idp)
    idp.next_id_token = lambda claims: stranger.mint(claims, kid=idp.kid)  # right kid, wrong key
    refused(sign_in(TestClient(app), cfg, idp))


def test_expired_token_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    now = int(time.time())
    refused(sign_in(TestClient(app), cfg, idp, iat=now - 7200, exp=now - 3600))


def test_wrong_audience_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    refused(sign_in(TestClient(app), cfg, idp, aud="some-other-app"))
    refused(sign_in(TestClient(app), cfg, idp, aud=[idp.client_id, "other"], azp="other"))


def test_wrong_nonce_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    refused(sign_in(TestClient(app), cfg, idp, nonce="not-the-one-we-sent"))


def test_alg_none_and_hmac_tokens_are_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)

    def unsigned(claims):
        h = b64url(json.dumps({"alg": "none", "typ": "JWT", "kid": idp.kid}).encode())
        return f"{h}.{b64url(json.dumps(claims).encode())}."

    idp.next_id_token = unsigned
    refused(sign_in(TestClient(app), cfg, idp))
    idp.next_id_token = lambda claims: jwt.encode(claims, "x" * 32, algorithm="HS256", headers={"kid": idp.kid})
    refused(sign_in(TestClient(app), cfg, idp))
    with pytest.raises(sso.SSOError, match="algorithm"):
        sso.verify_id_token(unsigned(idp.claims_for("n")), cfg.sso, "n")


def test_replayed_state_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    client = TestClient(app)
    code, state = idp.authorize(start(client, cfg.id))
    session_of(client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False))

    code2, _ = idp.authorize(start(client, cfg.id))  # a fresh code, but the old state
    client.cookies.clear()
    refused(client.get("/sso/callback", params={"code": code2, "state": state}, follow_redirects=False), 400)


def test_state_from_another_browser_is_refused_and_burned(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    victim, attacker = TestClient(app), TestClient(app)
    code, state = idp.authorize(start(attacker, cfg.id))
    refused(victim.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False), 400)
    # The state was used up by the failed attempt, so the attacker can't finish either.
    refused(attacker.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False), 400)


def test_expired_flow_is_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    client = TestClient(app)
    code, state = idp.authorize(start(client, cfg.id))
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.sso_flows SET expires_at = now() - interval '1 second' WHERE tenant_id = %s",
                     (cfg.id,))
    refused(client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False), 400)


# ---------------------------------------------------------------------------- users and roles


def test_unknown_groups_map_to_no_roles(idps, sso_tenant):
    assert sso.map_roles(ROLE_MAP, ["Domain Users", "OPS-TEAM", "ops-team-2"]) == set()
    assert sso.map_roles(ROLE_MAP, "ops-team") == set()  # a string, not a list
    assert sso.map_roles(ROLE_MAP, None) == set()
    assert sso.map_roles(ROLE_MAP, ["ops-team", "nope"]) == {"ops_manager"}

    idp = idps()
    cfg = sso_tenant(idp)
    refused(sign_in(TestClient(app), cfg, idp, groups=["Domain Users"]), 403)
    refused(sign_in(TestClient(app), cfg, idp, groups=None), 403)


def test_idp_can_narrow_roles_but_never_grant_more_than_declared(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    # lee is declared counter_staff; the IdP putting lee in ops-team doesn't make lee an ops manager
    refused(sign_in(TestClient(app), cfg, idp, email="lee@northwind.example", groups=["ops-team"]), 403)
    p = session_of(sign_in(TestClient(app), cfg, idp, email="LEE@northwind.example", groups=["counter", "ops-team"]))
    assert (p.user_id, p.roles) == ("lee", frozenset({"counter_staff"}))


def test_undeclared_or_unverified_users_are_refused(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    refused(sign_in(TestClient(app), cfg, idp, email="stranger@northwind.example"), 403)
    refused(sign_in(TestClient(app), cfg, idp, email_verified=False), 403)
    refused(sign_in(TestClient(app), cfg, idp, email=None), 403)


# ---------------------------------------------------------------------------- configuration


def test_missing_secret_is_a_clean_error(idps, sso_tenant, monkeypatch):
    idp = idps()
    cfg = sso_tenant(idp)
    monkeypatch.delenv(cfg.sso.client_secret_env)
    r = TestClient(app).get(f"/sso/{cfg.id}/login", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 503 and "available right now" in r.text and "Traceback" not in r.text
    assert "location" not in r.headers and "ap_sso" not in r.cookies  # nobody is sent to the IdP
    with pytest.raises(sso.SSOUnavailable, match=cfg.sso.client_secret_env):
        sso.client_secret(cfg.sso)


def test_unreachable_idp_is_a_clean_error(idps, sso_tenant):
    idp = idps()
    cfg = sso_tenant(idp)
    idp.stop()
    assert TestClient(app).get(f"/sso/{cfg.id}/login", follow_redirects=False).status_code == 503


def test_config_never_holds_the_secret_and_needs_https(idps):
    base = {"client_id": "x", "client_secret_env": "ACME_OIDC_SECRET"}
    with pytest.raises(ValueError):
        TenantConfig.model_validate({**_raw(), "sso": {**base, "issuer": "http://idp.acme.example"}})
    with pytest.raises(ValueError):  # a literal secret where the variable name goes
        TenantConfig.model_validate({**_raw(), "sso": {**base, "issuer": "https://idp.acme.example",
                                                        "client_secret_env": "s3cr3t-Value!"}})
    with pytest.raises(ValueError):  # no inline secrets at all
        TenantConfig.model_validate({**_raw(), "sso": {**base, "issuer": "https://idp.acme.example",
                                                        "client_secret": "s3cr3t"}})
    ok = TenantConfig.model_validate({**_raw(), "sso": {**base, "issuer": "https://idp.acme.example"}})
    assert "ACME_OIDC_SECRET" in json.dumps(ok.public_json())


def test_tenant_without_sso_has_no_sso_login(make_tenant):
    cfg = make_tenant()
    assert TestClient(app).get(f"/sso/{cfg.id}/login", follow_redirects=False).status_code == 404
    assert TestClient(app).get("/sso/no-such-client/login", follow_redirects=False).status_code == 404
    assert TestClient(app).get("/sso/start", params={"tenant": "https://evil.example"},
                               follow_redirects=False).status_code == 404


def test_eval_sandboxes_never_take_the_issuer(idps, sso_tenant):
    from agentplatform.evals import _sandbox

    cfg = sso_tenant(idps())
    assert _sandbox(cfg).sso is None


# ---------------------------------------------------------------------------- pages and demo


def test_login_page_offers_sso_only_when_a_client_has_it(idps, sso_tenant, monkeypatch):
    sso_tenant(idps())
    page = TestClient(app).get("/login")
    assert "Sign in with your identity provider" in page.text and 'action="/sso/start"' in page.text
    r = TestClient(app).get("/sso/start", params={"tenant": "northwind-hvac"}, follow_redirects=False)
    assert r.headers["location"] == "/sso/northwind-hvac/login"

    monkeypatch.setattr(sso, "any_tenant_has_sso", lambda: False)
    assert "identity provider" not in TestClient(app).get("/login").text


def test_sso_is_off_in_demo_mode(idps, sso_tenant, monkeypatch):
    idp = idps()
    cfg = sso_tenant(idp)
    client = TestClient(app)
    location = start(client, cfg.id)
    code, state = idp.authorize(location)
    monkeypatch.setenv("DEMO_MODE", "1")
    assert client.get(f"/sso/{cfg.id}/login", follow_redirects=False).status_code == 404
    assert client.get("/sso/start", params={"tenant": cfg.id}, follow_redirects=False).status_code == 404
    refused(client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False), 404)
    assert "identity provider" not in client.get("/login").text


def _raw() -> dict:
    from conftest import TEMPLATE

    return {**TEMPLATE, "id": "t-config-only"}



def test_runs_keep_the_narrower_session_roles(make_tenant, add_doc):
    """A session that the IdP narrowed stays narrow inside agent runs, too."""
    from conftest import dealer_application

    from agentplatform.identity import Principal
    from agentplatform.models import Final, ScriptedModel, ToolCall
    from agentplatform.runtime import run_agent

    cfg = make_tenant(users=[{"id": "dana", "email": "dana@northwind.example",
                              "roles": ["ops_manager", "counter_staff"]}])
    doc = add_doc(cfg.id, "App", dealer_application("Acme", "Jo Park", "jo@acme.example"))
    model = ScriptedModel([ToolCall("crm_upsert_contact", {
        "name": "Jo Park", "email": "jo@acme.example", "source_document_id": doc}), Final("done")])
    result = run_agent(Principal("dana", cfg.id, frozenset({"counter_staff"})), "document_intake", "x", model)
    assert result.blocked_actions == 1


def test_sign_ins_and_refusals_are_audited_without_tokens(idps, sso_tenant):
    from agentplatform.db import control_plane_tx

    idp = idps()
    cfg = sso_tenant(idp)
    session_of(sign_in(TestClient(app), cfg, idp))
    now = int(time.time())
    refused(sign_in(TestClient(app), cfg, idp, iat=now - 7200, exp=now - 3600))
    with control_plane_tx() as conn:
        rows = conn.execute("""SELECT user_id, decision, reason, result FROM platform.audit_events
                                WHERE tenant_id = %s AND event_type = 'sign_in' ORDER BY id""", (cfg.id,)).fetchall()
    assert [r["decision"] for r in rows] == ["allow", "deny"]
    assert "expired" in rows[1]["reason"]
    blob = str(rows)
    assert "eyJ" not in blob and idp.client_secret not in blob  # no tokens or secrets in the audit trail
