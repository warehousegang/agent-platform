"""Signing in with an invite link and a passkey, for clients without their own provider (FAC-193, ADR 0029)."""

import re

import psycopg
import pytest
from fake_passkey import Device
from fastapi.testclient import TestClient
from test_connect_sign_in import admin, answer, ask, client_id  # noqa: F401
from test_documents_page import engineer, rows, signed_in, typed
from test_staff_sign_in import okta  # noqa: F401

from agentplatform import onboarding
from agentplatform.api import app
from agentplatform.config import sync_tenants
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import verify_user_token
from agentplatform.web import COOKIE


def browser():
    return TestClient(app, follow_redirects=False)


def change(tenant, person, action="link", who=None):
    return (who or admin()).post(f"/admin/people/{tenant}/{person}", data={"action": action})


def link(tenant, person):
    r = change(tenant, person)
    assert r.status_code == 200, r.text
    return re.search(r"http://testserver/join#([\w-]+)", r.text).group(1)


def join(token, device, at=None):
    at = at or browser()
    asked = at.post("/passkeys/join", json={"token": token})
    if asked.status_code != 200:
        return asked
    return at.post("/passkeys/new", json={"credential": device.create(asked.json()["options"])})


def sign_in(device, at=None):
    at = at or browser()
    asked = at.post("/passkeys/start").json()["options"]
    return at.post("/passkeys/sign-in", json={"credential": device.get(asked)})


def session(r):
    assert r.status_code == 200, r.text
    p = verify_user_token(r.cookies[COOKIE])
    return p.user_id, p.tenant_id, p.roles


def refused(r):
    assert r.status_code == 403 and COOKIE not in r.cookies, r.text
    return r.json()["detail"]


def member(tenant, person="jo"):
    device = Device()
    session(join(link(tenant, person), device))
    return device


def log_of(tenant):
    return rows(tenant, "SELECT user_id, event_type, decision, reason, result FROM platform.audit_events ORDER BY id")


def edit(sql, *args):
    with control_plane_tx() as conn:
        conn.execute(sql, args)


def test_an_invited_person_signs_in_as_themselves(client_id):  # noqa: F811
    other = onboarding.new_client(**typed(), fde="alex")
    sync_tenants([other], added_by="alex")
    jo, sam, theirs = Device(), member(client_id, "sam"), member(other.id)
    who = browser().post("/passkeys/join", json={"token": link(client_id, "jo")}).json()
    assert who["email"] == "jo@acme.example"
    assert who["options"]["authenticatorSelection"]["userVerification"] == "required"
    assert session(join(link(client_id, "jo"), jo)) == ("jo", client_id, {"ops_lead", "staff"})
    assert session(sign_in(jo)) == ("jo", client_id, {"ops_lead", "staff"})
    assert session(sign_in(sam)) == ("sam", client_id, {"staff"})
    assert session(sign_in(theirs)) == ("jo", other.id, {"ops_lead", "staff"})
    page = admin().get(f"/admin/people/{client_id}").text
    assert page.count("Has a passkey") == 2 and "/passkeys" not in page


def test_a_link_works_once(client_id):  # noqa: F811
    token = link(client_id, "jo")
    assert browser().post("/passkeys/join", json={"token": token}).status_code == 200  # looking doesn't use it up
    first, second = browser(), browser()
    asked = [b.post("/passkeys/join", json={"token": token}).json()["options"] for b in (first, second)]
    mine, late = Device(), Device()
    session(first.post("/passkeys/new", json={"credential": mine.create(asked[0])}))
    refused(second.post("/passkeys/new", json={"credential": late.create(asked[1])}))  # opened before it was used
    assert "already used" in refused(join(token, Device()))
    refused(sign_in(late))
    session(sign_in(mine))


def test_an_old_or_invented_link_is_refused(client_id):  # noqa: F811
    token = link(client_id, "jo")
    [made] = rows_of("SELECT expires_at - made_at AS lasts FROM platform.passkey_invites WHERE tenant_id = %s",
                     client_id)
    assert made["lasts"].days == 7
    edit("UPDATE platform.passkey_invites SET expires_at = now() WHERE tenant_id = %s", client_id)
    refused(join(token, Device()))
    refused(join("x" * 43, Device()))


def rows_of(sql, *args):
    with control_plane_tx() as conn:
        return conn.execute(sql, args).fetchall()


def test_a_new_link_ends_the_old_link_and_passkey(client_id):  # noqa: F811
    old = link(client_id, "jo")
    lost, sam = member(client_id), member(client_id, "sam")
    refused(join(old, Device()))
    new = link(client_id, "jo")
    refused(sign_in(lost))
    session(sign_in(sam))
    session(join(new, Device()))
    change(client_id, "sam", "stop")
    refused(sign_in(sam))


def test_only_an_admin_makes_links(client_id):  # noqa: F811
    for who in (engineer(), signed_in(client_id, "jo", ["ops_lead", "staff"])):
        assert change(client_id, "jo", who=who).status_code == 403
        assert change(client_id, "jo", "stop", who=who).status_code == 403
        assert who.get(f"/admin/people/{client_id}").status_code == 403
    assert change(client_id, "jo", who=browser()).headers["location"] == "/login"
    assert change(client_id, "nobody").status_code == 409
    assert admin().get("/admin/people/platform").status_code == 404
    assert rows_of("SELECT 1 FROM platform.passkey_invites WHERE tenant_id = %s", client_id) == []


def test_a_client_with_its_own_provider_cannot_use_passkeys(okta, client_id):  # noqa: F811
    jo, waiting = member(client_id), link(client_id, "sam")
    ask(client_id, okta(staff=False))
    session(sign_in(jo))  # asking changes nothing
    assert answer(client_id, admin()).status_code == 303
    refused(sign_in(jo))
    refused(join(waiting, Device()))
    assert change(client_id, "jo").status_code == 409


@pytest.mark.parametrize("wrong", ["address", "site", "key", "person not checked", "copied"])
def test_a_wrong_answer_is_refused(client_id, wrong):  # noqa: F811
    device = member(client_id)
    if wrong == "address":
        device.origin = "https://switchyard.example"
    elif wrong == "site":
        device.site = "switchyard.example"
    elif wrong == "key":
        device.key = Device().key
    elif wrong == "person not checked":
        device.checked_person = False
    else:
        device.count = 0  # a copy of the passkey that's behind the real one
    refused(sign_in(device))
    last = log_of(client_id)[-1]
    assert (last["user_id"], last["event_type"], last["decision"]) == ("jo", "sign_in", "deny")


@pytest.mark.parametrize("wrong", ["origin", "site", "checked_person"])
def test_a_wrong_new_passkey_is_refused(client_id, wrong):  # noqa: F811
    device = Device()
    setattr(device, wrong, {"origin": "https://switchyard.example", "site": "switchyard.example"}.get(wrong, False))
    refused(join(link(client_id, "jo"), device))
    assert rows_of("SELECT 1 FROM platform.passkeys WHERE tenant_id = %s", client_id) == []


def test_an_answer_counts_once_in_the_browser_that_asked(client_id):  # noqa: F811
    device, at = member(client_id), browser()
    asked = at.post("/passkeys/start").json()["options"]
    question = at.cookies["ap_passkey"]
    given = {"credential": device.get(asked)}
    elsewhere = browser()
    elsewhere.post("/passkeys/start")
    refused(elsewhere.post("/passkeys/sign-in", json=given))
    session(at.post("/passkeys/sign-in", json=given))
    edit("UPDATE platform.passkeys SET sign_count = 0 WHERE tenant_id = %s", client_id)
    replay = browser()
    replay.cookies.set("ap_passkey", question, path="/passkeys")
    refused(replay.post("/passkeys/sign-in", json=given))

    slow = browser()
    asked = slow.post("/passkeys/start").json()["options"]
    edit("UPDATE platform.passkey_challenges SET expires_at = now()")
    refused(slow.post("/passkeys/sign-in", json={"credential": device.get(asked)}))


def test_a_sign_in_question_cannot_add_a_passkey(client_id):  # noqa: F811
    device, at = Device(), browser()
    asked = at.post("/passkeys/start").json()["options"]
    refused(at.post("/passkeys/new", json={"credential": device.create(asked)}))


def test_a_passkey_cannot_be_claimed_by_someone_else(client_id):  # noqa: F811
    jo = member(client_id)
    refused(join(link(client_id, "sam"), jo))
    assert session(sign_in(jo))[0] == "jo"


@pytest.mark.parametrize("credential", [{}, {"id": 5}, {"id": "a"}, {"id": "****", "response": None},
                                        {"id": "AAAA", "rawId": "AAAA", "type": "public-key", "response": {}}])
def test_nonsense_is_refused(client_id, credential):  # noqa: F811
    at = browser()
    at.post("/passkeys/start")
    refused(at.post("/passkeys/sign-in", json={"credential": credential}))
    at.post("/passkeys/join", json={"token": link(client_id, "jo")})
    refused(at.post("/passkeys/new", json={"credential": credential}))


def test_only_people_the_client_lists_now(client_id):  # noqa: F811
    jo, sam = member(client_id), member(client_id, "sam")
    edit("UPDATE platform.users SET roles = '{staff}' WHERE tenant_id = %s AND id = 'jo'", client_id)
    assert session(sign_in(jo))[2] == {"staff"}  # today's roles, not the ones it was made with
    waiting = link(client_id, "sam")
    edit("UPDATE platform.users SET email = 'new@acme.example' WHERE tenant_id = %s AND id = 'sam'", client_id)
    refused(join(waiting, sam))  # the id now belongs to someone else
    edit("DELETE FROM platform.users WHERE tenant_id = %s AND id = 'jo'", client_id)
    refused(sign_in(jo))


def test_every_step_is_logged_without_the_link(client_id):  # noqa: F811
    token = link(client_id, "jo")
    device = Device()
    join(token, device)
    sign_in(device)
    change(client_id, "jo", "stop")
    log = [e for e in log_of(client_id) if e["event_type"] != "client_added"]
    assert [(e["user_id"], e["event_type"]) for e in log] == [
        ("kim", "sign_in_link_made"), ("jo", "passkey_added"), ("jo", "sign_in"), ("jo", "sign_in"),
        ("kim", "sign_in_stopped")]
    assert token not in str(log) and log[3]["result"] == {"method": "passkey", "roles": ["ops_lead", "staff"]}
    assert token not in str(rows_of("SELECT * FROM platform.passkey_invites"))


def test_the_database_keeps_sign_ins_from_the_app(client_id):  # noqa: F811
    member(client_id)
    for table in ("passkeys", "passkey_invites", "passkey_challenges"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(client_id) as conn:
            conn.execute(f"SELECT 1 FROM platform.{table}")
        [t] = rows_of("SELECT relrowsecurity AND relforcerowsecurity AS on FROM pg_class WHERE oid = %s::regclass",
                      f"platform.{table}")
        assert t["on"]


def test_the_demo_has_no_passkeys(client_id, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DEMO_MODE", "1")
    assert browser().get("/join").status_code == 404
    assert browser().post("/passkeys/start").status_code == 404
    assert browser().post("/passkeys/join", json={"token": "x" * 43}).status_code == 404
    assert change(client_id, "jo").status_code == 403
    assert "passkey" not in browser().get("/login").text


def test_the_site_address_decides_where_passkeys_work(client_id, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PLATFORM_PUBLIC_URL", "https://switchyard.example")
    r = change(client_id, "jo")
    token = re.search(r"https://switchyard\.example/join#([\w-]+)", r.text).group(1)
    device = Device("https://switchyard.example", "switchyard.example")
    at = TestClient(app, base_url="https://switchyard.example")
    session(join(token, device, at))
    session(sign_in(device, at))
    device.site, device.origin = "testserver", "http://testserver"
    refused(sign_in(device, at))


def test_the_wheel_has_the_page_script():
    import tomllib

    from conftest import ROOT

    data = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["agentplatform"]
    assert "static/*.js" in data and browser().get("/static/passkey.js").status_code == 200
