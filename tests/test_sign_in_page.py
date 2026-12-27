"""The sign-in page: the first thing a client's staff see, and where a failed sign-in brings them back (FAC-191)."""

import pytest
from fastapi.testclient import TestClient

from agentplatform import sso, staff
from agentplatform.api import app
from agentplatform.identity import issue_user_token
from agentplatform.web import COOKIE

HTML = {"accept": "text/html"}
COVER = "AI agents across your companies"


@pytest.fixture
def real_site(monkeypatch):
    """Demo off, with a client and the staff both signing in through a provider."""
    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.setattr(sso, "any_tenant_has_sso", lambda: True)
    monkeypatch.setattr(staff, "staff", lambda: object())
    return TestClient(app, headers=HTML, follow_redirects=False)


def test_company_sign_in_comes_first_beside_the_green_cover(real_site):
    page = real_site.get("/login").text
    places = [page.index(s) for s in ('class="cover"', COVER, 'action="/sso/start"', "/sso/platform/login",
                                      'action="/login"')]
    assert places == sorted(places)
    assert "<details" in page and "<details open" not in page and 'role="alert"' not in page


def test_it_names_no_client_and_never_says_fictional(real_site):
    page = real_site.get("/login").text.lower()
    for word in ("fictional", "portfolio project", "northwind", "brightsmile", "lakeshore", "demo"):
        assert word not in page, word


@pytest.mark.parametrize("path", ["/sso/start?tenant=no-such-company", "/sso/start?tenant=Not%20an%20id!",
                                  "/sso/no-such-company/login", "/sso/northwind-hvac/login"])
def test_an_unknown_company_comes_back_to_try_again(real_site, path):
    r = real_site.get(path)
    if r.status_code == 303:  # the form's first hop, which says nothing about whether the company exists
        r = real_site.get(r.headers["location"])
    assert r.status_code == 404 and 'action="/sso/start"' in r.text
    assert "Single sign-on isn&#39;t set up for this client." in r.text.split('role="alert"')[1].split("</p>")[0]


def test_a_refused_sign_in_says_why_and_offers_the_form_again(real_site):
    r = real_site.get("/sso/callback?error=access_denied")
    assert r.status_code >= 400 and COOKIE not in r.cookies
    assert "missing its state" in r.text and 'action="/sso/start"' in r.text


def test_the_api_still_answers_in_json(real_site):
    r = real_site.get("/sso/no-such-company/login", headers={"accept": "application/json"})
    assert r.status_code == 404 and r.json() == {"detail": "single sign-on isn't set up for this client"}


def test_token_sign_in_still_works_and_a_bad_one_says_so(real_site, make_tenant):
    bad = real_site.post("/login", data={"token": "nope"})
    assert bad.status_code == 401 and "That token isn&#39;t valid." in bad.text and "<details" in bad.text
    assert " open>" in bad.text.split("<details")[1].split("<summary>")[0]
    cfg = make_tenant()
    good = real_site.post("/login", data={"token": issue_user_token("dana", cfg.id, ["ops_manager"])})
    assert good.status_code == 303 and COOKIE in good.cookies


def test_the_demo_keeps_its_own_front_page(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    client = TestClient(app, headers=HTML)
    page = client.get("/").text
    assert COVER in page and "Choose a seat" in page and "The three companies are fictional" in page
    assert client.get("/sso/start?tenant=northwind-hvac").status_code == 404
    assert 'action="/sso/start"' not in client.get("/sso/start?tenant=northwind-hvac").text
