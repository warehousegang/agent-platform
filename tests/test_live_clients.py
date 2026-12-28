"""Engineers manage live clients from the command line, through the site (FAC-198, ADR 0034).

The command line here talks to a real server on this machine. The staff list is real; their provider is a stand-in.
"""

import json
import re
import stat
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
import yaml
from fastapi.testclient import TestClient
from test_connect_sign_in import client_id  # noqa: F401
from test_documents_page import engineer, rows, signed_in
from test_staff_sign_in import ALEX, SAM, okta, sign_in  # noqa: F401

from agentplatform import cli, evals, live, live_clients, terminal
from agentplatform.api import app
from agentplatform.db import control_plane_tx
from agentplatform.identity import issue_user_token
from agentplatform.web import COOKIE, _assigned_configs

VERIFIER = "v" * 60
ASK = {"port": 5000, "challenge": terminal.challenge_for(VERIFIER), "state": "s" * 32}


@pytest.fixture(autouse=True)
def staff(monkeypatch, tmp_path):
    def listed(*people):
        monkeypatch.setenv("PLATFORM_STAFF", json.dumps(
            {"sso": {"issuer": "https://staff.example", "client_id": "x"}, "people": people}))
    listed(ALEX, SAM)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return listed


@pytest.fixture
def now(monkeypatch):
    """Run the client's tests before answering, instead of beside it."""
    monkeypatch.setattr(live_clients, "threading", SimpleNamespace(
        Thread=lambda target, args, **_: SimpleNamespace(start=lambda: target(*args))))


def agree(web, **over):
    r = web.post("/terminal", data=ASK | over)
    return r, parse_qs(urlsplit(r.headers.get("location", "")).query).get("code", [""])[0]


def trade(code, verifier=VERIFIER):
    return TestClient(app).post("/v1/terminal/token", json={"code": code, "verifier": verifier})


def api(user="alex"):
    token = trade(agree(engineer(user))[1]).json()["token"]
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def config(tenant):
    with control_plane_tx() as conn:
        return next(c for c in _assigned_configs(conn, "alex") if c.id == tenant)


def fetched(web, tenant):
    got = web.get(f"/v1/live/clients/{tenant}").json()
    return got["config"], got["version"]


def push(web, tenant, sent, base, what="save"):
    return web.post(f"/v1/live/clients/{tenant}/{what}", json={"config": sent, "base": base})


def outcome(web, tenant, r):
    assert r.status_code == 202, r.text
    return web.get(f"/v1/live/clients/{tenant}/changes/{r.json()['change']}").json()


def log(tenant):
    return [r for r in rows(tenant, "SELECT user_id, event_type, result FROM platform.audit_events ORDER BY id")
            if r["event_type"].startswith("config")]


# ---------------------------------------------------------------------------- signing in


def test_a_code_works_once_and_only_for_the_terminal_that_asked():
    r, code = agree(engineer())
    assert r.status_code == 303 and r.headers["location"].startswith("http://127.0.0.1:5000/?code=")
    assert trade(code).json()["user"] == "alex"
    assert trade(code).status_code == 401
    assert trade(agree(engineer())[1], "w" * 60).status_code == 401  # someone who only saw the code

    _, late = agree(engineer())
    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.terminal_codes SET expires_at = now()")
    assert trade(late).status_code == 401


def test_only_engineers_who_are_signed_in_can_agree(make_tenant):
    cfg = make_tenant()
    assert signed_in(cfg.id).post("/terminal", data=ASK).status_code == 403
    assert signed_in("platform", "sam", ["platform_admin"]).post("/terminal", data=ASK).status_code == 403
    assert TestClient(app, follow_redirects=False).post("/terminal", data=ASK).status_code == 401
    for bad in ({"port": 80}, {"challenge": "short"}, {"state": "x\r\nSet-Cookie: a=b"}):
        assert agree(engineer(), **bad)[0].status_code == 400
    asked = engineer().get("/terminal", params=ASK).text
    assert "act as you" in asked and "agentplatform login" in asked  # nothing happens before they agree


def test_signing_in_first_leads_back_to_the_waiting_terminal(okta):  # noqa: F811
    idp, web = okta(), TestClient(app)
    first = web.get("/terminal", params=ASK, follow_redirects=False)
    assert first.headers["location"] == "/sso/platform/login"
    back = sign_in(web, "platform", idp, email="alex@switchyard.example")
    assert back.headers["location"].startswith("/terminal?port=5000&")
    assert sign_in(web, "platform", idp, email="alex@switchyard.example").headers["location"] == "/"
    web.cookies.set("ap_next", "https://evil.example", path="/sso")
    assert sign_in(web, "platform", idp, email="alex@switchyard.example").headers["location"] == "/"


def test_a_browser_session_and_a_terminal_token_are_not_interchangeable(client_id):  # noqa: F811
    session = issue_user_token("alex", "platform", ["fde"])
    assert TestClient(app).get("/v1/live/clients", headers={"Authorization": f"Bearer {session}"}).status_code == 401
    token = api().headers["authorization"].split()[1]
    web = TestClient(app, cookies={COOKIE: token}, follow_redirects=False)
    assert web.get("/fde").headers["location"] == "/login"
    assert TestClient(app).get("/v1/admin/scoreboard", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_someone_taken_off_the_staff_list_is_out_at_once(client_id, staff):  # noqa: F811
    web = api()
    assert web.get(f"/v1/live/clients/{client_id}").status_code == 200
    staff(SAM)
    assert web.get(f"/v1/live/clients/{client_id}").status_code == 401
    staff(ALEX | {"roles": ["platform_admin"]}, SAM)
    assert web.get("/v1/live/clients").status_code == 401


# ---------------------------------------------------------------------------- changing a client


def test_engineers_reach_only_their_own_clients_and_see_no_emails(client_id, now):  # noqa: F811
    mine, theirs = api(), api("sam")
    assert client_id in [c["id"] for c in mine.get("/v1/live/clients").json()]
    assert client_id not in [c["id"] for c in theirs.get("/v1/live/clients").json()]
    sent, base = fetched(mine, client_id)
    assert "@" not in json.dumps(sent["users"]) and {u["id"] for u in sent["users"]} == {
        u.id for u in config(client_id).users}
    assert theirs.get(f"/v1/live/clients/{client_id}").status_code == 404
    for what in ("check", "test", "save"):
        assert push(theirs, client_id, sent, base, what).status_code == 404
    change = push(mine, client_id, sent, base, "test").json()["change"]
    assert theirs.get(f"/v1/live/clients/{client_id}/changes/{change}").status_code == 404


def test_a_change_that_passes_is_used_and_logged(client_id, now):  # noqa: F811
    web, before = api(), config(client_id)
    sent, base = fetched(web, client_id)
    sent["agents"]["document_intake"]["instructions_extra"] = "Save the buyer, never the driver."
    sent["users"].append({"id": "new-person", "email": "new@t.example", "roles": ["staff"]})
    assert web.post(f"/v1/live/clients/{client_id}/check", json={"config": sent}).json()["changed"] == [
        "agents", "users"]
    assert outcome(web, client_id, push(web, client_id, sent, base, "test"))["outcome"] == "passed"
    assert config(client_id) == before and log(client_id) == []  # a test changes nothing

    assert outcome(web, client_id, push(web, client_id, sent, base))["outcome"] == "saved"
    after = config(client_id)
    assert after.agents["document_intake"].instructions_extra == "Save the buyer, never the driver."
    kept = {u.id: u for u in after.users}
    assert kept.pop("new-person").email == "new@t.example" and kept == {u.id: u for u in before.users}
    assert after.model_copy(update={"agents": before.agents, "users": before.users}) == before
    [entry] = log(client_id)
    assert entry["user_id"] == "alex" and entry["event_type"] == "config_changed"
    assert entry["result"]["changed"] == ["agents", "users"]


def test_a_change_that_fails_its_tests_is_not_used(client_id, now, monkeypatch):  # noqa: F811
    web, before = api(), config(client_id)
    sent, base = fetched(web, client_id)
    sent["agents"]["document_intake"]["instructions_extra"] = "Anything."
    monkeypatch.setattr(evals, "gate_verdict", lambda summary: (False, ["a scenario leaked data across a boundary"]))
    got = outcome(web, client_id, push(web, client_id, sent, base))
    assert got["outcome"] == "refused" and "leaked" in got["reasons"][0]
    assert config(client_id) == before and [e["event_type"] for e in log(client_id)] == ["config_not_changed"]


def test_a_change_made_on_the_site_is_never_overwritten(client_id, now, monkeypatch):  # noqa: F811
    web = api()
    sent, base = fetched(web, client_id)
    sent["value"]["minutes_saved_per_document"] = 7

    def on_the_site():
        with control_plane_tx() as conn:
            conn.execute("UPDATE platform.users SET roles = '{staff}' WHERE tenant_id = %s", (client_id,))
    real = evals.run_suite
    monkeypatch.setattr(evals, "run_suite", lambda *a, **kw: (on_the_site(), real(*a, **kw))[1])
    got = outcome(web, client_id, push(web, client_id, sent, base))
    assert got["outcome"] == "failed" and "changed on the site" in got["reasons"][0]
    assert config(client_id).value.minutes_saved_per_document != 7
    assert push(web, client_id, sent, base).status_code == 409  # and before the tests, once it's known
    assert push(web, client_id, sent, "").status_code == 409


@pytest.mark.parametrize("change, why", [
    ({"sso": {"issuer": "https://mine.example", "client_id": "x"}}, "an admin approves"),
    ({"connectors": {"crm_sandbox_upsert": {"secret": "HUBSPOT_TOKEN_OTHER"}}}, "name secrets"),
    ({"ingest": {"secret": "INGEST_TOKEN_OTHER", "run_as": "x"}}, "names a secret"),
    ({"team": {"fdes": ["alex", "friend"]}}, "admin's decision"),
    ({"evals": {"pass_bar": 0.1}}, "not down"),
    ({"model": {"provider": "anthropic", "name": "claude-opus-5-6"}}, "doesn't offer"),
    ({"id": "platform-two"}, "keeps its ID"),
    ({"roles": "everyone"}, "roles"),
])
def test_what_one_engineer_may_not_change(client_id, now, change, why):  # noqa: F811
    web, before = api(), config(client_id)
    sent, base = fetched(web, client_id)
    sent |= {k: sent["evals"] | v if k == "evals" else v for k, v in change.items()}
    r = push(web, client_id, sent, base)
    assert r.status_code == 422 and why in " ".join(r.json()["detail"])
    assert why in " ".join(web.post(f"/v1/live/clients/{client_id}/check", json={"config": sent}).json()["errors"])
    assert config(client_id) == before


def test_whose_email_signs_in_cannot_be_changed(client_id, now):  # noqa: F811
    web = api()
    sent, base = fetched(web, client_id)
    sent["users"][0]["email"] = "alex@switchyard.example"
    r = push(web, client_id, sent, base)
    assert r.status_code == 422 and "decides who signs in" in r.text


def test_people_keep_their_passkeys(client_id, now):  # noqa: F811
    person = config(client_id).users[0]
    with control_plane_tx() as conn:
        conn.execute("""INSERT INTO platform.passkeys (credential_id, tenant_id, user_id, email, public_key, sign_count)
                        VALUES (%s, %s, %s, %s, 'key', 0)""", (client_id.encode(), client_id, person.id, person.email))
    web = api()
    sent, base = fetched(web, client_id)
    sent["value"]["minutes_per_review"] = 9
    assert outcome(web, client_id, push(web, client_id, sent, base))["outcome"] == "saved"
    with control_plane_tx() as conn:
        assert conn.execute("SELECT 1 FROM platform.passkeys WHERE tenant_id = %s", (client_id,)).fetchone()


def test_clients_kept_in_the_platforms_own_files_are_refused(make_tenant, now):
    cfg = make_tenant(team={"fdes": ["alex"]})
    web = api()
    sent, base = fetched(web, cfg.id)
    assert push(web, cfg.id, sent, base, "test").status_code == 422


# ---------------------------------------------------------------------------- the command line itself


@pytest.fixture
def site():
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    running = threading.Thread(target=server.run, daemon=True)
    running.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    running.join(10)


def browser(page):
    """What the engineer does there: they're signed in, look at the page and agree."""
    def go():
        cookies = {COOKIE: issue_user_token("alex", "platform", ["fde"])}
        text = httpx.get(page, cookies=cookies).text
        form = dict(re.findall(r'name="(port|challenge|state)" value="([^"]+)"', text))
        asked = urlsplit(page)
        httpx.get(f"http://127.0.0.1:{form['port']}/?code=forged&state=wrong")  # another program on this computer
        httpx.post(f"{asked.scheme}://{asked.netloc}/terminal", data=form, cookies=cookies, follow_redirects=True)
    threading.Thread(target=go, daemon=True).start()


def test_from_signing_in_to_a_changed_client(site, client_id, tmp_path, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(live.login, "__defaults__", (browser,))
    monkeypatch.setattr(live, "ASK_AGAIN_SECONDS", 0.05)
    at = ["--dir", str(tmp_path / "clients")]

    def run(*argv):
        code = cli.main(["live", *argv])
        said = capsys.readouterr()
        return code, said.out + said.err
    assert run("list")[0] == 1
    assert cli.main(["login", site]) == 0
    saved = tmp_path / "config" / "agentplatform" / "login.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert client_id in run("list")[1]

    assert run("pull", client_id, *at)[0] == 0
    path = tmp_path / "clients" / "tenants" / f"{client_id}.yaml"
    assert "the same as on the site" in run("check", client_id, *at)[1]
    mine = yaml.safe_load(path.read_text())
    mine["value"]["minutes_saved_per_document"] = 12
    path.write_text(yaml.safe_dump(mine))
    assert "changes: value" in run("check", client_id, *at)[1]
    code, said = run("pull", client_id, *at)
    assert code == 1 and "--force" in said and yaml.safe_load(path.read_text()) == mine
    assert run("test", client_id, *at)[0] == 0 and config(client_id).value.minutes_saved_per_document != 12
    code, said = run("push", client_id, *at)
    assert code == 0 and "uses these settings now" in said
    assert config(client_id).value.minutes_saved_per_document == 12
    assert "the same as on the site" in run("check", client_id, *at)[1]
    assert run("pull", "../../etc", *at)[0] == 1


def test_a_token_that_ran_out_says_so(tmp_path, capsys):
    live._write(live._login_file(), json.dumps({"site": "https://x.example", "token": "t", "expires_at": 1}))
    assert cli.main(["live", "list"]) == 1 and "your hour is up" in capsys.readouterr().err
