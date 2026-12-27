"""Platform staff sign in through the platform's own identity provider, and no secret is shared (FAC-183, ADR 0025).

``OktaLike`` does what Okta's documentation says: it offers a groups scope and sends groups only when that's asked
for, and it checks the platform's signature against the public key the site serves. It isn't Okta.
"""

import json
import urllib.parse

import jwt
import psycopg
import pytest
from fake_idp import FakeIdP
from fastapi.testclient import TestClient
from test_sso import ROLE_MAP, idps, refused, session_of, sso_tenant, start  # noqa: F401

from agentplatform import sso
from agentplatform.api import app
from agentplatform.config import SSOConfig, sync_tenants
from agentplatform.db import control_plane_tx
from agentplatform.serve import UnsafeConfig, check_staff

ALEX = {"id": "alex", "email": "alex@switchyard.example", "roles": ["fde"]}
SAM = {"id": "sam", "email": "Sam@switchyard.example", "roles": ["fde", "platform_admin"]}


class OktaLike(FakeIdP):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.statements, self.used = [], set()

    def _handler(self):
        class Handler(super()._handler()):
            def _send(self, status, body):
                if "authorization_endpoint" in body:
                    body["scopes_supported"] = ["openid", "email", "profile", "groups"]
                super()._send(status, body)

        return Handler

    def authorize(self, login_location, **claims):
        code, state = super().authorize(login_location, **claims)
        asked = urllib.parse.parse_qs(urllib.parse.urlsplit(login_location).query)["scope"][0].split()
        if "groups" not in asked:
            del self.codes[code]["claims"]["groups"]
        return code, state

    def _token_response(self, form, auth):
        [key] = TestClient(app).get("/sso/keys").json()["keys"]
        statement = form.get("client_assertion", "")
        self.statements.append(statement)
        try:
            assert form["client_assertion_type"] == "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
            assert jwt.get_unverified_header(statement)["kid"] == key["kid"] and not auth
            said = jwt.decode(statement, jwt.PyJWK(key).key, algorithms=["ES256"], audience=f"{self.issuer}/token",
                              issuer=self.client_id, options={"require": ["exp", "iat", "jti", "sub"]})
            assert said["sub"] == self.client_id and said["exp"] - said["iat"] <= 3600 and said["jti"] not in self.used
        except (AssertionError, KeyError, jwt.PyJWTError):
            return 401, {"error": "invalid_client"}
        self.used.add(said["jti"])
        return super()._token_response(form, self._basic())

    def _basic(self):
        import base64
        return "Basic " + base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()


@pytest.fixture
def okta(monkeypatch):
    sso.reset_caches()
    made = []

    def _make(people=(ALEX, SAM), staff=True, **settings):
        made.append(OktaLike())
        if staff:
            monkeypatch.setenv("PLATFORM_STAFF", json.dumps({"people": list(people), "sso": {
                "issuer": made[-1].issuer, "client_id": made[-1].client_id} | settings}))
        return made[-1]

    yield _make
    for i in made:
        i.stop()
    sso.reset_caches()


def sign_in(client, party, idp, **claims):
    code, state = idp.authorize(start(client, party), **claims)
    return client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False)


def staff_log():
    with control_plane_tx() as conn:
        return conn.execute(
            "SELECT user_id, decision, reason, roles FROM platform.staff_sign_ins ORDER BY id").fetchall()


def test_staff_sign_in_with_their_listed_roles(okta):
    idp = okta()
    client = TestClient(app)
    assert "/sso/platform/login" in client.get("/login").text
    p = session_of(sign_in(client, "platform", idp, email="alex@switchyard.example", roles=["platform_admin"]))
    assert (p.user_id, p.tenant_id, p.roles) == ("alex", "platform", frozenset({"fde"}))
    assert client.get("/fde/new-client").status_code == 200 and client.get("/admin").status_code == 403
    assert client.get("/tenant", follow_redirects=False).status_code == 303  # staff still see no client's data

    both = TestClient(app)
    assert session_of(sign_in(both, "platform", idp, email="sam@switchyard.example")).roles == {"fde", "platform_admin"}
    for page in ("/admin", "/fde"):  # each page links to the other
        text = both.get(page).text
        assert 'href="/admin"' in text and 'href="/fde"' in text


def test_unlisted_staff_are_refused(okta):
    idp = okta()
    for claims in ({"email": "dana@northwind.example"}, {"email": "alex@switchyard.example.evil.example"},
                   {"email": "alex@switchyard.example", "email_verified": False}):
        refused(sign_in(TestClient(app), "platform", idp, **claims), 403)


def test_staff_groups_narrow_and_never_add(okta):
    idp = okta(role_map={"engineers": ["fde", "platform_admin"], "admins": ["platform_admin"]})
    alex, sam = {"email": "alex@switchyard.example"}, {"email": "sam@switchyard.example"}
    assert session_of(sign_in(TestClient(app), "platform", idp, groups=["engineers"], **alex)).roles == {"fde"}
    assert session_of(sign_in(TestClient(app), "platform", idp, groups=["admins"], **sam)).roles == {"platform_admin"}
    refused(sign_in(TestClient(app), "platform", idp, groups=["admins"], **alex), 403)


def test_a_clients_provider_cannot_sign_in_staff(okta, idps, sso_tenant):  # noqa: F811
    ours, theirs = okta(), idps()
    sso_tenant(theirs)
    # A valid token from the client's own provider, for a listed staff email, handed to a staff sign-in.
    ours.next_id_token = lambda claims: theirs.mint({**claims, "iss": theirs.issuer})
    refused(sign_in(TestClient(app), "platform", ours, email="alex@switchyard.example"), 403)
    # And one that only claims to be from the staff provider.
    ours.next_id_token = lambda claims: theirs.mint(claims)
    refused(sign_in(TestClient(app), "platform", ours, email="alex@switchyard.example"), 400)


def test_staff_provider_cannot_sign_in_to_a_client(okta, idps, sso_tenant):  # noqa: F811
    ours, theirs = okta(), idps()
    cfg = sso_tenant(theirs)
    theirs.next_id_token = lambda claims: ours.mint({**claims, "iss": ours.issuer})
    code, state = theirs.authorize(start(client := TestClient(app), cfg.id))
    refused(client.get("/sso/callback", params={"code": code, "state": state}, follow_redirects=False), 403)


def test_a_client_cannot_use_the_staff_provider(okta, make_tenant, monkeypatch):
    idp = okta()
    raw = json.loads(json.dumps(make_tenant().model_dump()))
    from agentplatform.config import TenantConfig
    taken = TenantConfig.model_validate(raw | {"sso": {"issuer": idp.issuer, "client_id": "theirs"}})
    with pytest.raises(ValueError, match="platform staff use"):
        sync_tenants([taken])
    # Staff settings that change to a client's provider later stop the start, and sign nobody in until then.
    settings = monkeypatch.delenv("PLATFORM_STAFF") or json.dumps(
        {"people": [ALEX], "sso": {"issuer": idp.issuer, "client_id": idp.client_id}})
    sync_tenants([taken])
    monkeypatch.setenv("PLATFORM_STAFF", settings)
    with pytest.raises(UnsafeConfig, match="same identity provider"):
        check_staff()
    refused(sign_in(TestClient(app), "platform", idp, email="alex@switchyard.example"), 503)


def test_signs_in_without_a_shared_secret(okta, make_tenant, monkeypatch):
    idp = okta(staff=False)
    cfg = make_tenant(sso={"issuer": idp.issuer, "client_id": idp.client_id, "role_map": ROLE_MAP})
    assert session_of(sign_in(TestClient(app), cfg.id, idp)).tenant_id == cfg.id
    assert session_of(sign_in(TestClient(app), cfg.id, idp)).tenant_id == cfg.id
    assert len(set(idp.statements)) == 2  # a new statement each time
    # Another deployment, with another signing secret, isn't this platform.
    monkeypatch.setattr(sso, "sign_in_key", lambda real=sso.sign_in_key: (
        jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(OTHER_KEY)), real()[1]))
    refused(sign_in(TestClient(app), cfg.id, idp), 400)


OTHER_KEY = {"kty": "EC", "crv": "P-256", "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
             "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0", "d": "jpsQnnGQmL-YBIffH1136cspYG6-0iY7X1fCE9-E9LI"}


def test_the_public_key_page_shows_no_private_key(monkeypatch):
    [key] = TestClient(app).get("/sso/keys").json()["keys"]
    assert set(key) == {"kty", "crv", "x", "y", "kid", "use", "alg"}
    assert TestClient(app).get("/sso/keys").json()["keys"] == [key]  # the same after a restart
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "another-secret-of-more-than-32-characters")
    [other] = TestClient(app).get("/sso/keys").json()["keys"]
    assert other["x"] != key["x"] and other["kid"] != key["kid"]


def test_groups_are_asked_for_when_offered(okta, idps, make_tenant, sso_tenant):  # noqa: F811
    offers = okta(staff=False)
    cfg = make_tenant(sso={"issuer": offers.issuer, "client_id": offers.client_id, "role_map": ROLE_MAP})
    assert "scope=openid+email+profile+groups&" in start(TestClient(app), cfg.id)
    assert "scope=openid+email+profile&" in start(TestClient(app), sso_tenant(idps()).id)  # others may refuse it


def test_staff_sign_ins_are_recorded_append_only(okta):
    idp = okta()
    sign_in(TestClient(app), "platform", idp, email="alex@switchyard.example")
    refused(sign_in(TestClient(app), "platform", idp, email="stranger@switchyard.example"))
    allowed, denied = staff_log()[-2:]
    assert (allowed["user_id"], allowed["decision"], allowed["roles"]) == ("alex", "allow", ["fde"])
    assert denied["decision"] == "deny" and "stranger" not in str(denied)
    for change in ("DELETE FROM platform.staff_sign_ins", "UPDATE platform.staff_sign_ins SET user_id = 'x'",
                   "TRUNCATE platform.staff_sign_ins"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"), control_plane_tx() as conn:
            conn.execute(change)


@pytest.mark.parametrize("settings,why", [
    ("{", "PLATFORM_STAFF isn't valid"),
    (json.dumps({"people": [ALEX]}), "sso"),
    (json.dumps({"people": [], "sso": {"issuer": "https://a.example", "client_id": "x"}}), "people"),
    (json.dumps({"people": [ALEX | {"roles": ["ops_manager"]}],
                 "sso": {"issuer": "https://a.example", "client_id": "x"}}), "roles"),
    (json.dumps({"people": [ALEX, SAM | {"email": ALEX["email"].upper()}],
                 "sso": {"issuer": "https://a.example", "client_id": "x"}}), "same id or email"),
    (json.dumps({"people": [ALEX], "sso": {"issuer": "http://a.example", "client_id": "x"}}), "https"),
])
def test_broken_staff_settings_stop_the_start(monkeypatch, settings, why):
    monkeypatch.setenv("PLATFORM_STAFF", settings)
    with pytest.raises(UnsafeConfig, match=why) as exc:
        check_staff()
    assert ALEX["email"] not in str(exc.value)
    assert TestClient(app).get("/sso/platform/login").status_code == 503


def test_staff_sign_in_is_off_in_demo_mode(okta, monkeypatch):
    okta()
    monkeypatch.setenv("DEMO_MODE", "1")
    client = TestClient(app)
    assert "/sso/platform/login" not in client.get("/login").text
    for path in ("/sso/platform/login", "/sso/keys", "/sso/start?tenant=platform"):
        assert client.get(path, follow_redirects=False).status_code == 404


def test_without_staff_settings_there_is_no_staff_sign_in(monkeypatch):
    monkeypatch.delenv("PLATFORM_STAFF", raising=False)
    check_staff()
    assert TestClient(app).get("/sso/platform/login").status_code == 404
    assert SSOConfig(issuer="https://a.example", client_id="x").client_secret_env is None
