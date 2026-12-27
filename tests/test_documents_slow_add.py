"""A new client's tests can outlast the page. They finish beside it, and nothing typed is lost (FAC-187, ADR 0027)."""

import threading
import uuid

import pytest
from test_documents_page import engineer, signed_in, typed

from agentplatform import adding, onboarding
from agentplatform.db import control_plane_tx
from agentplatform.onboarding import Refused


@pytest.fixture
def slow(monkeypatch):
    """Tests that go on until they're told to end. Returns the client's form, and a way to end them."""
    monkeypatch.setattr(adding, "PAGE_WAITS_SECONDS", 0.05)
    release, real = threading.Event(), onboarding.add_client
    result = {"raise": None}

    def add(cfg, by):
        release.wait(20)
        if result["raise"]:
            raise result["raise"]
        real(cfg, by)

    monkeypatch.setattr(adding, "add_client", add)

    def finish(error=None):
        result["raise"] = error
        release.set()
        for t in [t for t in threading.enumerate() if t.name.startswith("add-")]:
            t.join(60)

    yield typed(name=f"Acme {uuid.uuid4().hex[:6]}"), finish
    finish()


def send(form, who=None):
    return (who or engineer()).post("/fde/new-client", data=form)


def exists(form):
    with control_plane_tx() as conn:
        return conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (form["client_id"],)).fetchone() is not None


def test_a_slow_client_is_added_after_the_page_answered(slow):
    form, finish = slow
    testing, refused = f"{form['name']}</strong> is being tested", f"{form['name']} wasn't added"
    r = send(form)
    assert r.status_code == 303 and r.headers["location"] == "/fde" and not exists(form)
    assert testing in engineer().get("/fde").text
    assert testing not in signed_in("platform", "sam", ["fde"]).get("/fde").text
    again = send(form)
    assert again.status_code == 422 and "already being added" in again.text
    finish()
    page = engineer().get("/fde").text
    assert exists(form) and testing not in page and refused not in page
    with control_plane_tx() as conn:  # the addresses typed are kept only as the client's users
        assert conn.execute("SELECT typed FROM platform.new_clients WHERE client_id = %s",
                            (form["client_id"],)).fetchone()["typed"] is None


@pytest.mark.parametrize("error, said", [(Refused(["It leaked."]), "It leaked."), (OSError("disk"), "Something broke")])
def test_a_slow_refusal_is_shown_with_what_was_typed(slow, error, said):
    form, finish = slow
    send(form)
    finish(error)
    page = engineer().get("/fde").text.split(f"{form['name']} wasn't added")[1]
    assert said in page and not exists(form)
    link = page.split('href="/fde/new-client?again=')[1].split('"')[0]
    assert form["managers"] in engineer().get(f"/fde/new-client?again={link}").text
    other = signed_in("platform", "sam", ["fde"])
    assert form["managers"] not in other.get(f"/fde/new-client?again={link}").text


def test_one_cut_off_by_a_restart_can_be_sent_again():
    form = typed()
    with control_plane_tx() as conn:
        conn.execute("""INSERT INTO platform.new_clients (client_id, name, typed, asked_by, started_at)
                        VALUES (%s, 'Acme', '{}', 'alex', now() - interval '16 minutes')""", (form["client_id"],))
    assert "Its tests were cut off" in engineer().get("/fde").text
    assert send(form).status_code == 303 and exists(form)
