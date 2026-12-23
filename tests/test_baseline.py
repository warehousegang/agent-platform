"""The measured baseline: same work, same rules, same scorer, and no peeking at the key (ADR 0013)."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentplatform import baseline
from agentplatform.api import app
from agentplatform.config import load_tenant_dir, sync_tenants
from agentplatform.db import control_plane_tx
from agentplatform.demo import ROOT
from agentplatform.identity import issue_user_token
from agentplatform.models import Final, OfflineIntakeModel, ScriptedModel, ToolCall
from agentplatform.web import COOKIE

REAL = baseline.folder()
MARKER = "BASELINE-KEY-7f3a91"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """The real batch and key, with results and progress kept out of the checkout."""
    for name in ("batch.yaml", "answer-key.yaml"):
        (tmp_path / name).write_text((REAL / name).read_text())
    monkeypatch.setattr(baseline, "folder", lambda: tmp_path)
    monkeypatch.setattr(baseline, "_state_file", lambda kind, suffix: tmp_path / "state" / f"{kind}-{suffix}.json")
    return tmp_path


@pytest.fixture
def no_key(monkeypatch):
    def refuse():
        raise AssertionError("the answer key must not be loaded here")
    monkeypatch.setattr(baseline, "load_key", refuse)


def right(doc_id):
    e = baseline.load_key()[doc_id]
    return e and {"name": e["name"][0], "company": e["company"][0], "email": e["email"]}


def record(kind, answers, seconds=60.0, **extra):
    per_item = extra.pop("per_item", {})
    items = {i: {"answer": a, "seconds": seconds, **per_item} for i, a in answers.items()}
    return baseline.save_result(kind, baseline.load_batch(), {"items": items, **extra})


def record_agent(answers, flagged=(), model="claude-test", seconds=2.0):
    items = {i: {"answer": a, "seconds": seconds, "flagged": i in flagged, "status": "x", "reason": None,
                 "tokens": 1, "cost_usd": 0.001} for i, a in answers.items()}
    return baseline.save_result("agent", baseline.load_batch(), {"model": model, "items": items})


def all_right():
    return {i: right(i) for i in baseline.load_key()}


def test_batch_and_answer_key_match():
    batch, key = baseline.load_batch(), baseline.load_key()
    docs = {d["id"]: d for d in batch["batch"]}
    assert len(docs) == len(batch["batch"]) == 20 and len(batch["practice"]) == 3 and docs.keys() == key.keys()
    assert sum(e is None for e in key.values()) >= 4  # saving nothing is sometimes right
    for i, e in key.items():
        if e:  # every right answer can be copied from its document
            assert all(v in docs[i]["body"] for v in (e["name"][0], e["company"][0], e["email"])), i
    everything = json.dumps(batch)
    assert MARKER not in everything
    addresses = re.findall(r"[\w.+-]+@[\w.-]*\w", everything)
    assert len(addresses) > 20 and all(a.endswith(".example.com") for a in addresses)


def test_timed_page_never_exposes_the_answer_key(workdir, no_key):
    session = baseline.person_session(clock=Clock())
    page = TestClient(baseline.timed_app(session))
    seen = [page.get("/").text, page.post("/pause", data={"paused": "false"}).text]
    for doc in session.items:
        seen.append(page.post("/answer", data={"item": doc["id"], "action": "nothing"}).text)
    assert "All done" in seen[-1] and session.state["result"]
    text = "".join(seen)
    assert MARKER not in text and not re.search(r"\bcorrect\b", text.lower())
    assert baseline.compare() is None  # still no score: the agent's side isn't done
    for path in ("/answer-key.yaml", "/key", "/score", "/docs", "/openapi.json", "/static/../answer-key.yaml"):
        assert page.get(path).status_code == 404, path


def test_agent_never_sees_the_answer_key(workdir, no_key):
    class Watching(OfflineIntakeModel):
        seen: list = []

        def step(self, messages, tools):
            Watching.seen.append(json.dumps(messages, default=str))
            return super().step(messages, tools)

    path = baseline.run_batch(Watching)
    items = json.loads(path.read_text())["items"]
    assert len(items) == 20 and MARKER not in "".join(Watching.seen) + path.read_text()
    assert all(rule in Watching.seen[0] for rule in baseline.RULES)  # the same rules the person reads
    assert items["d01"]["status"] == "completed"
    # Every document was found and read, so a miss is the model's, not the harness's.
    assert all(d["body"].splitlines()[0][:30] in "".join(json.loads(s)[-1]["content"]["document"]["body"]
               for s in Watching.seen if json.loads(s)[-1].get("tool") == "read_document")
               for d in baseline.load_batch()["batch"])


def test_timer_excludes_pauses_and_survives_reload(workdir):
    clock = Clock()
    session = baseline.person_session(clock=clock)
    page = TestClient(baseline.timed_app(session))

    def wait(seconds):
        for _ in range(int(seconds / 3)):
            clock.now += 3
            page.post("/ping")

    wait(30)  # reading the rules is free
    page.post("/pause", data={"paused": "false"})
    wait(12)
    assert "nia@alderheating.example.com" in page.get("/").text
    paused = page.post("/pause", data={"paused": "true"}).text
    assert "nia@alderheating.example.com" not in paused  # no reading off the clock
    wait(300)
    page.post("/pause", data={"paused": "false"})
    wait(6)
    assert session.state["items"]["p1"]["seconds"] == 18
    clock.now += 3600  # the laptop slept
    page.post("/ping")
    assert session.state["items"]["p1"]["seconds"] == 18 + baseline.MAX_GAP_SECONDS

    page.post("/answer", data={"item": "p1", "action": "save", "name": " Nia Brooks ", "company": "A", "email": "e"})
    page.post("/answer", data={"item": "p1", "action": "nothing"})  # a double click changes nothing
    again = baseline.person_session(clock=clock)  # the command was restarted
    assert again.current["id"] == "p2" and again.state["paused"]
    assert again.state["items"]["p1"] == {
        "seconds": 28.0, "answer": {"name": "Nia Brooks", "company": "A", "email": "e"}}


def test_practice_documents_are_excluded(workdir):
    clock = Clock()
    session = baseline.person_session(clock=clock)
    session.pause(False)
    for doc in session.items:
        clock.now += 5
        session.submit(doc["id"], None)
    saved = json.loads((workdir / "results" / session.state["result"]).read_text())
    assert set(saved["items"]) == {f"d{i:02}" for i in range(1, 21)}
    assert sum(i["seconds"] for i in saved["items"].values()) == 100


def test_same_scorer_grades_person_and_agent(workdir):
    answers = all_right()
    answers["d01"] = {**answers["d01"], "email": "wrong@wrong.example"}  # wrong email
    answers["d02"] = {**answers["d02"], "name": "Someone Else"}          # wrong person
    answers["d05"] = answers["d06"]                                      # saved when nothing was right
    answers["d07"] = None                                                # missed
    answers["d20"] = {k: f"  {v.upper()} " for k, v in answers["d20"].items()}  # case and spaces don't matter
    record("person", answers)
    record_agent(answers)
    result = baseline.compare()
    assert result["person"]["errors"] == result["agent"]["errors"] == 4


def test_agent_time_includes_review(workdir):
    record("person", all_right(), seconds=90)
    wrong = {**all_right(), "d01": None, "d02": None, "d03": right("d04")}
    agent = record_agent(wrong, flagged=("d01", "d03"))
    assert baseline.compare() is None  # flagged work isn't done until a person has looked
    session = baseline.review_session(clock=(clock := Clock()))
    assert [i["id"] for i in session.items] == ["d01", "d03"]
    session.pause(False)
    for doc in session.items:
        for _ in range(12):
            clock.now += 5
            session.tick()
        session.submit(doc["id"], right(doc["id"]))
    result = baseline.compare()
    assert result["person"]["minutes"] == 1.5 and result["agent"]["minutes"] == 0.1  # 2 minutes over 20 documents
    assert result["agent"]["errors"] == result["agent"]["errors_not_flagged"] == 1  # d02 slipped through
    assert json.loads((workdir / "results" / session.state["result"]).read_text())["agent_result"] == agent.stem

    record_agent(wrong, flagged=("d01",))  # a newer agent run needs its own review
    assert baseline.compare() is None


def test_only_same_batch_results_are_compared(workdir):
    record("person", all_right())
    record_agent(all_right())
    assert baseline.compare()["agent"]["model"] == "claude-test"
    before = {p.name: p.read_text() for p in (workdir / "results").iterdir()}
    record_agent({**all_right(), "d01": None})  # newest counts, even when it's worse
    assert baseline.compare()["agent"]["errors"] == 1
    assert all((workdir / "results" / n).read_text() == t for n, t in before.items())
    from datetime import UTC, datetime
    now = datetime.now(UTC)
    baseline.save_result("person", baseline.load_batch(), {"items": {}}, now=now)
    with pytest.raises(FileExistsError):
        baseline.save_result("person", baseline.load_batch(), {"items": {}}, now=now)

    text = (workdir / "batch.yaml").read_text()
    (workdir / "batch.yaml").write_text(text.replace("net 30 plz", "net 60 plz"))
    assert baseline.compare() is None  # different documents, so the old results no longer apply


def pages(tenant="northwind-hvac", user="dana", roles=("ops_manager",)):
    client = TestClient(app, cookies={COOKIE: issue_user_token(user, tenant, list(roles))})
    admin = TestClient(app, cookies={COOKIE: issue_user_token("ops", "platform", ["platform_admin"])})
    return client.get("/tenant").text, admin.get("/admin").text


def test_baseline_is_labeled_as_a_small_sample(workdir):
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    assert not any("Measured baseline" in p for p in pages())
    record("person", all_right())
    record_agent(all_right())
    for page in pages():
        assert "small sample" in page and "One person" in page and "fictional client" in page
        assert "not what a real client would save" in page and "claude-test" in page
        assert "stand-in model, so" not in page
        assert "written by the same AI" in page
        # The measured minutes are never mistaken for the client's assumed ones, or no flags for free review.
        assert "assume\n  12 minutes saved per document" in page and "took 1.00 minutes by hand" in page
        assert "no review time was\n  measured" in page
    assert "Measured baseline" not in pages("brightsmile-dental", "priya", ("procurement",))[0]
    record_agent(all_right(), model="offline")
    assert all("says nothing about a real model" in p for p in pages())


def test_demo_cannot_record_a_baseline(workdir, monkeypatch):
    sync_tenants(load_tenant_dir(ROOT / "tenants"))
    monkeypatch.setenv("DEMO_MODE", "1")
    record("person", all_right())
    record_agent(all_right())
    assert "Measured baseline" in pages()[0]
    before = sorted((workdir / "results").iterdir())
    client = TestClient(app, cookies={COOKIE: issue_user_token("dana", "northwind-hvac", ["ops_manager"])})
    for path in ("/answer", "/pause", "/ping", "/baseline"):
        assert client.post(path, data={"item": "d01", "action": "nothing"}).status_code in (404, 405)
    assert sorted((workdir / "results").iterdir()) == before


def test_sandboxes_never_reach_the_scoreboard_and_extra_contacts_are_wrong(workdir):
    class SavesTwo(ScriptedModel):
        def step(self, messages, tools):
            last = messages[-1]
            if last["role"] == "tool" and last["tool"] == "search_documents":
                doc = last["content"]["results"][0]["id"]
                self.steps = [self.steps[0], *(
                    ToolCall("crm_upsert_contact", {"name": n, "email": e, "source_document_id": doc})
                    for n, e in (("Ann", "ann@firm.example"), ("Bo", "bo@firm.example")))]
            return super().step(messages, tools)

    batch = {"client": "northwind-hvac", "practice": [], "batch": [
        {"id": "x1", "title": "Firm application", "body": "Ann ann@firm.example and Bo bo@firm.example"}]}
    (workdir / "batch.yaml").write_text(json.dumps(batch))
    path = baseline.run_batch(lambda: SavesTwo([ToolCall("search_documents", {"query": "Firm"}), Final("done")]))
    answer = json.loads(Path(path).read_text())["items"]["x1"]["answer"]
    assert answer == {"name": "2 contacts"}
    assert not baseline.is_correct(answer, {"name": ["Ann"], "company": ["Firm"], "email": "ann@firm.example"})
    from agentplatform.scoreboard import scoreboard
    with control_plane_tx() as conn:
        assert not [r for r in scoreboard(conn) if r["tenant"].startswith("eval-")]
