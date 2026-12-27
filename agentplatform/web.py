"""Server-rendered pages: the admin scoreboard, each client's runs, and each run's audit trail.

Sign-in is a user token pasted into a form and kept in an HttpOnly cookie, so tokens never
appear in URLs or browser history. The same isolation rules as the API apply: client pages
read through ``tenant_tx`` (row-level security), and the admin page sees numbers only.
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import APIRouter, Cookie, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .corrections import correct
from .corrections import form as correction_form
from .db import control_plane_tx, tenant_tx
from .identity import AuthError, Principal, issue_user_token, verify_user_token
from .models import OfflineIntakeModel
from .replay import ReplayError, replay_run
from .reviews import ReviewError, decide, queue
from .runtime import run_agent
from .scoreboard import scoreboard
from .settings import demo_mode, secure_cookies, visitor_address
from .trails import hide_run_content, load_trail, viewer_roles

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
COOKIE = "ap_session"


def _page_principal(token: str | None) -> Principal | None:
    if not token:
        return None
    try:
        return verify_user_token(token)
    except AuthError:
        return None


def _who(p: Principal) -> str:
    if p.is_platform_admin:
        return f"{p.user_id} · platform admin"
    if p.is_fde:
        return f"{p.user_id} · forward-deployed engineer"
    return f"{p.user_id} · {p.tenant_id}"


def _short(value, limit: int = 600) -> str:
    if value is None:
        return ""
    text = json.dumps(value, indent=1, default=str) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[:limit] + " …"


@router.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@router.get("/", response_class=HTMLResponse)
def home(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None and demo_mode():
        return templates.TemplateResponse(request, "demo.html", {"who": None, "personas": PERSONAS.values()})
    if p is None:
        return RedirectResponse("/login", status_code=303)
    target = "/admin" if p.is_platform_admin else "/fde" if p.is_fde else "/tenant"
    return RedirectResponse(target, status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"who": None, "error": None, "sso": _sso_offered()})


def _sso_offered() -> bool:
    """Show the identity-provider sign-in only when some client has it set up, and never in the demo."""
    from .sso import any_tenant_has_sso

    return not demo_mode() and any_tenant_has_sso()


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, token: str = Form(...)):
    token = token.strip()
    if _page_principal(token) is None:
        return templates.TemplateResponse(request, "login.html", {"who": None, "error": "That token isn't valid.",
                                                                  "sso": _sso_offered()}, status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=secure_cookies(request.url.scheme),
                    max_age=3600)
    return resp


@router.get("/logout")
def logout():
    resp = RedirectResponse("/" if demo_mode() else "/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if not p.is_platform_admin:
        raise HTTPException(403, "platform admin only")
    with control_plane_tx() as conn:
        rows = scoreboard(conn)
    totals = {k: sum(r[k] for r in rows) for k in ("runs", "documents_processed", "net_minutes_saved",
                                                   "errors_caught", "cost_usd")}
    return templates.TemplateResponse(request, "admin.html", {"who": _who(p), "rows": rows, "totals": totals,
                                                      "baseline": _baseline()})


@router.get("/tenant", response_class=HTMLResponse)
def tenant_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        return RedirectResponse("/", status_code=303)
    with tenant_tx(p.tenant_id) as conn:
        rows = scoreboard(conn)
        runs = conn.execute(
            """SELECT id::text, agent, user_id, status, stop_reason, tokens_used, cost_usd::float, started_at, roles,
                      extract(epoch FROM ended_at - started_at)::float AS duration_s
                 FROM platform.runs ORDER BY started_at DESC LIMIT 20""").fetchall()
        viewer = viewer_roles(conn, p)
        runs = [hide_run_content(r, viewer) for r in runs]
        links = _graph_links(conn, p)
    if not rows:
        raise HTTPException(404, "unknown tenant")
    return templates.TemplateResponse(request, "tenant.html", {"who": _who(p), "row": rows[0], "runs": runs,
                                                               "links": links, "demo": demo_mode(),
                                                               "baseline": _baseline(p.tenant_id)})


def _baseline(tenant_id: str | None = None) -> dict | None:
    """The measured baseline (ADR 0013), for admins and the client it was measured on."""
    from .baseline import compare

    result = compare()
    return result if result and tenant_id in (None, result["client"]) else None


def _graph_links(conn, p: Principal) -> list[dict]:
    """Context-graph links this user may see both ends of. Roles come from the control plane (ADR 0009)."""
    from .graph import visible_links

    user = conn.execute("SELECT roles FROM platform.users WHERE id = %s", (p.user_id,)).fetchone()
    return visible_links(conn, user["roles"]) if user else []


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not read client audit trails")
    with tenant_tx(p.tenant_id) as conn:
        trail = load_trail(conn, p, run_id)
        replay, no_replay = None, None
        if trail is not None and not trail[0]["content_hidden"]:
            try:
                replay = replay_run(conn, p, run_id)
            except ReplayError as exc:
                no_replay = str(exc)
        correction = correction_form(conn, p, run_id)
    if trail is None:  # another tenant's run looks exactly like a missing one
        raise HTTPException(404, "run not found")
    run, events = trail
    for e in events:
        e["input_text"], e["result_text"] = _short(e["input"]), _short(e["result"])
    return templates.TemplateResponse(request, "run.html", {"who": _who(p), "run": run, "events": events,
                                                            "replay": replay, "no_replay": no_replay,
                                                            "correction": correction, "demo": demo_mode()})


@router.post("/runs/{run_id}/correction")
def correct_run(run_id: str, action: str = Form(...), emails: str = Form(""),
                ap_session: str | None = Cookie(default=None)):
    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not review client runs")
    try:
        with tenant_tx(p.tenant_id) as conn:
            correct(conn, p, run_id, emails, action)
    except ReviewError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.get("/reviews", response_class=HTMLResponse)
def reviews_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not review client runs")
    with tenant_tx(p.tenant_id) as conn:
        q = queue(conn, p)
    return templates.TemplateResponse(request, "reviews.html", {"who": _who(p), "q": q, "demo": demo_mode()})


@router.post("/reviews/{run_id}")
def review_run(run_id: str, decision: str = Form(...), note: str = Form(""),
               minutes: str = Form(""), ap_session: str | None = Cookie(default=None)):
    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not review client runs")
    try:
        with tenant_tx(p.tenant_id) as conn:
            decide(conn, p, run_id, decision, note, minutes)
    except ReviewError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return RedirectResponse("/reviews", status_code=303)


# ---------------------------------------------------------------------------- public demo

PERSONAS = {
    "dana": {"key": "dana", "name": "Dana", "tenant": "northwind-hvac", "company": "Northwind HVAC Supply",
             "title": "Operations manager", "blurb": "Can run intake and write to the CRM."},
    "priya": {"key": "priya", "name": "Priya", "tenant": "brightsmile-dental", "company": "BrightSmile Dental Group",
              "title": "Procurement lead", "blurb": "Sees procurement-only documents the office admin can't."},
    "alex": {"key": "alex", "name": "Alex", "tenant": "platform", "company": "Forward-deployed engineering",
             "title": "Forward-deployed engineer", "roles": ["fde"],
             "blurb": "Onboards clients: config health, go-live checklist, evals, building blocks."},
    "admin": {"key": "admin", "name": "Admin", "tenant": "platform", "company": "Platform team",
              "title": "Platform admin", "blurb": "Every company side by side. Numbers only, never their data."},
}

FAKE_CONTACTS = [
    ("Harbor Mechanical", "Ines Alvarez"), ("Summit Climate Co", "Theo Grant"), ("Kestrel Air", "Mina Shah"),
    ("Lakeview Heating", "Omar Haddad"), ("Northstar Supply", "June Park"), ("Redwood Service", "Eli Brooks"),
]


class RateLimiter:
    """In-memory caps for the public demo: per visitor per hour, and per day overall."""

    def __init__(self, per_visitor_per_hour: int = 10, per_day: int = 300):
        self.per_visitor, self.per_day = per_visitor_per_hour, per_day
        self.visitors: dict[str, deque] = {}
        self.day: deque = deque()
        self.lock = threading.Lock()

    def allow(self, visitor: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            while self.day and self.day[0] < now - 86400:
                self.day.popleft()
            hits = self.visitors.setdefault(visitor, deque())
            while hits and hits[0] < now - 3600:
                hits.popleft()
            if len(hits) >= self.per_visitor or len(self.day) >= self.per_day:
                return False
            hits.append(now)
            self.day.append(now)
            return True


demo_limiter = RateLimiter()


@router.post("/demo/login")
def demo_login(request: Request, persona: str = Form(...)):
    if not demo_mode():
        raise HTTPException(404)
    p = PERSONAS.get(persona)
    if p is None:
        raise HTTPException(400, "unknown persona")
    if persona == "alex":
        token = issue_user_token("alex", "platform", ["fde"], ttl=3600)
    elif p["tenant"] == "platform":
        token = issue_user_token("platform-admin", "platform", ["platform_admin"], ttl=3600)
    else:
        with control_plane_tx() as conn:
            row = conn.execute("SELECT roles FROM platform.users WHERE tenant_id = %s AND id = %s",
                               (p["tenant"], persona)).fetchone()
        if row is None:
            raise HTTPException(503, "demo data is not loaded")
        token = issue_user_token(persona, p["tenant"], row["roles"], ttl=3600)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=secure_cookies(request.url.scheme),
                    max_age=3600)
    return resp


@router.post("/demo/run")
def demo_run(request: Request, ap_session: str | None = Cookie(default=None)):
    if not demo_mode():
        raise HTTPException(404)
    p = _page_principal(ap_session)
    if p is None or p.is_platform_staff:
        raise HTTPException(403, "sign in as a client user")
    if not demo_limiter.allow(visitor_address(request.headers, request.client and request.client.host)):
        raise HTTPException(429, "demo run limit reached; try again later")
    company, contact = random.choice(FAKE_CONTACTS)
    email = f"{contact.split()[0].lower()}.{random.randint(100, 999)}@{company.split()[0].lower()}.example"
    kind = "Dealer application" if p.tenant_id == "northwind-hvac" else "Supplier onboarding form"
    body = f"{kind}\nCompany: {company}\nContact: {contact}\nEmail: {email}\nSubmitted through switchyard."
    with tenant_tx(p.tenant_id) as conn:
        acl = conn.execute("SELECT config->'roles'->'read_document' AS r FROM platform.tenants").fetchone()["r"]
        doc = conn.execute(
            "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
            (f"{kind}: {company}", body, acl)).fetchone()["id"]
    # Always the offline model in the demo, whatever the tenant's YAML says: no AI spend.
    result = run_agent(p, "document_intake", f"{kind.lower()} {company}", OfflineIntakeModel(),
                       documents=frozenset({doc}))
    return RedirectResponse(f"/runs/{result.run_id}", status_code=303)


# ---------------------------------------------------------------------------- FDE console


def _fde(ap_session: str | None) -> Principal | RedirectResponse:
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if not p.is_fde:
        raise HTTPException(403, "forward-deployed engineers only")
    return p


def _assigned_configs(conn, fde_id: str) -> list:
    """Configs of clients this FDE is assigned to, rebuilt from the control plane."""
    from .config import TenantConfig

    rows = conn.execute(
        """SELECT t.config, coalesce(json_agg(json_build_object('id', u.id, 'email', u.email, 'roles', u.roles))
                  FILTER (WHERE u.id IS NOT NULL), '[]') AS users
             FROM platform.tenants t LEFT JOIN platform.users u ON u.tenant_id = t.id
            WHERE coalesce(t.config->>'kind', 'client') = 'client'
              AND t.config->'team'->'fdes' ? %s
            GROUP BY t.id ORDER BY t.id""", (fde_id,)).fetchall()
    return [TenantConfig.model_validate({**r["config"], "users": r["users"]}) for r in rows]


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "not yet"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = round(seconds / size, 1)
            return f"{n:g} {unit}{'' if n == 1 else 's'}"
    return f"{seconds:.0f} seconds"


@router.get("/fde", response_class=HTMLResponse)
def fde_home(request: Request, ap_session: str | None = Cookie(default=None)):
    from .onboarding import client_status

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    with control_plane_tx() as conn:
        clients = [client_status(conn, cfg) for cfg in _assigned_configs(conn, p.user_id)]
    for c in clients:
        c["ttfv"] = _duration(c["time_to_first_value_s"])
    return templates.TemplateResponse(request, "fde.html", {"who": _who(p), "clients": clients})


@router.get("/fde/clients/{client_id}", response_class=HTMLResponse)
def fde_client(client_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    import yaml

    from .onboarding import client_status

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    with control_plane_tx() as conn:
        cfg = next((c for c in _assigned_configs(conn, p.user_id) if c.id == client_id), None)
        if cfg is None:  # not assigned looks the same as not existing
            raise HTTPException(404, "client not found")
        status = client_status(conn, cfg)
        evals = conn.execute(
            """SELECT e.model, e.k, e.scenarios, e.pass_k_rate::float, e.pass_bar::float, e.leaks, e.corrections,
                      e.corrections_passed, e.created_at,
                      e.proposed_hash IS NOT NULL AND e.proposed_hash <> t.config_hash AS not_in_use
                 FROM platform.eval_runs e JOIN platform.tenants t ON t.id = e.tenant_id
                WHERE e.tenant_id = %s ORDER BY e.created_at DESC LIMIT 10""",
            (client_id,)).fetchall()
    config = cfg.model_dump(exclude={"users"})
    config["users"] = [{"id": u.id, "roles": u.roles} for u in cfg.users]  # no emails in the console
    status["ttfv"] = _duration(status["time_to_first_value_s"])
    return templates.TemplateResponse(request, "fde_client.html", {
        "who": _who(p), "c": status, "evals": evals,
        "config_yaml": yaml.safe_dump(config, sort_keys=False, width=100)})


@router.get("/fde/catalog", response_class=HTMLResponse)
def fde_catalog(request: Request, ap_session: str | None = Cookie(default=None)):
    from .config import TenantConfig
    from .registry import load_all

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    from .promotion import effective_status, history, promoted

    with control_plane_tx() as conn:
        rows = conn.execute("SELECT config FROM platform.tenants "
                            "WHERE coalesce(config->>'kind', 'client') = 'client'").fetchall()
        promos, reviews = promoted(conn), history(conn)
    configs = [TenantConfig.model_validate({**r["config"], "users": []}) for r in rows]
    tools = []
    for name, t in sorted(load_all().items()):
        used = sorted(c.id for c in configs if any(name in a.tools for a in c.agents.values() if a.enabled))
        tools.append({"name": name, "description": t.description, "status": effective_status(name, t, promos),
                      "owner": t.owner, "writes": t.writes, "used_by": used, "promotion": promos.get(name)})
    agents = {}
    for c in configs:
        for a, ac in c.agents.items():
            if ac.enabled:
                agents.setdefault(a, []).append(c.id)
    return templates.TemplateResponse(request, "fde_catalog.html",
                                      {"who": _who(p), "tools": tools, "agents": agents,
                                       "reviews": reviews})
