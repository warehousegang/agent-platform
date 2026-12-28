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
from pydantic import BaseModel, ValidationError

from .config import TenantConfig, config_hash
from .connect import _lock, status
from .db import control_plane_tx
from .identity import Principal
from .onboarding import EMAIL, Refused, check_config, client_status
from .switch_model import GIVEN_UP_AFTER, TRIALS, _log, _no_answer, offered
from .terminal import engineer
from .turns import turn

# Each of these decides who gets in or which outside system is used, so one engineer can't change it alone.
ELSEWHERE = {
    "id": "a client keeps its ID",
    "kind": "it can't be changed",
    "sso": "ask for it on the client's page, where an admin approves it",
    "ingest": "it names a secret, so it needs an admin",
    "connectors": "they name secrets, so they need an admin",
    "team": "who works on a client is an admin's decision",
}

router = APIRouter(prefix="/v1/live")
log = logging.getLogger(__name__)


class Change(BaseModel, extra="forbid"):
    config: dict
    base: str = ""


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


def shown(cfg: TenantConfig) -> dict:
    return cfg.public_json() | {"users": [{"id": u.id, "roles": u.roles} for u in cfg.users]}


def propose(now: TenantConfig, sent: dict) -> tuple[TenantConfig, list[str]]:
    """The settings an engineer sent, and which sections differ from today's. Refused if they may not change one."""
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
    changed = sorted(k for k in after if after[k] != before[k])
    problems += [f"{k}: {why}" for k, why in ELSEWHERE.items() if k in changed]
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
    cfg = _client(p, client_id)
    with control_plane_tx() as conn:
        row = conn.execute(
            f"""SELECT waiting, reasons, changed,
                       CASE WHEN outcome IS NULL AND started_at < now() - interval '{GIVEN_UP_AFTER}'
                            THEN 'failed' ELSE coalesce(outcome, 'running') END AS outcome
                  FROM platform.config_changes WHERE tenant_id = %s AND id = %s""", (client_id, change_id)).fetchone()
    if row is None:
        raise HTTPException(404, "change not found")
    return row | {"version": version(cfg)}


def _start(p: Principal, client_id: str, body: Change, save: bool) -> int:
    now = _client(p, client_id)
    if version(now) != body.base:
        raise HTTPException(409, "this client changed on the site since you fetched it. Fetch it again")
    try:
        new, changed = propose(now, body.config)
        errors = [f"{f.message}. Fix: {f.fix}" for f in check_config(new) if f.level == "error"]
        if errors:
            raise Refused(errors)
        if save and not changed:
            raise Refused(["Nothing differs from what the site has."])
        change = _record(now, new, changed, save, p.user_id)
    except Refused as exc:
        raise HTTPException(422, exc.problems) from exc
    threading.Thread(target=run, args=(new, change), daemon=True, name=f"change-{client_id}").start()
    return change


def _record(now: TenantConfig, new: TenantConfig, changed: list[str], save: bool, by: str) -> int:
    try:
        with control_plane_tx() as conn:
            if not status(conn, now.id)["here"]:
                raise Refused(["This client is managed by its file in the platform's own tenants/ folder."])
            _lock(conn, now.id)
            conn.execute(f"""UPDATE platform.config_changes SET outcome = 'failed', ended_at = now()
                              WHERE tenant_id = %s AND outcome IS NULL
                                AND started_at < now() - interval '{GIVEN_UP_AFTER}'""", (now.id,))
            return conn.execute(
                """INSERT INTO platform.config_changes (tenant_id, proposed, base, changed, save, asked_by)
                   VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
                (now.id, new.model_dump_json(), version(now), changed, save, by)).fetchone()["id"]
    except psycopg.errors.UniqueViolation as exc:
        raise Refused(["A change to this client is already being tested."]) from exc


def run(new: TenantConfig, change_id: int) -> str:
    with turn("config_changes", change_id):
        return _run(new, change_id)


def _run(new: TenantConfig, change_id: int) -> str:
    from .evals import failures, gate_verdict, record_results, run_suite, summarize

    summary = None
    try:
        real = new.model.provider != "offline"
        if real and (problem := _no_answer(new.model)):
            outcome, reasons = "failed", [problem]
        else:
            summary = summarize(run_suite([new], TRIALS, new.model.name if real else None), [new])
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
    from .web import _assigned_configs

    with control_plane_tx() as conn:
        _lock(conn, new.id)
        asked = conn.execute("""SELECT base, save, asked_by, changed FROM platform.config_changes
                                 WHERE id = %s AND outcome IS NULL""", (change_id,)).fetchone()
        if asked is None:  # given up on, and perhaps started again
            return "failed"
        if outcome == "passed" and asked["save"]:
            conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s FOR UPDATE", (new.id,))
            now = next((c for c in _assigned_configs(conn, asked["asked_by"]) if c.id == new.id), None)
            if now is None or version(now) != asked["base"]:
                outcome, reasons = "failed", ["This client changed on the site during the tests. Fetch it again."]
            else:
                _save(conn, new)
                outcome = "saved"
        conn.execute("UPDATE platform.config_changes SET outcome = %s, reasons = %s, ended_at = now() WHERE id = %s",
                     (outcome, reasons, change_id))
        if asked["save"]:
            _log(conn, new.id, asked["asked_by"], "config_changed" if outcome == "saved" else "config_not_changed",
                 {"changed": asked["changed"], "from": asked["base"][:12], "to": version(new)[:12], "reasons": reasons})
    return outcome


def _save(conn, cfg: TenantConfig) -> None:
    conn.execute("""UPDATE platform.tenants SET name = %s, config = %s, config_hash = %s, updated_at = now()
                     WHERE id = %s""", (cfg.name, json.dumps(cfg.public_json()), config_hash(cfg), cfg.id))
    conn.execute("DELETE FROM platform.users WHERE tenant_id = %s", (cfg.id,))  # a passkey goes by ID and email
    for u in cfg.users:
        conn.execute("INSERT INTO platform.users (tenant_id, id, email, roles) VALUES (%s, %s, %s, %s)",
                     (cfg.id, u.id, u.email, u.roles))
