"""Server-rendered pages: the admin scoreboard, each client's runs, and each run's audit trail.

Sign-in is a user token pasted into a form and kept in an HttpOnly cookie, so tokens never
appear in URLs or browser history. The same isolation rules as the API apply: client pages
read through ``tenant_tx`` (row-level security), and the admin page sees numbers only.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Cookie, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .db import control_plane_tx, tenant_tx
from .identity import AuthError, Principal, verify_user_token
from .scoreboard import scoreboard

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


@router.get("/", response_class=HTMLResponse)
def home(ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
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
    resp = RedirectResponse("/login", status_code=303)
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
    return templates.TemplateResponse(request, "tenant.html", {"who": _who(p), "row": rows[0], "runs": runs})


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
