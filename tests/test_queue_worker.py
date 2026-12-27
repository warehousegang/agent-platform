"""Uploads and emails wait in a queue, and a separate worker runs the agent (FAC-181, ADR 0023).

SQS is a stand-in here: it hides, returns and deletes messages as the documentation says, and checks every call
against the real API's definition. It can't show that AWS behaves the same.
"""

import threading
import uuid

import botocore.session
import botocore.validate
import jwt
import psycopg
import pytest
from conftest import TEST_DB, _dsn, dealer_application
from fastapi.testclient import TestClient

from agentplatform import ingest, queue_worker, run_queue
from agentplatform.api import app
from agentplatform.db import control_plane_tx, tenant_tx
from agentplatform.identity import issue_user_token
from agentplatform.models import ModelError, OfflineIntakeModel
from agentplatform.serve import UnsafeConfig
from agentplatform.settings import DEV_SIGNING_SECRET
from agentplatform.web import COOKIE

BOTH = ["ops_manager", "counter_staff"]
USERS = [{"id": "dana", "email": "dana@t.example", "roles": BOTH},
         {"id": "intake-bot", "email": "bot@t.example", "roles": ["ops_manager"]}]
FORM = dealer_application("Elm Heating", "Ana Ruiz", "ana@elm.example")
URL = "https://sqs.us-east-1.amazonaws.com/123456789012/runs"
API = botocore.session.get_session().get_service_model("sqs")


class FakeSqs:
    def __init__(self):
        self.now, self.messages, self.down = 0, [], False
        self.lock = threading.Lock()  # SQS never hands one message to two callers at once

    def _check(self, operation, params):
        shape = API.operation_model(operation).input_shape
        assert not botocore.validate.validate_parameters(params, shape)  # raises if AWS has no such call
        assert set(params) <= set(shape.members) and params["QueueUrl"] == URL
        if self.down:
            raise ConnectionError("no route to the queue")

    def send_message(self, **p):
        self._check("SendMessage", p)
        self.messages.append({"body": p["MessageBody"], "group": p["MessageGroupId"],
                              "hidden_until": 0, "handle": None})

    def receive_message(self, **p):
        self._check("ReceiveMessage", p)
        with self.lock:
            for m in self.messages:
                if m["hidden_until"] <= self.now:
                    m["hidden_until"], m["handle"] = self.now + p["VisibilityTimeout"], uuid.uuid4().hex
                    return {"Messages": [{"MessageId": "m", "Body": m["body"], "ReceiptHandle": m["handle"]}]}
        return {}

    def _held(self, handle):
        return next(m for m in self.messages if m["handle"] == handle)

    def delete_message(self, **p):
        self._check("DeleteMessage", p)
        self.messages.remove(self._held(p["ReceiptHandle"]))

    def change_message_visibility(self, **p):
        self._check("ChangeMessageVisibility", p)
        self._held(p["ReceiptHandle"])["hidden_until"] = self.now + p["VisibilityTimeout"]


class Down:
    name = "down"

    def step(self, messages, tools):
        raise ModelError("the model is down")


@pytest.fixture
def sqs(monkeypatch):
    fake = FakeSqs()
    monkeypatch.setenv("RUN_QUEUE_URL", URL)
    monkeypatch.setattr(run_queue, "client", lambda: fake)
    return fake


@pytest.fixture
def cfg(make_tenant):
    return make_tenant(users=USERS)


def work(sqs) -> bool:
    return queue_worker.work_once(sqs, URL, wait=0)


def dana(cfg, roles=BOTH):
    return TestClient(app, cookies={COOKIE: issue_user_token("dana", cfg.id, roles)}, follow_redirects=False)


def add(cfg, roles=BOTH, body=FORM):
    return dana(cfg, roles).post("/documents", data={"title": "Application: Elm", "body": body, "roles": BOTH},
                                 files={"file": ("", b"")})


def rows(cfg, sql):
    with tenant_tx(cfg.id) as conn:
        return conn.execute(sql).fetchall()


def runs(cfg):
    return rows(cfg, "SELECT user_id, roles, status FROM platform.runs ORDER BY started_at")


def page(cfg, where):
    return dana(cfg).get(where).text


def test_an_upload_waits_for_a_worker(cfg, sqs):
    r = add(cfg)
    where = r.headers["location"]
    assert r.status_code == 303 and runs(cfg) == []
    before = page(cfg, where)
    assert ">Waiting<" in before and "in line for the agent" in before and 'http-equiv="refresh"' in before
    assert "Run the agent</button>" not in before and dana(cfg).post(where + "/run").status_code == 409
    [note] = sqs.messages
    seen = str(jwt.decode(note["body"], options={"verify_signature": False}))
    assert "Elm" not in seen and "dana" not in seen  # a pointer, not the document or the person

    assert work(sqs) and not work(sqs) and sqs.messages == []
    after = page(cfg, where)
    assert ">Done<" in after and 'http-equiv="refresh"' not in after
    assert [r["status"] for r in runs(cfg)] == ["completed"]


def test_an_email_is_accepted_and_run_by_a_worker(make_tenant, sqs, monkeypatch):
    monkeypatch.setenv("INGEST_TOKEN_QUEUE", token := uuid.uuid4().hex * 2)
    cfg = make_tenant(users=USERS, ingest={"secret": "INGEST_TOKEN_QUEUE", "run_as": "intake-bot"})

    def send():
        return TestClient(app).post(f"/v1/ingest/{cfg.id}", headers={"Authorization": f"Bearer {token}"},
                                    json={"message_id": "m1", "from": "ana@elm.example", "text": FORM})
    r = send()
    assert r.status_code == 202 and r.json()["status"] == "queued" and r.json()["run_id"] is None
    assert work(sqs)
    assert [(r["user_id"], r["status"]) for r in runs(cfg)] == [("intake-bot", "completed")]
    again = send()  # the sender didn't hear the first answer
    assert again.status_code == 200 and again.json()["duplicate"] and again.json()["status"] == "completed"
    assert not work(sqs) and len(runs(cfg)) == 1


def test_the_worker_runs_with_the_senders_roles_and_no_more(cfg, sqs):
    add(cfg, roles=["ops_manager"])  # her session was narrower than what the config gives her
    work(sqs)
    assert runs(cfg)[0]["roles"] == ["ops_manager"]

    add(cfg, body=FORM + "\nsecond")
    with control_plane_tx() as conn:  # she loses a role while it waits
        conn.execute("UPDATE platform.users SET roles = %s WHERE tenant_id = %s AND id = 'dana'",
                     (["counter_staff"], cfg.id))
    work(sqs)
    assert runs(cfg)[1]["roles"] == ["counter_staff"]

    with control_plane_tx() as conn:
        conn.execute("UPDATE platform.users SET roles = %s WHERE tenant_id = %s AND id = 'dana'", (BOTH, cfg.id))
    add(cfg, body=FORM + "\nthird")
    with control_plane_tx() as conn:  # and here she's gone altogether
        conn.execute("DELETE FROM platform.users WHERE tenant_id = %s AND id = 'dana'", (cfg.id,))
    assert work(sqs) and len(runs(cfg)) == 2 and sqs.messages == []


def test_a_note_delivered_twice_makes_one_run(cfg, sqs):
    add(cfg)
    sqs.messages.append(dict(sqs.messages[0]))
    start = threading.Barrier(2)

    def worker():
        start.wait()
        work(sqs)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(runs(cfg)) == 1
    sqs.now += queue_worker.HOLD_SECONDS
    work(sqs)  # the one that found it taken looks again, and there's nothing left to do
    assert len(runs(cfg)) == 1 and sqs.messages == []


def test_a_failed_run_is_tried_again_and_then_left(cfg, sqs, monkeypatch):
    monkeypatch.setattr(ingest, "build_model", lambda c: Down())
    where = add(cfg).headers["location"]
    assert work(sqs) and not work(sqs)  # not at once: a model that's down needs a moment
    monkeypatch.setattr(ingest, "build_model", lambda c: OfflineIntakeModel())
    sqs.now += queue_worker.RETRY_SECONDS
    assert work(sqs) and [r["status"] for r in runs(cfg)] == ["failed", "completed"] and ">Done<" in page(cfg, where)

    monkeypatch.setattr(ingest, "build_model", lambda c: Down())
    add(cfg, body=FORM + "\nsecond")
    for _ in range(6):
        work(sqs)
        sqs.now += 1000
    assert len(runs(cfg)) == 2 + ingest.MAX_ATTEMPTS and sqs.messages == []


def test_a_run_whose_worker_died_is_picked_up(cfg, sqs, monkeypatch):
    where = add(cfg).headers["location"]

    def killed(*_, **__):
        raise SystemExit  # the process goes away: nothing after this line runs

    with monkeypatch.context() as m:
        m.setattr(queue_worker, "run_document", killed)
        with pytest.raises(SystemExit):
            work(sqs)
    assert ">In progress<" in page(cfg, where) and not work(sqs)
    sqs.now += queue_worker.HOLD_SECONDS
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET claimed_at = now() - interval '331 seconds'")
    assert work(sqs) and [r["status"] for r in runs(cfg)] == ["completed"] and ">Done<" in page(cfg, where)


def test_an_attempt_that_took_too_long_cannot_overwrite_the_next_one(cfg, sqs, monkeypatch):
    add(cfg)
    real = ingest.run_agent

    def slow(*args, **kw):
        result = real(*args, **kw)
        with tenant_tx(cfg.id) as conn:  # meanwhile another worker took over
            conn.execute("UPDATE platform.ingests SET attempts = attempts + 1")
        return result
    monkeypatch.setattr(ingest, "run_agent", slow)
    work(sqs)
    assert rows(cfg, "SELECT run_id, attempts FROM platform.ingests") == [{"run_id": None, "attempts": 2}]


def test_a_forged_note_runs_nothing(cfg, make_tenant, sqs):
    add(cfg)
    [real] = sqs.messages
    [row] = rows(cfg, "SELECT id FROM platform.ingests")
    claims = jwt.decode(real["body"], options={"verify_signature": False})
    session = issue_user_token("dana", cfg.id, BOTH)
    forged = ["", "not a note", session, jwt.encode(claims, "x" * 40, algorithm="HS256"),
              jwt.encode(claims, None, algorithm="none"), jwt.encode(claims | {"exp": 1}, DEV_SIGNING_SECRET, "HS256"),
              run_queue.write_note(make_tenant(users=USERS).id, row["id"])]  # signed, but not that client's row
    for body in forged:
        with pytest.raises(run_queue.BadNote):
            queue_worker.handle(body)
    assert runs(cfg) == []
    sqs.messages[:] = [real | {"body": "not a note"}]
    assert work(sqs) and len(sqs.messages) == 1  # left for the dead-letter queue, where someone will see it


def test_a_note_that_was_not_sent_can_be_sent_again(cfg, sqs):
    sqs.down = True
    r = add(cfg)
    assert r.status_code == 503 and "saved" in r.text
    [doc] = rows(cfg, "SELECT id::text FROM platform.documents")
    where = f"/documents/{doc['id']}"
    assert "Run the agent</button>" in page(cfg, where)
    sqs.down = False
    assert dana(cfg).post(where + "/run").status_code == 303 and work(sqs)
    assert [r["status"] for r in runs(cfg)] == ["completed"] and len(rows(cfg, "SELECT 1 FROM platform.documents")) == 1


def test_a_document_nobody_picks_up_can_be_started_by_hand(cfg, sqs):
    where = add(cfg).headers["location"]
    sqs.messages.clear()  # its note went to the dead-letter queue
    with tenant_tx(cfg.id) as conn:
        conn.execute("UPDATE platform.ingests SET claimed_at = now() - interval '1 hour'")
    assert "Run the agent</button>" in page(cfg, where)
    assert dana(cfg).post(where + "/run").status_code == 303 and work(sqs) and ">Done<" in page(cfg, where)


def test_the_worker_survives_a_database_that_is_down(cfg, sqs, monkeypatch):
    add(cfg)
    with monkeypatch.context() as m:
        m.setattr(queue_worker, "tenant_tx", lambda *_: (_ for _ in ()).throw(psycopg.OperationalError("down")))
        assert work(sqs)
    sqs.now += queue_worker.TROUBLE_SECONDS
    assert work(sqs) and [r["status"] for r in runs(cfg)] == ["completed"]


def test_notes_are_grouped_by_client(cfg, make_tenant, sqs):
    other = make_tenant(users=USERS)
    for c in (cfg, other):
        add(c)
    assert [m["group"] for m in sqs.messages] == [cfg.id, other.id]


def test_the_worker_needs_no_owner_login(cfg, sqs, monkeypatch):
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "s" * 40)
    add(cfg)
    monkeypatch.setenv("APP_RUNTIME_PASSWORD", "app_runtime_dev")
    monkeypatch.setenv("DATABASE_URL", _dsn("app_runtime", "", TEST_DB))
    with pytest.raises(UnsafeConfig, match="owner"):
        queue_worker.prepare()
    monkeypatch.delenv("OWNER_DATABASE_URL")
    queue_worker.prepare()
    assert work(sqs) and sqs.messages == []
    assert [r["status"] for r in runs(cfg)] == ["completed"]


def test_without_a_queue_nothing_changes(cfg):
    assert not run_queue.enabled()
    where = add(cfg).headers["location"]
    assert ">Done<" in page(cfg, where) and rows(cfg, "SELECT queued, run_as FROM platform.ingests") == [
        {"queued": False, "run_as": None}]
