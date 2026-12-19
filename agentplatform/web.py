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

from .db import control_plane_tx, tenant_tx
from .identity import AuthError, Principal, issue_user_token, verify_user_token
from .models import OfflineIntakeModel
from .runtime import run_agent
from .scoreboard import scoreboard
from .settings import demo_mode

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
    return f"{p.user_id} · platform admin" if p.is_platform_admin else f"{p.user_id} · {p.tenant_id}"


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
    return RedirectResponse("/admin" if p.is_platform_admin else "/tenant", status_code=303)


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"who": None, "error": None})


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, token: str = Form(...)):
    token = token.strip()
    if _page_principal(token) is None:
        return templates.TemplateResponse(request, "login.html", {"who": None, "error": "That token isn't valid."},
                                          status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=request.url.scheme == "https",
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
    keys = ("runs", "documents_processed", "minutes_saved", "blocked_actions", "cost_usd")
    totals = {k: sum(r[k] for r in rows) for k in keys}
    return templates.TemplateResponse(request, "admin.html", {"who": _who(p), "rows": rows, "totals": totals})


@router.get("/tenant", response_class=HTMLResponse)
def tenant_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_admin:
        return RedirectResponse("/admin", status_code=303)
    with tenant_tx(p.tenant_id) as conn:
        rows = scoreboard(conn)
        runs = conn.execute(
            """SELECT id::text, agent, user_id, status, stop_reason, tokens_used, cost_usd::float, started_at,
                      extract(epoch FROM ended_at - started_at)::float AS duration_s
                 FROM platform.runs ORDER BY started_at DESC LIMIT 20""").fetchall()
    if not rows:
        raise HTTPException(404, "unknown tenant")
    return templates.TemplateResponse(request, "tenant.html",
                                      {"who": _who(p), "row": rows[0], "runs": runs, "demo": demo_mode()})


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_page(run_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_admin:
        raise HTTPException(403, "platform admins do not read client audit trails")
    with tenant_tx(p.tenant_id) as conn:
        try:
            run = conn.execute(
                """SELECT id::text, agent, user_id, status, stop_reason, tokens_used, cost_usd::float
                     FROM platform.runs WHERE id = %s::uuid""", (run_id,)).fetchone()
        except Exception:  # malformed id
            run = None
        if run is None:  # another tenant's run looks exactly like a missing one
            raise HTTPException(404, "run not found")
        events = conn.execute(
            """SELECT event_type, tool, decision, reason, input, result, tokens
                 FROM platform.audit_events WHERE run_id = %s::uuid ORDER BY id""", (run_id,)).fetchall()
    for e in events:
        e["input_text"], e["result_text"] = _short(e["input"]), _short(e["result"])
    return templates.TemplateResponse(request, "run.html", {"who": _who(p), "run": run, "events": events})


# ---------------------------------------------------------------------------- public demo

PERSONAS = {
    "dana": {"key": "dana", "name": "Dana", "tenant": "northwind-hvac", "company": "Northwind HVAC Supply",
             "title": "Operations manager", "blurb": "Can run intake and write to the CRM."},
    "priya": {"key": "priya", "name": "Priya", "tenant": "brightsmile-dental", "company": "BrightSmile Dental Group",
              "title": "Procurement lead", "blurb": "Sees procurement-only documents the office admin can't."},
    "admin": {"key": "admin", "name": "the platform admin", "tenant": "platform", "company": "Platform team",
              "title": "Platform admin", "blurb": "Every client side by side. Numbers only, no client data."},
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
    if p["tenant"] == "platform":
        token = issue_user_token("platform-admin", "platform", ["platform_admin"], ttl=3600)
    else:
        with control_plane_tx() as conn:
            row = conn.execute("SELECT roles FROM platform.users WHERE tenant_id = %s AND id = %s",
                               (p["tenant"], persona)).fetchone()
        if row is None:
            raise HTTPException(503, "demo data is not loaded")
        token = issue_user_token(persona, p["tenant"], row["roles"], ttl=3600)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=request.url.scheme == "https",
                    max_age=3600)
    return resp


@router.post("/demo/run")
def demo_run(request: Request, ap_session: str | None = Cookie(default=None)):
    if not demo_mode():
        raise HTTPException(404)
    p = _page_principal(ap_session)
    if p is None or p.is_platform_admin:
        raise HTTPException(403, "sign in as a client user")
    if not demo_limiter.allow(request.client.host if request.client else "unknown"):
        raise HTTPException(429, "demo run limit reached; try again later")
    company, contact = random.choice(FAKE_CONTACTS)
    email = f"{contact.split()[0].lower()}.{random.randint(100, 999)}@{company.split()[0].lower()}.example"
    kind = "Dealer application" if p.tenant_id == "northwind-hvac" else "Supplier onboarding form"
    body = f"{kind}\nCompany: {company}\nContact: {contact}\nEmail: {email}\nSubmitted through the public demo."
    with tenant_tx(p.tenant_id) as conn:
        acl = conn.execute("SELECT config->'roles'->'read_document' AS r FROM platform.tenants").fetchone()["r"]
        conn.execute("INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s)",
                     (f"{kind}: {company}", body, acl))
    # Always the offline model in the demo, whatever the tenant's YAML says: no AI spend.
    result = run_agent(p, "document_intake", f"{kind.lower()} {company}", OfflineIntakeModel())
    return RedirectResponse(f"/runs/{result.run_id}", status_code=303)
