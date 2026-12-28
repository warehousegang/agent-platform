"""What the command line may do to clients on a running deployment (ADR 0034).

An engineer fetches a client's settings, changes them, and sends them back with the version they started from. The
client's own tests run on the change here, and only a pass saves it. Nothing here shows a client's data: like the
console, it leaves out people's email addresses.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ValidationError

from .client_files import keep, kept, own_tests
from .config import TenantConfig, config_hash
from .connect import _lock, status
from .db import control_plane_tx
from .identity import Principal
from .onboarding import EMAIL, Refused, check_config, client_status
from .switch_model import GIVEN_UP_AFTER, TRIALS, _log, _no_answer, offered
from .terminal import engineer
from .turns import turn

FIXED = {
    "id": "a client keeps its ID",
    "kind": "it can't be changed",
    "sso": "ask for it on the client's page, where an admin approves it",
}
# Each of these decides who gets in or which outside system is used, so one engineer can't change it alone.
REVIEWED = {
    "ingest": "it names a secret, so change it in the client's file on GitHub",
    "connectors": "they name secrets, so change them in the client's file on GitHub",
    "team": "who works on a client is an admin's decision, made in its file on GitHub",
}

router = APIRouter(prefix="/v1/live")
log = logging.getLogger(__name__)
KEPT = "This client's settings are kept on GitHub. Change its file there, in a pull request."


class Change(BaseModel, extra="forbid"):
    config: dict
    base: str = ""
    tests: list[dict] | None = Field(default=None, max_length=50)  # the client's own, to try them out


def _clients(p: Principal) -> list[TenantConfig]:
    from .web import _assigned_configs

    with control_plane_tx() as conn:
        return _assigned_configs(conn, p.user_id)


def _client(p: Principal, client_id: str) -> TenantConfig:
    cfg = next((c for c in _clients(p) if c.id == client_id), None)
    if cfg is None:  # not assigned looks the same as not existing
        raise HTTPException(404, "client not found")
    return cfg


def version(cfg: TenantConfig) -> str:
    """Tells one version of a client's settings from another, its people included."""
    people = sorted([u.id, u.email, sorted(u.roles)] for u in cfg.users)
    return hashlib.sha256(json.dumps([config_hash(cfg), people]).encode()).hexdigest()


def read(conn, client_id: str) -> TenantConfig | None:
    row = conn.execute(
        """SELECT t.config, coalesce(json_agg(json_build_object('id', u.id, 'email', u.email, 'roles', u.roles)
                                                   ORDER BY u.id)
                  FILTER (WHERE u.id IS NOT NULL), '[]') AS users
             FROM platform.tenants t LEFT JOIN platform.users u ON u.tenant_id = t.id
            WHERE t.id = %s AND coalesce(t.config->>'kind', 'client') = 'client' GROUP BY t.id""",
        (client_id,)).fetchone()
    return TenantConfig.model_validate({**row["config"], "users": row["users"]}) if row else None


def shown(cfg: TenantConfig) -> dict:
    """Without its sign-in, which an admin decides on the site, and without emails."""
    config = {k: v for k, v in cfg.public_json().items() if k != "sso"}
    return config | {"users": [{"id": u.id, "roles": u.roles} for u in cfg.users]}


def propose(now: TenantConfig, sent: dict, reviewed: bool = False) -> tuple[TenantConfig, list[str]]:
    """The settings that were sent, and which sections differ from today's. Refused if this way can't change one.

    ``reviewed`` is for a file merged on GitHub, where someone else can look at it first.
    """
    if sent.get("sso") is None and now.sso:
        sent = sent | {"sso": now.sso.model_dump()}
    known = {u.id: u.email for u in now.users}
    problems, people = [], []
    for u in sent.get("users") or []:
        u = dict(u) if isinstance(u, dict) else {}
        uid, email = str(u.get("id", "")), u.get("email")
        if uid in known:
            if email and str(email).lower() != known[uid].lower():
                problems.append(f"users: {uid}'s email decides who signs in, so it can't be changed. "
                                "Remove them and add the new person under another ID")
            email = known[uid]
        elif not EMAIL.match(str(email or "")):
            problems.append(f"users: give {uid or 'the new person'} an email")
        people.append(u | {"email": email or ""})
    try:
        new = TenantConfig.model_validate({**sent, "users": people})
    except (ValidationError, TypeError) as exc:
        errors = exc.errors() if isinstance(exc, ValidationError) else [{"loc": ("config",), "msg": str(exc)}]
        raise Refused(problems + [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in errors]) from exc
    before, after = now.model_dump(), new.model_dump()
    for people in (before["users"], after["users"]):  # their order means nothing
        people.sort(key=lambda u: u["id"])
    changed = sorted(k for k in after if after[k] != before[k])
    problems += [f"{k}: {why}" for k, why in (FIXED if reviewed else FIXED | REVIEWED).items() if k in changed]
    if new.evals.pass_bar < now.evals.pass_bar:
        problems.append("evals.pass_bar: it can go up here, but not down")
    if len({u.id for u in new.users}) != len(new.users) or len({u.email.lower() for u in new.users}) != len(new.users):
        problems.append("users: someone is listed twice")
    if "model" in changed:
        choices = {("offline", new.model.name), (now.model.provider, now.model.name)}
        if offer := offered():
            choices.add((offer.provider, offer.name))
        if (new.model.provider, new.model.name) not in choices:
            problems.append("model: this site doesn't offer that one")
    if problems:
        raise Refused(problems)
    return new, changed


@router.get("/clients")
def clients(p: Principal = Depends(engineer)) -> list[dict]:
    found = _clients(p)
    with control_plane_tx() as conn:
        health = [client_status(conn, c) for c in found]
    return [{"id": c.id, "name": c.name, "model": c.model.name, "live": h["live"],
             "to_do": [label for _, label, done in h["checklist"] if not done]}
            for c, h in zip(found, health, strict=True)]


@router.get("/clients/{client_id}")
def fetch(client_id: str, p: Principal = Depends(engineer)) -> dict:
    cfg = _client(p, client_id)
    return {"config": shown(cfg), "version": version(cfg)}


@router.post("/clients/{client_id}/check")
def check(client_id: str, body: Change, p: Principal = Depends(engineer)) -> dict:
    """The quick checks. Nothing is run or saved."""
    try:
        new, changed = propose(_client(p, client_id), body.config)
    except Refused as exc:
        return {"changed": [], "errors": exc.problems, "warnings": []}
    findings = check_config(new)
    return {"changed": changed} | {f"{level}s": [f"{f.message}. Fix: {f.fix}" for f in findings if f.level == level]
                                   for level in ("error", "warning")}


@router.post("/clients/{client_id}/test", status_code=202)
def test(client_id: str, body: Change, p: Principal = Depends(engineer)) -> dict:
    """Run the client's tests on these settings, and change nothing."""
    return {"change": _start(p, client_id, body, save=False)}


@router.post("/clients/{client_id}/save", status_code=202)
def save(client_id: str, body: Change, p: Principal = Depends(engineer)) -> dict:
    """Run the client's tests on these settings, and use them if they pass."""
    return {"change": _start(p, client_id, body, save=True)}


@router.get("/clients/{client_id}/changes/{change_id}")
def result(client_id: str, change_id: int, p: Principal = Depends(engineer)) -> dict:
    _client(p, client_id)
    return outcome(client_id, change_id)


def outcome(client_id: str, change_id: int, from_github: bool = False) -> dict:
    with control_plane_tx() as conn:
        row = conn.execute(
            f"""SELECT waiting, reasons, changed,
                       CASE WHEN outcome IS NULL AND started_at < now() - interval '{GIVEN_UP_AFTER}'
                            THEN 'failed' ELSE coalesce(outcome, 'running') END AS outcome
                  FROM platform.config_changes WHERE tenant_id = %s AND id = %s AND (file IS NOT NULL) = %s""",
            (client_id, change_id, from_github)).fetchone()
    if row is None:
        raise HTTPException(404, "change not found")
    return row


def _start(p: Principal, client_id: str, body: Change, save: bool) -> int:
    now = _client(p, client_id)
    if version(now) != body.base:
        raise HTTPException(409, "this client changed on the site since you fetched it. Fetch it again")
    return start(now, body.config, p.user_id, save, None if save else body.tests)


def start(now: TenantConfig, sent: dict, by: str, save: bool, tests: list[dict] | None, file: dict | None = None,
          first: bool = False) -> int:
    """Begin testing a change. ``file`` says which commit it's from, and ``first`` that GitHub is taking it over."""
    try:
        new, changed = propose(now, sent, reviewed=file is not None)
        errors = [f"{f.message}. Fix: {f.fix}" for f in check_config(new) if f.level == "error"] + _bad_tests(tests)
        if first and changed:
            errors.append(f"The first file has to match what the site has, and this differs in: {', '.join(changed)}. "
                          "Fetch it again, and make changes in the next pull request")
        if errors:
            raise Refused(errors)
        if save and not changed and file is None:
            raise Refused(["Nothing differs from what the site has."])
        change = _record(now, new, changed, save, by, tests, file)
    except Refused as exc:
        raise HTTPException(422, exc.problems) from exc
    threading.Thread(target=run, args=(new, change), daemon=True, name=f"change-{now.id}").start()
    return change


def _bad_tests(tests: list[dict] | None) -> list[str]:
    from .evals import ROOT, Scenario, load_scenarios

    problems, seen = [], {s.id for s in load_scenarios(ROOT / "evals" / "shared")} if tests else set()
    for n, t in enumerate(tests or [], 1):
        try:
            name = Scenario.model_validate(t).id
            problems += [f"tests: two are called {name}"] if name in seen else []
            seen.add(name)
        except ValidationError as exc:
            e = exc.errors()[0]
            problems.append(f"tests: {t.get('id') or f'number {n}'}: {'.'.join(map(str, e['loc']))}: {e['msg']}")
    return problems


def _record(now: TenantConfig, new: TenantConfig, changed: list[str], save: bool, by: str,
            tests: list[dict] | None, file: dict | None) -> int:
    try:
        with control_plane_tx() as conn:
            if not status(conn, now.id)["here"]:
                raise Refused(["This client is managed by its file in the platform's own tenants/ folder."])
            _lock(conn, now.id)
            if save and file is None and kept(conn, now.id):
                raise Refused([KEPT])
            if taken := _taken_secret(conn, new):
                raise Refused([f"The secret {taken} belongs to another client."])
            conn.execute(f"""UPDATE platform.config_changes SET outcome = 'failed', ended_at = now()
                              WHERE tenant_id = %s AND outcome IS NULL
                                AND started_at < now() - interval '{GIVEN_UP_AFTER}'""", (now.id,))
            return conn.execute(
                """INSERT INTO platform.config_changes (tenant_id, proposed, base, changed, save, asked_by, tests, file)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (now.id, new.model_dump_json(), version(now), changed, save, by,
                 None if tests is None else json.dumps(tests), json.dumps(file) if file else None)).fetchone()["id"]
    except psycopg.errors.UniqueViolation as exc:
        raise Refused(["A change to this client is already being tested."]) from exc


def run(new: TenantConfig, change_id: int) -> str:
    with turn("config_changes", change_id):
        return _run(new, change_id)


def _run(new: TenantConfig, change_id: int) -> str:
    from .evals import failures, gate_verdict, record_results, run_suite, summarize

    with control_plane_tx() as conn:
        sent = conn.execute("SELECT tests FROM platform.config_changes WHERE id = %s", (change_id,)).fetchone()
    tests = own_tests(new.id) if sent["tests"] is None else sent["tests"]
    summary = None
    try:
        real = new.model.provider != "offline"
        if real and (problem := _no_answer(new.model)):
            outcome, reasons = "failed", [problem]
        else:
            summary = summarize(run_suite([new], TRIALS, new.model.name if real else None, own=tests), [new])
            summary |= {"model": new.model.name if real else "offline"}
            ok, reasons = gate_verdict(summary)
            outcome = "passed" if ok else "refused"
            reasons += [] if ok else failures(summary)
    except Exception:
        log.exception("change %s to %s broke", change_id, new.id)
        outcome, reasons = "failed", ["The tests broke before they finished. The app's log says why."]
    outcome = _finish(new, change_id, outcome, reasons)
    if summary:
        record_results(summary, TRIALS)
    return outcome


def _finish(new: TenantConfig, change_id: int, outcome: str, reasons: list[str]) -> str:
    with control_plane_tx() as conn:
        _lock(conn, new.id)
        asked = conn.execute("""SELECT base, save, asked_by, changed, tests, file FROM platform.config_changes
                                 WHERE id = %s AND outcome IS NULL""", (change_id,)).fetchone()
        if asked is None:  # given up on, and perhaps started again
            return "failed"
        if outcome == "passed" and asked["save"]:
            conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s FOR UPDATE", (new.id,))
            now, row, file = read(conn, new.id), kept(conn, new.id), asked["file"]
            if now is None or version(now) != asked["base"]:
                outcome, reasons = "failed", ["This client changed on the site during the tests. Fetch it again."]
            elif file is None and row:
                outcome, reasons = "failed", [KEPT]
            elif file and row and file["run_number"] < row["run_number"]:
                outcome, reasons = "failed", ["A newer change came in during the tests."]
            elif taken := _taken_secret(conn, new):
                outcome, reasons = "refused", [f"The secret {taken} belongs to another client."]
            else:
                _save(conn, new)
                if file:
                    keep(conn, new.id, asked["tests"], file)
                outcome = "saved"
        conn.execute("UPDATE platform.config_changes SET outcome = %s, reasons = %s, ended_at = now() WHERE id = %s",
                     (outcome, reasons, change_id))
        if asked["save"]:
            _log(conn, new.id, asked["asked_by"], "config_changed" if outcome == "saved" else "config_not_changed",
                 {"changed": asked["changed"], "from": asked["base"][:12], "to": version(new)[:12], "reasons": reasons}
                 | ({"commit": asked["file"]["commit"]} if asked["file"] else {}))
    return outcome


def _taken_secret(conn, cfg: TenantConfig) -> str | None:
    """A secret another client's settings name. With it, this client would write into the other's system."""
    names = {v for c in cfg.connectors.values() for v in (c.secret, c.eval_secret) if v}
    names |= {cfg.ingest.secret} if cfg.ingest else set()
    if not names:
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('client secrets', 0))")
    row = conn.execute(
        """SELECT s.name FROM platform.tenants t,
                  LATERAL (SELECT t.config->'ingest'->>'secret' AS name
                           UNION ALL SELECT c.value->>k FROM jsonb_each(coalesce(t.config->'connectors', '{}')) c,
                                            unnest(ARRAY['secret', 'eval_secret']) k) s
            WHERE t.id <> %s AND coalesce(t.config->>'kind', 'client') = 'client' AND s.name = ANY(%s) LIMIT 1""",
        (cfg.id, sorted(names))).fetchone()
    return row["name"] if row else None


def _save(conn, cfg: TenantConfig) -> None:
    conn.execute("""UPDATE platform.tenants SET name = %s, config = %s, config_hash = %s, updated_at = now()
                     WHERE id = %s""", (cfg.name, json.dumps(cfg.public_json()), config_hash(cfg), cfg.id))
    conn.execute("DELETE FROM platform.users WHERE tenant_id = %s", (cfg.id,))  # a passkey goes by ID and email
    for u in cfg.users:
        conn.execute("INSERT INTO platform.users (tenant_id, id, email, roles) VALUES (%s, %s, %s, %s)",
                     (cfg.id, u.id, u.email, u.roles))
