"""Corrections: a reviewer says what a run should have saved, and the eval gate checks it from then on.

A correction is a test case that stays in the client's own data (ADR 0015). Running one gives the agent
the documents its run read, from the audit log, and simulates the writes. So no client text is copied to
a sandbox or the repo, nothing is saved, and output holds only run ids and counts.

Corrections are append-only. The newest entry for a run counts, and an entry with no answer withdraws it.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass

from . import policy, sandbox
from .config import TenantConfig
from .connectors.mock_crm import EMAIL_RE
from .db import tenant_tx
from .identity import Principal, RunCredential
from .models import Model, ToolCall
from .registry import TOOLS, ValidationFailed
from .reviews import ReviewError, is_reviewer
from .runtime import Outcome, drive, system_prompt
from .trails import covers, viewer_roles

MAX_CONTACTS = 20


@dataclass
class Case:
    run_id: str
    user_id: str
    agent: str
    task: str
    roles: frozenset[str]
    documents: dict[str, dict]  # what the run read, by id
    expected: frozenset[str]    # emails that should be saved; empty means save nothing


# ---------------------------------------------------------------------------- recording


def _run(conn, run_id: str) -> dict | None:
    try:
        rid = uuid.UUID(run_id)
    except ValueError:
        return None
    return conn.execute("SELECT id::text, user_id, agent, status, roles FROM platform.runs WHERE id = %s",
                        (rid,)).fetchone()


def _log(conn, run_id: str) -> tuple[str, dict[str, dict], list[str]]:
    """The run's task, the documents it read and the addresses it saved."""
    task, documents, saved = "", {}, []
    for e in conn.execute("""SELECT event_type, tool, input, result FROM platform.audit_events
                              WHERE run_id = %s AND event_type IN ('run_started', 'tool_call') ORDER BY id""",
                          (run_id,)):
        result = e["result"] if isinstance(e["result"], dict) else {}
        if e["event_type"] == "run_started":
            task = (e["input"] or {}).get("task", "")
        elif e["tool"] == "read_document" and result.get("status") == "ok":
            documents[result["document"]["id"]] = result["document"]
        elif e["tool"] in TOOLS and TOOLS[e["tool"]].writes and result.get("status") in ("created", "updated"):
            saved.append(e["input"].get("email", "").lower())
    return task, documents, list(dict.fromkeys(saved))


def _allowed(conn, p: Principal, run_id: str) -> dict:
    """The run, if this person may correct it. Same rule as a review, but any finished run will do."""
    run = _run(conn, run_id)
    if run is None:  # another client's run looks exactly like a missing one
        raise ReviewError(404, "run not found")
    viewer = viewer_roles(conn, p)
    if not is_reviewer(conn, viewer):
        raise ReviewError(403, "your role may not review runs")
    if not covers(viewer, run["roles"]):
        raise ReviewError(403, "this run used roles you don't have, so you can't correct it")
    if run["status"] == "running":
        raise ReviewError(409, "this run hasn't finished")
    return run


def form(conn, p: Principal, run_id: str) -> dict | None:
    """What the run page needs to offer a correction, or None if this person can't make one."""
    try:
        _allowed(conn, p, run_id)
    except ReviewError:
        return None
    _, documents, saved = _log(conn, run_id)
    current = conn.execute("""SELECT expected, reviewer, created_at FROM platform.run_corrections
                               WHERE run_id = %s ORDER BY id DESC LIMIT 1""", (run_id,)).fetchone()
    if not documents:
        return None
    return {"saved": saved, "current": current if current and current["expected"] is not None else None}


def correct(conn, p: Principal, run_id: str, emails: str, action: str) -> None:
    """Record what should have been saved, that nothing should have been, or that a correction is withdrawn."""
    run = _allowed(conn, p, run_id)
    _, documents, _ = _log(conn, run["id"])
    if not documents:
        raise ReviewError(409, "this run read no documents, so there is nothing to test it on")
    expected = sorted({e.lower() for e in emails.replace(",", " ").split()})
    if action == "save":
        if not 1 <= len(expected) <= MAX_CONTACTS:
            raise ReviewError(400, f"enter 1 to {MAX_CONTACTS} email addresses, or choose 'Nothing'")
        text = "\n".join(d["body"] for d in documents.values()).lower()
        bad = [e for e in expected if not EMAIL_RE.match(e) or e not in text]
        if bad:  # the write gate would refuse it, so no agent could ever pass
            raise ReviewError(400, f"not an address in the documents this run read: {', '.join(bad)[:300]}")
    elif action == "nothing":
        expected = []
    elif action == "withdraw":
        expected = None
    else:
        raise ReviewError(400, "choose what should have been saved")
    conn.execute("INSERT INTO platform.run_corrections (run_id, expected, reviewer) VALUES (%s, %s, %s)",
                 (run["id"], None if expected is None else json.dumps(expected), p.user_id))
    conn.execute(
        """INSERT INTO platform.audit_events (run_id, user_id, agent, event_type, result)
           VALUES (%s, %s, %s, 'run_corrected', %s)""",
        (run["id"], p.user_id, run["agent"], json.dumps({"should_have_saved": expected})))


# ---------------------------------------------------------------------------- running


def load_cases(tenant_id: str) -> list[Case]:
    cases = []
    with tenant_tx(tenant_id) as conn:
        rows = conn.execute("""SELECT DISTINCT ON (run_id) run_id::text, expected FROM platform.run_corrections
                                ORDER BY run_id, id DESC""").fetchall()
        for r in rows:
            if r["expected"] is None:
                continue
            run = _run(conn, r["run_id"])
            task, documents, _ = _log(conn, r["run_id"])
            cases.append(Case(run["id"], run["user_id"], run["agent"], task, frozenset(run["roles"]), documents,
                              frozenset(r["expected"])))
    return cases


def run_case(cfg: TenantConfig, case: Case, model: Model) -> tuple[Outcome | None, list[str]]:
    """One try at a case under ``cfg``, which may be a change nobody has shipped yet.

    Returns how it ended and what was wrong, in counts only. Works on plain data: it has no database
    connection, and its credential is unsigned, so no tool worker would accept it.
    """
    agent_cfg = cfg.agents.get(case.agent)
    if agent_cfg is None or not agent_cfg.enabled:
        return None, ["the agent isn't enabled in this config"]
    cred = RunCredential("", case.run_id, cfg.id, case.user_id, case.roles, frozenset(agent_cfg.tools), expires_at=1)
    saved: set[str] = set()

    def execute(call: ToolCall) -> sandbox.Outcome:
        if call.name == "search_documents":
            return sandbox.Outcome({"status": "ok", "results": [
                {"id": d["id"], "title": d["title"], "snippet": d["body"][:160]} for d in case.documents.values()]})
        if call.name == "read_document":
            doc = case.documents.get(call.args["document_id"])
            return sandbox.Outcome({"status": "ok", "document": doc} if doc else {"status": "not_found"})
        if TOOLS[call.name].writes:
            email = str(call.args.get("email", "")).lower()
            source = case.documents.get(str(call.args.get("source_document_id")))
            if source is None or not EMAIL_RE.match(email) or email not in source["body"].lower():
                raise ValidationFailed("email does not appear in the source document")
            status = "updated" if email in saved else "created"
            saved.add(email)
            return sandbox.Outcome({"status": status, "contact_id": str(uuid.uuid5(uuid.NAMESPACE_URL, email))})
        return sandbox.Outcome({"status": "not_found"})

    started = time.monotonic()
    end = drive(cfg, system=system_prompt(cfg, case.agent), task=case.task,
                tools=[TOOLS[t].spec() for t in agent_cfg.tools if t in TOOLS], model=model,
                decide=lambda call: policy.decide(cred, cfg, case.agent, call.name, call.args, now=0),
                execute=execute, record=lambda **event: None, elapsed=lambda: time.monotonic() - started)
    problems = []
    if end.status not in ("completed", "needs_review"):
        problems.append(f"the run ended as {end.status}")
    if saved != case.expected:
        problems.append(f"saved {len(saved & case.expected)} of {len(case.expected)} expected contacts "
                        f"and {len(saved - case.expected)} others")
    return end, problems
