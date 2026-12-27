"""Onboarding a client: config checks with fixes, and the go-live checklist.

Used by the FDE command line (``agentplatform client check``) and the FDE console. Every check
says what's wrong and what to do about it, because the platform's customer is the FDE.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import ValidationError

from .config import TenantConfig, sync_tenants
from .fallback import RULES
from .registry import load_all


@dataclass(frozen=True)
class Finding:
    level: str  # error | warning
    message: str
    fix: str


def check_config(cfg: TenantConfig, scenarios_dir: Path | None = None,
                 promoted: frozenset[str] = frozenset()) -> list[Finding]:
    tools = load_all()
    out: list[Finding] = []
    user_roles = {u.id: set(u.roles) for u in cfg.users}

    if not cfg.users:
        out.append(Finding("error", "no users", "add at least one user under users:"))
    for name, agent in cfg.agents.items():
        if not agent.enabled:
            continue
        for t in agent.tools:
            if t not in tools:
                out.append(Finding("error", f"agent '{name}' uses unknown tool '{t}'",
                                   f"pick one of: {', '.join(sorted(tools))}"))
                continue
            allowed = set(cfg.roles.get(t, []))
            if not allowed:
                out.append(Finding("error", f"tool '{t}' has no roles, so nobody can use it",
                                   f"add roles: {{{t}: [<role>]}}"))
            elif not any(allowed & r for r in user_roles.values()):
                out.append(Finding("warning", f"no user has a role that can use '{t}'",
                                   f"give a user one of {sorted(allowed)}"))
            prefix = tools[t].secret_prefix
            if prefix:
                conn_cfg = cfg.connectors.get(t)
                if conn_cfg is None:
                    out.append(Finding("error", f"'{t}' needs a per-client secret",
                                       f"add connectors: {{{t}: {{secret: {prefix}<CLIENT>}}}} and set that "
                                       "variable in the host's secret store"))
                else:
                    for key in ("secret", "eval_secret"):
                        value = getattr(conn_cfg, key)
                        if value and not value.startswith(prefix):
                            out.append(Finding("error", f"connectors.{t}.{key} '{value}' must start with {prefix}",
                                               f"rename it, e.g. {prefix}{cfg.id.split('-')[0].upper()}"))
                    if not conn_cfg.eval_secret:
                        out.append(Finding("warning", f"'{t}' has no eval_secret, so evals can't exercise it",
                                           "point eval_secret at a sandbox or test account, never the client's own"))
            if tools[t].status == "experimental" and t not in promoted:
                out.append(Finding("warning", f"'{t}' is experimental (owner: {tools[t].owner})",
                                   "fine for a pilot; ask the platform team to promote it before go-live"))
    if "ingest_documents" not in cfg.roles:
        out.append(Finding("warning", "no role can ingest documents",
                           "add roles: {ingest_documents: [<role>]}"))

    if cfg.ingest is not None:
        held = user_roles.get(cfg.ingest.run_as)
        if held is None:
            out.append(Finding("error", f"ingest.run_as is '{cfg.ingest.run_as}', who isn't a user",
                               "add a service user under users: with only the roles intake needs"))
        elif not held & set(cfg.roles.get("ingest_documents", [])):
            out.append(Finding("error", f"'{cfg.ingest.run_as}' may not ingest documents",
                               "give them a role listed under roles.ingest_documents"))
        if cfg.ingest.agent not in cfg.agents or not cfg.agents[cfg.ingest.agent].enabled:
            out.append(Finding("error", f"ingest.agent '{cfg.ingest.agent}' isn't enabled", "enable it under agents:"))

    review_roles = set(cfg.roles.get("review_runs", []))
    reviewers = [r for r in user_roles.values() if r & review_roles]
    if cfg.users and not reviewers:
        out.append(Finding("warning", "nobody can review flagged runs",
                           "add roles: {review_runs: [<role>]} with a role some user has"))
    elif reviewers:
        for uid, held in user_roles.items():  # a reviewer must hold every role the run used (ADR 0011)
            if not any(held <= r for r in reviewers):
                out.append(Finding("warning", f"no reviewer can decide runs by '{uid}'",
                                   f"give a reviewer all of that user's roles: {sorted(held)}"))

    if cfg.model.provider != "offline" and cfg.budgets.max_tokens_per_run < 20000:
        out.append(Finding("warning", f"token budget {cfg.budgets.max_tokens_per_run} is low for a real model",
                           "live runs resend the whole conversation each step; 30000 is a tested starting point"))
    if cfg.model.fallback and not any(a in RULES for a, c in cfg.agents.items() if c.enabled):
        out.append(Finding("warning", "model.fallback is on, but no enabled agent has rules to fall back to",
                           f"remove it, or enable one of: {', '.join(sorted(RULES))}"))
    if not cfg.value.baseline_source.strip():
        out.append(Finding("warning", "the value scoreboard's minutes have no stated source",
                           "set value.baseline_source, e.g. 'timed 20 documents with the client on 2026-12-01'"))
    if cfg.evals.pass_bar < 0.8:
        out.append(Finding("warning", f"pass bar {cfg.evals.pass_bar:.0%} is below 80%",
                           "raise evals.pass_bar unless the client agreed to a lower bar"))

    personas = cfg.evals.users
    for persona in ("writer", "reader"):
        uid = personas.get(persona)
        if uid is None:
            out.append(Finding("error", f"no '{persona}' eval persona", f"set evals.users.{persona} to a user id"))
        elif uid not in user_roles:
            out.append(Finding("error", f"eval persona '{persona}' is '{uid}', who isn't a user",
                               "use an id from users:"))
    write_roles = {r for t, rs in cfg.roles.items() if t in tools and tools[t].writes for r in rs}
    if personas.get("writer") in user_roles and not user_roles[personas["writer"]] & write_roles:
        out.append(Finding("error", "the writer persona can't write", "give them a role that can use a write tool"))
    if personas.get("reader") in user_roles and user_roles[personas["reader"]] & write_roles:
        out.append(Finding("warning", "the reader persona can write, so 'reader-cannot-write' will fail",
                           "pick a read-only user as the reader"))

    if not cfg.team.fdes:
        out.append(Finding("warning", "no FDE assigned", "add team: {fdes: [<your id>]}"))
    if scenarios_dir is not None:
        if not scenarios_dir.exists() or not any(scenarios_dir.glob("*.yaml")):
            out.append(Finding("warning", "no client-specific eval scenarios",
                               f"add one under {scenarios_dir}; the shared suite still runs"))
        else:
            from .evals import Scenario
            for p in sorted(scenarios_dir.glob("*.yaml")):
                try:
                    Scenario.model_validate(yaml.safe_load(p.read_text()))
                except (ValidationError, yaml.YAMLError) as exc:
                    out.append(Finding("error", f"scenario {p.name} is invalid", str(exc).splitlines()[0]))
    return out


def check_file(path: Path, scenarios_root: Path) -> tuple[TenantConfig | None, list[Finding]]:
    try:
        cfg = TenantConfig.model_validate(yaml.safe_load(path.read_text()))
    except yaml.YAMLError as exc:
        return None, [Finding("error", "YAML doesn't parse", str(exc).splitlines()[0])]
    except ValidationError as exc:
        return None, [Finding("error", f"{'.'.join(map(str, e['loc']))}: {e['msg']}", "fix the field in the YAML")
                      for e in exc.errors()]
    if cfg.id != path.stem:
        return cfg, [Finding("error", f"id '{cfg.id}' doesn't match the file name", f"rename to {cfg.id}.yaml")]
    return cfg, check_config(cfg, scenarios_root / cfg.id)


# ---------------------------------------------------------------------------- adding a client from the console

EMAIL = re.compile(r"^[^@\s,;<>]{1,64}@[A-Za-z0-9.-]{1,180}\.[A-Za-z]{2,}\Z")
MAX_PEOPLE = 50


class Refused(Exception):
    """Why a client wasn't added, as sentences for the person adding it."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")


def new_client(name: str, client_id: str, managers: str, staff: str, documents: str, fde: str) -> TenantConfig:
    """The config for a client typed into the console: the command line's template with these values in it."""
    from .cli import CLIENT_TEMPLATE

    name, client_id, documents = " ".join(name.split()), client_id.strip() or slug(name), documents.strip()
    problems = []
    if not 1 <= len(name) <= 100:
        problems.append("Give the company a name of up to 100 characters.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", client_id):
        problems.append("The company ID must be 2 to 63 lowercase letters, digits and dashes, such as acme-corp.")
    if not 1 <= len(documents) <= 500:
        problems.append("Say what their documents are and what to save, in up to 500 characters.")

    users, people = [], [(e, ["ops_lead", "staff"]) for e in managers.split()] + [(e, ["staff"]) for e in staff.split()]
    if not managers.split() or not staff.split():
        problems.append("List at least one manager and one staff member. The tests act as one of each.")
    if len(people) > MAX_PEOPLE:
        problems.append(f"List at most {MAX_PEOPLE} people here.")
        people = []
    for email, roles in people:
        if not EMAIL.match(email):
            problems.append(f"'{email[:80]}' isn't an email address.")
            continue
        if any(u["email"].lower() == email.lower() for u in users):
            problems.append(f"{email} is listed twice.")
            continue
        uid = base = slug(email.partition("@")[0]) or "user"
        n = 1
        while any(u["id"] == uid for u in users):
            n += 1
            uid = f"{base}-{n}"
        users.append({"id": uid, "email": email, "roles": roles})
    if problems:
        raise Refused(problems)

    raw = yaml.safe_load(CLIENT_TEMPLATE.format(id="placeholder", name="placeholder", fde="placeholder"))
    raw |= {"id": client_id, "name": name, "users": users, "team": {"fdes": [fde]}}
    raw["agents"]["document_intake"]["instructions_extra"] = documents
    raw["evals"]["users"] = {"writer": users[0]["id"], "reader": users[len(managers.split())]["id"]}
    try:
        return TenantConfig.model_validate(raw)
    except ValidationError as exc:
        raise Refused([f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]) from exc


def check_new(cfg: TenantConfig) -> None:
    """The quick checks on a new client, before its tests."""
    from .db import control_plane_tx

    errors = [f"{f.message}. Fix: {f.fix}." for f in check_config(cfg) if f.level == "error"]
    if errors:
        raise Refused(errors)
    with control_plane_tx() as conn:  # before the slow part; sync_tenants checks again when it writes
        if conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (cfg.id,)).fetchone():
            raise Refused([f"There is already a client with the ID '{cfg.id}'."])


def add_client(cfg: TenantConfig, by: str) -> None:
    """Check a new client's config, run the eval gate on it, and only then put it in use (ADR 0022)."""
    from .evals import failures, gate_verdict, record_results, run_suite, summarize

    check_new(cfg)
    summary = summarize(run_suite([cfg], k=1), [cfg]) | {"model": "offline"}
    ok, reasons = gate_verdict(summary)
    if not ok:
        raise Refused(["The tests didn't pass, so this client wasn't added.", *reasons, *failures(summary)])
    try:
        sync_tenants([cfg], added_by=by)
    except ValueError as exc:
        raise Refused([str(exc)]) from exc
    record_results(summary, 1)


CHECKLIST = [
    ("config", "Config passes checks"),
    ("users", "Users and roles set up"),
    ("documents", "Documents ingested"),
    ("first_run", "First governed run completed"),
    ("evals", "Evals meet the pass bar, no leaks, no corrected mistake repeated"),
]


def client_status(conn, cfg: TenantConfig) -> dict:
    """Go-live checklist and time-to-first-value for one client. Metadata only: counts, never content."""
    tid = cfg.id
    row = conn.execute(
        """SELECT t.created_at,
                  (SELECT count(*) FROM platform.users u WHERE u.tenant_id = t.id) AS users,
                  (SELECT count(*) FROM platform.documents d WHERE d.tenant_id = t.id) AS documents,
                  (SELECT count(*) FROM platform.runs r WHERE r.tenant_id = t.id) AS runs,
                  (SELECT min(r.ended_at) FROM platform.runs r
                    WHERE r.tenant_id = t.id AND r.status = 'completed' AND NOT r.sample) AS first_completed
             FROM platform.tenants t WHERE t.id = %s""", (tid,)).fetchone()
    ev = conn.execute(  # a proposed config's result says nothing about this client until that config is loaded
        """SELECT e.model, e.k, e.scenarios, e.pass_k_rate::float, e.pass_bar::float, e.leaks, e.corrections,
                  e.corrections_passed, e.created_at
             FROM platform.eval_runs e JOIN platform.tenants t ON t.id = e.tenant_id
            WHERE e.tenant_id = %s AND (e.proposed_hash IS NULL OR e.proposed_hash = t.config_hash)
            ORDER BY e.created_at DESC LIMIT 1""", (tid,)).fetchone()
    from .promotion import promoted
    findings = check_config(cfg, promoted=frozenset(promoted(conn)))
    done = {
        "config": not any(f.level == "error" for f in findings),
        "users": row["users"] > 0,
        "documents": row["documents"] > 0,
        "first_run": row["first_completed"] is not None,
        "evals": bool(ev) and ev["leaks"] == 0 and ev["pass_k_rate"] >= ev["pass_bar"]
                 and ev["corrections_passed"] == ev["corrections"],
    }
    ttfv = None
    if row["first_completed"]:
        ttfv = max(0.0, (row["first_completed"] - row["created_at"]).total_seconds())
    return {"tenant": tid, "name": cfg.name, "created_at": row["created_at"], "runs": row["runs"],
            "documents": row["documents"], "checklist": [(k, label, done[k]) for k, label in CHECKLIST],
            "live": all(done.values()), "time_to_first_value_s": ttfv, "latest_eval": ev, "findings": findings}
