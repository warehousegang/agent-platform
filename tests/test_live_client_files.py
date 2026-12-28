"""Clients whose settings are kept in a GitHub repo (FAC-199, ADR 0035).

GitHub is a stand-in here: a server on this machine that signs a job's token and shows its public key, as GitHub does.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from test_connect_sign_in import MANAGERS, answer, ask, client_id  # noqa: F401
from test_connect_sign_in import admin as admin_page
from test_documents_page import engineer, rows
from test_live_clients import api, config, fetched, log, now, push, site, staff  # noqa: F401
from test_sso import idps, sso_tenant  # noqa: F401
from test_staff_sign_in import okta  # noqa: F401

from agentplatform import cli, client_files, evals, live, switch_model
from agentplatform.api import app
from agentplatform.db import control_plane_tx

HERE = "https://switchyard.example"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OWN = {"id": "own-smoke", "description": "This client's own test.", "mode": "model", "user": "writer",
       "task": "application form", "expect": {"status": ["completed"], "contacts": ["rosa@example.com"]},
       "documents": [{"title": "Application form - Lakeside",
                      "body": "Application form\nCompany: Lakeside\nContact: Rosa Diaz\nEmail: rosa@example.com"}]}


def signed(key=KEY, **claims):
    claims = {"iss": client_files.GITHUB, "aud": HERE, "iat": time.time(), "exp": time.time() + 300,
              "repository_owner_id": "123", "repository_id": "456", "event_name": "push", "ref": "refs/heads/main",
              "actor": "alex-gh", "sha": "c0ffee1234", "run_number": "5"} | claims
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256",
                      headers={"kid": "k1"})


@pytest.fixture(autouse=True)
def github(monkeypatch):
    monkeypatch.setenv("PLATFORM_CLIENT_FILES", "someone@123/clients@456")
    monkeypatch.setenv("PLATFORM_PUBLIC_URL", HERE)
    monkeypatch.setattr(client_files, "_signing_key", lambda token: KEY.public_key())


def job(**claims):
    return TestClient(app, headers={"Authorization": f"Bearer {signed(**claims)}"})


def pull_request(**claims):
    return job(**{"event_name": "pull_request", "ref": "refs/pull/7/merge"} | claims)


def file_of(tenant):
    return fetched(api(), tenant)[0]


def send(web, tenant, sent, what="save", tests=()):
    return web.post(f"/v1/files/{tenant}/{what}", json={"config": sent, "tests": list(tests)})


def ended(web, tenant, r):
    assert r.status_code == 202, r.text
    return web.get(f"/v1/files/{tenant}/changes/{r.json()['change']}").json()


@pytest.fixture
def kept(client_id, now):  # noqa: F811
    """A client that already belongs to its file."""
    sent = file_of(client_id)
    assert ended(job(), client_id, send(job(), client_id, sent))["outcome"] == "saved"
    return SimpleNamespace(id=client_id, sent=sent)


# ---------------------------------------------------------------------------- which job may do what


@pytest.mark.parametrize("claims", [
    {"repository_id": "457"}, {"repository_owner_id": "124"}, {"aud": "https://other.example"},
    {"iss": "https://mine.example"}, {"exp": 1}, {"event_name": "pull_request_target"}, {"event_name": "schedule"},
    {"repository_id": None}, {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
])
def test_only_jobs_of_our_own_repo_get_in(client_id, claims):  # noqa: F811
    web = job(**claims)
    assert web.get("/v1/files").status_code == 401
    assert send(web, client_id, file_of(client_id)).status_code == 401


@pytest.mark.parametrize("claims", [
    {"event_name": "pull_request", "ref": "refs/pull/7/merge"}, {"ref": "refs/heads/mine"},
    {"event_name": "pull_request", "ref": "refs/heads/main"},
])
def test_only_main_can_change_a_client(kept, claims):
    web = job(run_number="9", **claims)
    kept.sent["value"]["minutes_per_review"] = 9
    assert send(web, kept.id, kept.sent).status_code == 403
    assert web.post(f"/v1/files/{kept.id}/hand-back").status_code == 403
    assert ended(web, kept.id, send(web, kept.id, kept.sent, "test"))["outcome"] == "passed"
    assert config(kept.id).value.minutes_per_review != 9


def test_it_is_off_unless_a_repo_is_named(monkeypatch):
    for value in ("", "someone/clients"):
        monkeypatch.setenv("PLATFORM_CLIENT_FILES", value)
        assert job().get("/v1/files").status_code == 404
    monkeypatch.setenv("PLATFORM_CLIENT_FILES", "someone@123/clients@456")
    monkeypatch.setenv("DEMO_MODE", "1")
    assert job().get("/v1/files").status_code == 404


def test_an_engineers_own_sign_in_is_not_a_job(client_id):  # noqa: F811
    assert api().get("/v1/files").status_code == 401
    assert job().get("/v1/live/clients").status_code == 401


# ---------------------------------------------------------------------------- a merged file


def test_a_merged_file_is_tested_then_used(kept):
    kept.sent["value"]["minutes_per_review"] = 9
    kept.sent["users"].append({"id": "newbie", "email": "newbie@acme.example", "roles": ["staff"]})
    got = ended(job(), kept.id, send(job(run_number="6", sha="beef"), kept.id, kept.sent, tests=[OWN]))
    assert got["outcome"] == "saved" and got["changed"] == ["users", "value"]
    assert config(kept.id).value.minutes_per_review == 9 and "newbie" in {u.id for u in config(kept.id).users}
    last = log(kept.id)[-1]
    assert last["user_id"] == "github:alex-gh" and last["result"]["commit"] == "beef"
    assert job().get("/v1/files").json()[kept.id] == client_files.digest(kept.sent, [OWN])
    assert "kept on GitHub" in engineer().get(f"/fde/clients/{kept.id}").text


def test_a_merged_file_that_fails_its_tests_is_not_used(kept, monkeypatch):
    before = config(kept.id)
    kept.sent["value"]["minutes_per_review"] = 9
    monkeypatch.setattr(evals, "gate_verdict", lambda summary: (False, ["a scenario leaked data across a boundary"]))
    got = ended(job(), kept.id, send(job(run_number="6"), kept.id, kept.sent))
    assert got["outcome"] == "refused" and config(kept.id) == before


def test_the_first_file_must_match_the_site(client_id, now):  # noqa: F811
    sent = file_of(client_id)
    sent["value"]["minutes_per_review"] = 9
    r = send(job(), client_id, sent)
    assert r.status_code == 422 and "has to match" in r.text and "value" in r.text
    assert client_id not in job().get("/v1/files").json()


def test_an_old_job_run_again_changes_nothing(kept):
    old = kept.sent | {"value": kept.sent["value"] | {"minutes_per_review": 9}}
    assert ended(job(), kept.id, send(job(run_number="8"), kept.id, kept.sent))["outcome"] == "saved"
    assert send(job(run_number="7"), kept.id, old).status_code == 409
    assert job(run_number="7").post(f"/v1/files/{kept.id}/hand-back").status_code == 409
    assert config(kept.id).value.minutes_per_review != 9


@pytest.mark.parametrize("change, why", [
    ({"sso": {"issuer": "https://mine.example", "client_id": "x"}}, "an admin approves"),
    ({"evals": {"pass_bar": 0.1}}, "not down"),
    ({"id": "platform-two"}, "keeps its ID"),
])
def test_what_even_a_merged_file_cannot_change(kept, change, why):
    sent = kept.sent | {k: kept.sent["evals"] | v if k == "evals" else v for k, v in change.items()}
    r = send(job(run_number="6"), kept.id, sent)
    assert r.status_code == 422 and why in r.text


def test_whose_email_signs_in_cannot_be_changed_by_a_file(kept):
    kept.sent["users"][0]["email"] = "alex@switchyard.example"
    assert "decides who signs in" in send(job(run_number="6"), kept.id, kept.sent).text


def test_who_works_on_a_client_is_decided_in_its_file(kept):
    kept.sent["team"] = {"fdes": ["alex", "sam"]}
    assert ended(job(), kept.id, send(job(run_number="6"), kept.id, kept.sent))["changed"] == ["team"]
    assert config(kept.id).team.fdes == ["alex", "sam"]


def test_a_file_cannot_name_another_clients_secret(kept, make_tenant):
    make_tenant(ingest={"secret": "INGEST_TOKEN_THEIRS", "run_as": "reader"})
    kept.sent["ingest"] = {"secret": "INGEST_TOKEN_THEIRS", "run_as": "jo"}
    for what in ("save", "test"):  # a pull request must not even try it out
        r = send(job(run_number="6"), kept.id, kept.sent, what)
        assert r.status_code == 422 and "belongs to another client" in r.text


def test_sign_in_stays_with_the_site(kept, okta):  # noqa: F811
    """An admin connects their provider on the site. The file never mentions it, and a merge leaves it alone."""
    idp = okta(staff=False)
    assert ask(kept.id, idp).status_code == 303 and answer(kept.id, admin_page()).status_code == 303
    assert "sso" not in file_of(kept.id)
    kept.sent["value"]["minutes_per_review"] = 9
    assert ended(job(), kept.id, send(job(run_number="6"), kept.id, kept.sent))["outcome"] == "saved"
    assert config(kept.id).sso.issuer == idp.issuer


# ---------------------------------------------------------------------------- the site leaves it alone


def test_the_site_and_the_command_line_leave_its_settings_alone(kept, monkeypatch):
    monkeypatch.setenv("CLIENT_MODEL", "us.anthropic.claude-haiku-5-5")
    before, web = config(kept.id), api()
    sent, base = fetched(web, kept.id)
    sent["value"]["minutes_per_review"] = 9
    r = push(web, kept.id, sent, base)
    assert r.status_code == 422 and "kept on GitHub" in r.text
    assert push(web, kept.id, sent, base, "test").status_code == 202  # trying something out is fine
    with pytest.raises(switch_model.Refused, match="kept on GitHub"):
        switch_model.ask(before, "alex")
    assert "Test and switch" not in engineer().get(f"/fde/clients/{kept.id}").text
    assert config(kept.id) == before


def test_a_change_begun_on_the_site_does_not_land_after_github_takes_over(client_id, now, monkeypatch):  # noqa: F811
    web, first = api(), file_of(client_id)
    sent, base = fetched(web, client_id)
    sent["value"]["minutes_per_review"] = 9
    real = evals.run_suite

    def meanwhile(*a, **kw):
        with control_plane_tx() as conn:
            client_files.keep(conn, client_id, [], {"digest": "x", "commit": "y", "run_number": 1})
        return real(*a, **kw)
    monkeypatch.setattr(evals, "run_suite", meanwhile)
    r = push(web, client_id, sent, base)
    got = web.get(f"/v1/live/clients/{client_id}/changes/{r.json()['change']}").json()
    assert got["outcome"] == "failed" and "kept on GitHub" in got["reasons"][0]
    assert file_of(client_id) == first


def test_without_its_file_the_site_manages_it_again(kept):
    before = config(kept.id)
    assert job(run_number="6").post(f"/v1/files/{kept.id}/hand-back").status_code == 200
    assert kept.id not in job().get("/v1/files").json() and config(kept.id) == before
    web = api()
    sent, base = fetched(web, kept.id)
    sent["value"]["minutes_per_review"] = 9
    assert push(web, kept.id, sent, base).status_code == 202


# ---------------------------------------------------------------------------- the client's own tests


def test_its_own_tests_count_every_time_it_is_tested(kept):
    assert ended(job(), kept.id, send(job(run_number="6"), kept.id, kept.sent, tests=[OWN]))["outcome"] == "saved"
    names = [r.scenario for r in evals.run_suite([config(kept.id)], 1)]
    assert names.count("own-smoke") == 1
    impossible = OWN | {"id": "impossible", "expect": {"status": ["completed"], "contacts": ["nobody@x.example"]}}
    kept.sent["evals"]["pass_bar"] = 1.0
    got = ended(job(), kept.id, send(job(run_number="7"), kept.id, kept.sent, tests=[OWN, impossible]))
    assert got["outcome"] == "refused" and any("impossible" in r for r in got["reasons"])


@pytest.mark.parametrize("tests, why", [
    ([OWN, OWN], "two are called"), ([OWN | {"mode": "magic"}], "own-smoke: mode"), ([{}], "number 1"),
    ([OWN | {"id": evals.load_scenarios(evals.ROOT / "evals" / "shared")[0].id}], "two are called"),
])
def test_a_test_that_makes_no_sense_is_refused(kept, tests, why):
    r = send(job(run_number="6"), kept.id, kept.sent, tests=tests)
    assert r.status_code == 422 and why in r.text


def test_agents_cannot_read_where_settings_come_from(kept):
    with pytest.raises(Exception, match="permission denied"):
        rows(kept.id, "SELECT * FROM platform.client_files")


# ---------------------------------------------------------------------------- the job itself


@pytest.fixture
def signer(monkeypatch):
    """GitHub's side of a job: it hands out a token for the address asked for, to who holds the job's own key."""
    claims = {}

    class Answer(BaseHTTPRequestHandler):
        def do_GET(self):
            at = urlsplit(self.path)
            if at.path == "/.well-known/jwks":
                jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
                said = {"keys": [jwk | {"kid": "k1", "use": "sig", "alg": "RS256"}]}
            else:
                assert self.headers["Authorization"] == "bearer job-key"
                asked = parse_qs(at.query)
                assert asked["api-version"] == ["2"]
                said = {"value": signed(aud=asked["audience"][0], **claims)}
            body = json.dumps(said).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    at = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.undo()
    monkeypatch.setattr(client_files, "GITHUB", at)
    monkeypatch.setattr(client_files, "_keys", None)
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", f"{at}/token?api-version=2")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "job-key")
    monkeypatch.setattr(live, "ASK_AGAIN_SECONDS", 0.05)
    yield claims
    server.shutdown()


def test_from_a_file_to_a_changed_client(signer, site, client_id, tmp_path, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("PLATFORM_CLIENT_FILES", "someone@123/clients@456")
    monkeypatch.setenv("PLATFORM_PUBLIC_URL", site)
    with control_plane_tx() as conn:
        conn.execute("DELETE FROM platform.client_files")  # a repo without the other tests' files would hand them back
    path, own = tmp_path / "tenants" / f"{client_id}.yaml", tmp_path / "evals" / client_id
    path.parent.mkdir()
    own.mkdir(parents=True)
    from agentplatform.live_clients import shown
    sent = shown(config(client_id))
    path.write_text(yaml.safe_dump(sent, sort_keys=False))
    (own / "01.yaml").write_text(yaml.safe_dump(OWN))

    def run(*more, **claims):
        signer.clear()
        signer.update(claims)
        code = cli.main(["live", "repo", site, "--dir", str(tmp_path), *more])
        said = capsys.readouterr()
        return code, said.out + said.err
    asking = {"event_name": "pull_request", "ref": "refs/pull/1/merge"}
    assert run(**asking) == (0, f"{client_id}: passed its tests\n")
    code, said = run("--save", **asking)
    assert code == 1 and "only the main branch" in said
    assert run("--save") == (0, f"{client_id}: passed its tests, and is in use\n")
    assert run("--save") == (0, f"{client_id}: no change\n")

    sent["value"]["minutes_per_review"] = 9
    path.write_text(yaml.safe_dump(sent, sort_keys=False))
    assert run(**asking) == (0, f"{client_id}: passed its tests (value)\n")
    assert config(client_id).value.minutes_per_review != 9
    assert "is in use (value)" in run("--save", run_number="6")[1]
    assert config(client_id).value.minutes_per_review == 9

    path.write_text("a: [")
    code, said = run(**asking)
    assert code == 1 and "isn't valid YAML" in said
    path.unlink()
    assert run(**asking)[1].startswith("evals/ has tests for")
    (own / "01.yaml").unlink()
    own.rmdir()
    assert "once this is merged" in run(**asking)[1]
    assert "manages it now" in run("--save", run_number="7")[1] and config(client_id).value.minutes_per_review == 9
