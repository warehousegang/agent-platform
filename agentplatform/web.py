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
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Cookie, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import wording
from .corrections import correct
from .corrections import form as correction_form
from .db import control_plane_tx, tenant_tx
from .documents import GROUPS, STATES, find_document, list_documents, may_start, runs_of
from .identity import AuthError, Principal, issue_user_token, verify_user_token
from .models import OfflineIntakeModel
from .replay import ReplayError, replay_run
from .reviews import ReviewError, count_waiting, decide, queue
from .runtime import run_agent
from .scoreboard import documents_by_week, scoreboard
from .settings import demo_mode, secure_cookies, visitor_address
from .trails import evidence, load_trail, recent_runs, viewer_roles

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
COOKIE = "ap_session"
templates.env.globals.update(demo_mode=demo_mode)
templates.env.filters.update(
    status_label=lambda v: wording.label(v, wording.STATUS), basis_label=lambda v: wording.label(v, wording.BASIS),
    agent_label=lambda v: wording.label(v, wording.AGENTS), reasons=wording.reasons)
CLIENT_NAV = [("Overview", "/tenant"), ("Documents", "/documents"), ("Review", "/reviews")]
FDE_NAV = [("My clients", "/fde"), ("Add a client", "/fde/new-client"), ("Building blocks", "/fde/catalog")]
ADMIN_NAV = [("Portfolio", "/admin"), ("Tools", "/admin/tools")]
CHART_WEEKS = 8
MAX_FORM_BYTES = 5_100_000  # one uploaded file and the fields around it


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


def _staff_nav(p: Principal) -> list[tuple[str, str]]:
    return (ADMIN_NAV if p.is_platform_admin else []) + (FDE_NAV if p.is_fde else [])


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
    return templates.TemplateResponse(request, "login.html", {"who": None, "error": None, **sign_in_ways()})


def sign_in_ways() -> dict:
    """Offer an identity provider only where one is set up, and never in the demo."""
    from .sso import any_tenant_has_sso
    from .staff import staff

    return {"passkeys": not demo_mode(), "sso": not demo_mode() and any_tenant_has_sso(),
            "staff": not demo_mode() and staff() is not None}


@router.post("/login", response_class=HTMLResponse)
def login(request: Request, token: str = Form(...)):
    token = token.strip()
    if _page_principal(token) is None:
        return templates.TemplateResponse(request, "login.html", {
            "who": None, "error": "That token isn't valid.", "token_error": True, **sign_in_ways()}, status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=secure_cookies(request.url.scheme),
                    max_age=3600)
    return resp


@router.get("/logout")
def logout():
    resp = RedirectResponse("/" if demo_mode() else "/login", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


def _admin(ap_session: str | None) -> Principal | RedirectResponse:
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if not p.is_platform_admin:
        raise HTTPException(403, "platform admin only")
    return p


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _admin(ap_session)
    return p if isinstance(p, RedirectResponse) else _admin_page(request, p, [])


def _admin_page(request: Request, p: Principal, problems: list[str]):
    from .connect import waiting as sign_in_requests

    with control_plane_tx() as conn:
        requests = sign_in_requests(conn)
        rows = scoreboard(conn)
        weekly = documents_by_week(conn)
        waiting = {r["tenant_id"]: r["n"] for r in conn.execute(
            """SELECT r.tenant_id, count(*) AS n FROM platform.runs r
                WHERE r.status = 'needs_review' AND NOT EXISTS (
                      SELECT 1 FROM platform.run_reviews v WHERE v.tenant_id = r.tenant_id AND v.run_id = r.id)
                GROUP BY r.tenant_id""").fetchall()}
    for r in rows:
        r["waiting"] = waiting.get(r["tenant"], 0)
    totals = {k: sum(r[k] for r in rows) for k in ("runs", "completed", "documents_processed", "net_minutes_saved",
                                                   "errors_caught", "cost_usd", "waiting")}
    totals["cost_per_outcome_usd"] = totals["cost_usd"] / totals["documents_processed"] if (
        totals["documents_processed"]) else None
    totals["pass_rate"] = totals["completed"] / totals["runs"] if totals["runs"] else None
    return templates.TemplateResponse(request, "admin.html", {
        "who": _who(p), "nav": _staff_nav(p), "active": "/admin", "rows": rows, "totals": totals,
        "basis": {k: _weakest(rows, k) for k in ("documents_processed", "net_minutes_saved", "errors_caught",
                                                 "cost_per_outcome_usd")},
        "chart": _chart(weekly, {r["tenant"]: r["name"] for r in rows}), "baseline": _baseline(),
        "requests": requests, "me": p.user_id, "problems": problems}, status_code=409 if problems else 200)


@router.get("/admin/tools", response_class=HTMLResponse)
def tools_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _admin(ap_session)
    return p if isinstance(p, RedirectResponse) else _tools_page(request, p, [])


def _tools_page(request: Request, p: Principal, problems: list[str]):
    from .promotion import history, waiting

    with control_plane_tx() as conn:
        tools, reviews = waiting(conn, p.user_id), history(conn)
    return templates.TemplateResponse(request, "admin_tools.html", {
        "who": _who(p), "nav": _staff_nav(p), "active": "/admin/tools", "tools": tools, "reviews": reviews,
        "problems": problems, "demo": demo_mode()}, status_code=409 if problems else 200)


@router.post("/admin/tools/{name}")
def approve_tool(name: str, request: Request, ap_session: str | None = Cookie(default=None)):
    """Approve a tool for every client. The reviewer is who signed in, never a name that was typed (ADR 0036)."""
    from .promotion import promote, tested_before_release
    from .registry import load_all

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    reviewer = _admin(ap_session)
    if isinstance(reviewer, RedirectResponse):
        return reviewer
    if name not in load_all():
        raise HTTPException(404, "tool not found")
    ok, checks = promote(name, reviewer.user_id, tested_before_release)
    if not ok:
        return _tools_page(request, reviewer, [f"{c.label}: {c.detail}" for c in checks if not c.passed])
    return RedirectResponse("/admin/tools", status_code=303)


@router.post("/admin/sign-in/{request_id}")
def decide_sign_in(request_id: int, request: Request, decision: str = Form(...),
                   ap_session: str | None = Cookie(default=None)):
    """Approve or decline an engineer's request to connect a client's identity provider (ADR 0026)."""
    from .connect import decide
    from .onboarding import Refused

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _admin(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    if decision not in {"approve", "decline"}:
        raise HTTPException(400, "decision must be approve or decline")
    try:
        decide(request_id, decision == "approve", by=p.user_id)
    except Refused as exc:
        return _admin_page(request, p, exc.problems)
    return RedirectResponse("/admin", status_code=303)


@router.get("/admin/people/{client_id}", response_class=HTMLResponse)
def people_page(client_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    p = _admin(ap_session)
    return p if isinstance(p, RedirectResponse) else _people_page(request, p, client_id)


@router.post("/admin/people/{client_id}/{user_id}", response_class=HTMLResponse)
def change_sign_in(client_id: str, user_id: str, request: Request, action: str = Form(...),
                   ap_session: str | None = Cookie(default=None)):
    """Make one person's sign-in link, or end their link and passkey (ADR 0029)."""
    from . import passkeys

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    if action not in {"link", "stop"}:
        raise HTTPException(400, "action must be link or stop")
    who = _admin(ap_session)
    if isinstance(who, RedirectResponse):
        return who
    try:
        if action == "stop":
            passkeys.stop(client_id, user_id, by=who.user_id)
            return RedirectResponse(f"/admin/people/{client_id}", status_code=303)
        token = passkeys.invite(client_id, user_id, by=who.user_id)
    except passkeys.PasskeyError as exc:
        return _people_page(request, who, client_id, problem=str(exc))
    return _people_page(request, who, client_id, link=f"{passkeys.origin(request)}/join#{token}", link_for=user_id)


def _people_page(request: Request, p: Principal, client_id: str, problem: str = "", link: str = "",
                 link_for: str = ""):
    from . import passkeys

    with control_plane_tx() as conn:
        client = conn.execute("""SELECT name, config->'sso'->>'issuer' AS sso FROM platform.tenants
                                  WHERE id = %s AND coalesce(config->>'kind', 'client') = 'client'""",
                              (client_id,)).fetchone()
        if client is None:
            raise HTTPException(404, "client not found")
        listed = passkeys.people(conn, client_id)
    return templates.TemplateResponse(request, "people.html", {
        "who": _who(p), "nav": _staff_nav(p), "active": "/admin", "tenant": client_id, "name": client["name"],
        "sso": client["sso"], "people": listed, "problem": problem, "link": link, "link_for": link_for,
        "days": passkeys.LINK_DAYS}, status_code=409 if problem else 200, headers={"Cache-Control": "no-store"})


def _weakest(rows: list[dict], figure: str) -> str:
    """A total is only as good as its weakest part. Clients with no runs add nothing to it."""
    kinds = {r["basis"][figure]["kind"] for r in rows if r["runs"]}
    return next((k for k in ("assumed", "simulated", "entered") if k in kinds), "measured")


def _chart(weekly: list[dict], names: dict[str, str], today: date | None = None) -> dict | None:
    """Documents per finished week, stacked by client. None until there are two weeks to compare."""
    today = today or datetime.now(UTC).date()
    this_week = today - timedelta(days=today.weekday())
    counts = {(r["week"], r["tenant"]): r["documents"] for r in weekly if r["week"] < this_week}
    if not counts:
        return None
    first, last = min(w for w, _ in counts), max(w for w, _ in counts)
    first = max(first, last - timedelta(weeks=CHART_WEEKS - 1))
    weeks = [first + timedelta(weeks=n) for n in range((last - first).days // 7 + 1)]
    if len(weeks) < 2:
        return None
    clients = sorted({t for w, t in counts if w >= first}, key=lambda t: -sum(
        n for (w, c), n in counts.items() if c == t and w >= first))
    bars = [{"week": w, "total": sum(counts.get((w, t), 0) for t in clients),
             "parts": [counts.get((w, t), 0) for t in clients]} for w in weeks]
    return {"clients": [names.get(t, t) for t in clients], "bars": bars, "top": max(b["total"] for b in bars)}


@router.get("/tenant", response_class=HTMLResponse)
def tenant_page(request: Request, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        return RedirectResponse("/", status_code=303)
    with tenant_tx(p.tenant_id) as conn:
        rows = scoreboard(conn)
        runs = recent_runs(conn, viewer_roles(conn, p))
        links = _graph_links(conn, p)
        waiting = count_waiting(conn)
    if not rows:
        raise HTTPException(404, "unknown tenant")
    return templates.TemplateResponse(request, "tenant.html", {
        "who": _who(p), "nav": CLIENT_NAV, "active": "/tenant", "waiting": waiting, "row": rows[0], "runs": runs,
        "links": links, "contacts": _contacts(links), "demo": demo_mode(), "baseline": _baseline(p.tenant_id)})


def _contacts(links: list[dict], limit: int = 10) -> list[dict]:
    """The same links as one row per contact: who, where they work, and the document that says so."""
    found: dict[str, dict] = {}
    for link in links:
        if link["from_type"] == "contact":
            found.setdefault(link["from_id"], {"name": link["from_name"]}).setdefault(
                link["to_type"], []).append(link["to_name"])
    return list(found.values())[:limit]


def _baseline(tenant_id: str | None = None) -> dict | None:
    """The measured baseline (ADR 0013), for admins and the client it was measured on, where that client exists."""
    from .baseline import compare

    result = compare()
    if not result or tenant_id not in (None, result["client"]):
        return None
    with control_plane_tx() as conn:
        here = conn.execute("SELECT 1 FROM platform.tenants WHERE id = %s", (result["client"],)).fetchone()
    return result if here else None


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
        waiting = count_waiting(conn)
    if trail is None:  # another tenant's run looks exactly like a missing one
        raise HTTPException(404, "run not found")
    run, events = trail
    for e in events:
        e["input_text"], e["result_text"], e["step"] = _short(e["input"]), _short(e["result"]), wording.step(e)
    found = evidence(events)
    return templates.TemplateResponse(request, "run.html", {"who": _who(p), "nav": CLIENT_NAV, "active": "/tenant",
                                                            "waiting": waiting, "run": run, "events": events,
                                                            "document": found["document"],
                                                            "steps": sum(e["event_type"] == "model_step"
                                                                         for e in events),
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
def reviews_page(request: Request, run: str | None = None, ap_session: str | None = Cookie(default=None)):
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not review client runs")
    with tenant_tx(p.tenant_id) as conn:
        q = queue(conn, p)
        waiting = count_waiting(conn)
        chosen = next((r for r in q["waiting"] if r["id"] == run), q["waiting"][0] if q["waiting"] else None)
        found = {"document": None, "proposed": None}
        if chosen and not chosen["content_hidden"]:
            found = evidence(load_trail(conn, p, chosen["id"])[1])
    return templates.TemplateResponse(request, "reviews.html", {
        "who": _who(p), "nav": CLIENT_NAV, "active": "/reviews", "waiting": waiting, "q": q, "chosen": chosen,
        "found": found, "demo": demo_mode()})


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


# ---------------------------------------------------------------------------- documents (ADR 0022)


def _client_user(ap_session: str | None) -> Principal | RedirectResponse:
    p = _page_principal(ap_session)
    if p is None:
        return RedirectResponse("/login", status_code=303)
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not read client documents")
    return p


@router.get("/documents", response_class=HTMLResponse)
def documents_page(request: Request, show: str = "", page: int = 1, ap_session: str | None = Cookie(default=None)):
    from . import mailbox

    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    show = show if show in dict(GROUPS) else ""
    with tenant_tx(p.tenant_id) as conn:
        roles = conn.execute("SELECT config->'roles' AS r FROM platform.tenants").fetchone()["r"]
        viewer = viewer_roles(conn, p)
        found = list_documents(conn, viewer, show, min(max(page, 1), 10_000))
        waiting = count_waiting(conn)
        may_add = bool(viewer & set(roles.get("ingest_documents") or []))
        by_mail = may_add and not demo_mode() and bool(mailbox.domain())
        held = mailbox.count_held(conn) if by_mail else 0
    readers = roles.get("read_document") or []
    return templates.TemplateResponse(request, "documents.html", {
        "who": _who(p), "nav": CLIENT_NAV, "active": "/documents", "waiting": waiting, "found": found, "show": show,
        "page": page, "groups": GROUPS, "states": STATES, "demo": demo_mode(), "readers": readers, "mine": viewer,
        "may_add": may_add, "by_mail": by_mail, "held": held})


@router.get("/mail", response_class=HTMLResponse)
def mail_page(request: Request, ap_session: str | None = Cookie(default=None)):
    """The client's own email address, and the mail that waits for a person (ADR 0028)."""
    from . import mailbox

    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    if demo_mode() or not mailbox.domain():
        raise HTTPException(404, "this site doesn't take email")
    with tenant_tx(p.tenant_id) as conn:
        roles = conn.execute("SELECT config->'roles' AS r FROM platform.tenants").fetchone()["r"]
        if not mailbox.may_decide(roles, viewer_roles(conn, p)):
            raise HTTPException(403, "your role may not add documents")
        found = {"box": mailbox.settings_of(conn, p.tenant_id), "held": mailbox.held(conn),
                 "held_count": mailbox.count_held(conn), "waiting": count_waiting(conn)}
        if not found["box"]["tag"]:  # a start for the list: the client's own people. Nothing is on until they save
            users = conn.execute("SELECT email FROM platform.users ORDER BY email").fetchall()
            found["box"]["senders"] = [u["email"] for u in users]
    return templates.TemplateResponse(request, "mail.html", {
        "who": _who(p), "nav": CLIENT_NAV, "active": "/documents", **found})


@router.post("/mail")
def change_mailbox(enabled: str = Form(""), who: str = Form("listed"), senders: str = Form(""),
                   new_address: str = Form(""), ap_session: str | None = Cookie(default=None)):
    from .mailbox import change

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    change(p, enabled=enabled == "yes", anyone=who == "anyone", senders=senders, new_address=new_address == "yes")
    return RedirectResponse("/mail", status_code=303)


@router.post("/mail/{held_id}")
def decide_mail(held_id: str, decision: str = Form(...), ap_session: str | None = Cookie(default=None)):
    from .mailbox import discard, let_in

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    if decision == "let_in":
        return RedirectResponse(f"/documents/{let_in(p, held_id)}", status_code=303)
    if decision != "discard":
        raise HTTPException(400, "decision must be let_in or discard")
    discard(p, held_id)
    return RedirectResponse("/mail", status_code=303)


@router.post("/documents")
async def add_document(request: Request, ap_session: str | None = Cookie(default=None)):
    from .ingest import upload

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    # Checked before the body is read, so nobody can fill the disk with a file this will refuse.
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or int(length) > MAX_FORM_BYTES:
        raise HTTPException(413, "the file is over 5 MB")
    async with request.form(max_files=1, max_fields=60) as form:
        title, body = str(form.get("title") or ""), str(form.get("body") or "")
        file, roles = form.get("file"), [str(r) for r in form.getlist("roles")]
        raw = await file.read() if getattr(file, "filename", "") else b""
        if raw:
            if body.strip():
                raise HTTPException(422, "choose a file or paste the text, not both")
            name, body = await run_in_threadpool(_read_file, file.filename, raw)
            title = title.strip() or name
    document = await run_in_threadpool(upload, p, title, body, roles)
    return RedirectResponse(f"/documents/{document}", status_code=303)


def _read_file(filename: str, raw: bytes) -> tuple[str, str]:
    """A title and the text of an uploaded file: PDF, Word, plain text, or a saved email."""
    from . import files
    from .ingest import MAX_BYTES, parse

    title = Path(filename.replace("\\", "/")).stem[:200]
    if files.looks_readable(filename, raw):
        try:
            got = files.read_files([(filename, raw)])[0] if len(raw) <= files.MAX_FILE_BYTES else None
        except files.Busy:
            raise HTTPException(503, "too many files are being read right now. Try again in a minute") from None
        if got is None:
            raise HTTPException(413, "the file is over 5 MB")
        if got.problem:
            raise HTTPException(415, f"we couldn't read the file: {got.problem}")
        return title, got.text
    if len(raw) > MAX_BYTES:
        raise HTTPException(413, "a text file or saved email may be up to 1 MB")

    if filename.lower().endswith(".eml"):
        m = parse("message/rfc822", raw)
        return m.title, m.body
    try:
        text = raw.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError
    except ValueError:
        raise HTTPException(415, "only PDF, Word (.docx), plain text and saved emails (.eml) can be read") from None
    return title, text


@router.get("/documents/{document_id}", response_class=HTMLResponse)
def document_page(document_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    with tenant_tx(p.tenant_id) as conn:
        roles = conn.execute("SELECT config->'roles' AS r FROM platform.tenants").fetchone()["r"]
        viewer = viewer_roles(conn, p)
        doc = find_document(conn, viewer, document_id)
        runs = runs_of(conn, viewer, doc["id"]) if doc else []
        waiting = count_waiting(conn)
    if doc is None:  # one you may not read, another client's and a missing one all look the same
        raise HTTPException(404, "document not found")
    may_run = may_start(doc) and bool(viewer & set(roles.get("ingest_documents") or []))
    return templates.TemplateResponse(request, "document.html", {
        "who": _who(p), "nav": CLIENT_NAV, "active": "/documents", "waiting": waiting, "d": doc, "runs": runs,
        "states": STATES, "may_run": may_run and not demo_mode()})


@router.post("/documents/{document_id}/run")
def run_document(document_id: str, ap_session: str | None = Cookie(default=None)):
    from .ingest import process_again

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _client_user(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    process_again(p, document_id)
    return RedirectResponse(f"/documents/{document_id}", status_code=303)


# ---------------------------------------------------------------------------- public demo

PERSONAS = {
    "admin": {"key": "admin", "name": "Admin", "tenant": "platform", "company": "Platform team",
              "title": "Platform admin", "blurb": "Every company side by side. Numbers only, never their data."},
    "dana": {"key": "dana", "name": "Dana", "tenant": "northwind-hvac", "company": "Northwind HVAC Supply",
             "title": "Operations manager", "blurb": "Can run intake and write to the CRM."},
    "priya": {"key": "priya", "name": "Priya", "tenant": "brightsmile-dental", "company": "BrightSmile Dental Group",
              "title": "Procurement lead", "blurb": "Sees procurement-only documents the office admin can't."},
    "alex": {"key": "alex", "name": "Alex", "tenant": "platform", "company": "Forward-deployed engineering",
             "title": "Forward-deployed engineer", "roles": ["fde"],
             "blurb": "Onboards clients: config health, go-live checklist, evals, building blocks."},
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
        """SELECT t.config, coalesce(json_agg(json_build_object('id', u.id, 'email', u.email, 'roles', u.roles)
                                                   ORDER BY u.id)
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
    from .adding import unfinished
    from .onboarding import client_status

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    with control_plane_tx() as conn:
        clients = [client_status(conn, cfg) for cfg in _assigned_configs(conn, p.user_id)]
        adding = unfinished(conn, p.user_id)
    for c in clients:
        c["ttfv"] = _duration(c["time_to_first_value_s"])
    return templates.TemplateResponse(request, "fde.html", {"who": _who(p), "nav": _staff_nav(p), "active": "/fde",
                                                          "clients": clients, "adding": adding})


@router.get("/fde/new-client", response_class=HTMLResponse)
def new_client_form(request: Request, again: int = 0, ap_session: str | None = Cookie(default=None)):
    from .adding import typed_before

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    with control_plane_tx() as conn:
        typed = typed_before(conn, again, p.user_id) if again else {}
    return _new_client_page(request, p, typed, [])


def _new_client_page(request: Request, p: Principal, typed: dict, problems: list[str]):
    return templates.TemplateResponse(request, "fde_new_client.html", {
        "who": _who(p), "nav": _staff_nav(p), "active": "/fde/new-client", "typed": typed, "problems": problems,
        "demo": demo_mode()}, status_code=422 if problems else 200)


@router.post("/fde/new-client", response_class=HTMLResponse)
def add_new_client(request: Request, name: str = Form(""), client_id: str = Form(""), managers: str = Form(""),
                   staff: str = Form(""), documents: str = Form(""), ap_session: str | None = Cookie(default=None)):
    from . import adding
    from .onboarding import Refused, new_client

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    typed = {"name": name, "client_id": client_id, "managers": managers, "staff": staff, "documents": documents}
    try:
        cfg = new_client(**typed, fde=p.user_id)
        done = adding.Adding(cfg, typed, by=p.user_id).wait(adding.PAGE_WAITS_SECONDS)
    except Refused as exc:
        return _new_client_page(request, p, typed, exc.problems)
    return RedirectResponse(f"/fde/clients/{cfg.id}" if done else "/fde", status_code=303)


@router.get("/fde/clients/{client_id}", response_class=HTMLResponse)
def fde_client(client_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    p = _fde(ap_session)
    return p if isinstance(p, RedirectResponse) else _fde_client_page(request, p, client_id, {}, [])


@router.post("/fde/clients/{client_id}/sign-in", response_class=HTMLResponse)
async def ask_for_sign_in(client_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    """Ask an admin to connect this client's identity provider. Nothing changes until they do (ADR 0026)."""
    from .connect import ask
    from .onboarding import Refused

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    async with request.form(max_files=0, max_fields=30) as form:
        typed = {k: str(v)[:500] for k, v in form.items()}
    try:
        await run_in_threadpool(lambda: ask(_assigned(p, client_id), typed.get("issuer", ""),
                                            typed.get("client_id", ""), typed, by=p.user_id))
    except Refused as exc:
        return await run_in_threadpool(_fde_client_page, request, p, client_id, typed, exc.problems)
    return RedirectResponse(f"/fde/clients/{client_id}#sign-in", status_code=303)


@router.post("/fde/clients/{client_id}/model", response_class=HTMLResponse)
def switch_to_claude(client_id: str, request: Request, ap_session: str | None = Cookie(default=None)):
    """Test this client on Claude, and switch it if it passes (ADR 0027). The form carries no choices."""
    from .onboarding import Refused
    from .switch_model import start

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only")
    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    try:
        start(_assigned(p, client_id), by=p.user_id)
    except Refused as exc:
        raise HTTPException(409, " ".join(exc.problems)) from exc
    return RedirectResponse(f"/fde/clients/{client_id}#model", status_code=303)


def _assigned(p: Principal, client_id: str):
    with control_plane_tx() as conn:
        cfg = next((c for c in _assigned_configs(conn, p.user_id) if c.id == client_id), None)
    if cfg is None:  # not assigned looks the same as not existing
        raise HTTPException(404, "client not found")
    return cfg


def _fde_client_page(request: Request, p: Principal, client_id: str, typed: dict, problems: list[str]):
    import yaml

    from . import client_files, connect, switch_model
    from .onboarding import client_status
    from .sso import callback_url

    cfg = _assigned(p, client_id)
    with control_plane_tx() as conn:
        status = client_status(conn, cfg)
        sign_in = connect.status(conn, client_id)
        model_test = switch_model.latest(conn, client_id)
        file = client_files.kept(conn, client_id)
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
        "who": _who(p), "nav": _staff_nav(p), "active": "/fde", "c": status, "evals": evals,
        "config_yaml": yaml.safe_dump(config, sort_keys=False, width=100), "sso": cfg.sso, "sign_in": sign_in,
        "role_sets": [(connect.field(r), " and ".join(r)) for r in connect.role_sets(cfg)], "typed": typed,
        "model": cfg.model, "offered": switch_model.offered(), "model_test": model_test, "file": file,
        "problems": problems, "demo": demo_mode(), "callback": callback_url(request)},
        status_code=422 if problems else 200)


@router.get("/fde/catalog", response_class=HTMLResponse)
def fde_catalog(request: Request, ap_session: str | None = Cookie(default=None)):
    from .config import TenantConfig
    from .registry import load_all

    p = _fde(ap_session)
    if isinstance(p, RedirectResponse):
        return p
    from .promotion import changed_since_review, effective_status, history, promoted

    with control_plane_tx() as conn:
        rows = conn.execute("SELECT config FROM platform.tenants "
                            "WHERE coalesce(config->>'kind', 'client') = 'client'").fetchall()
        promos, reviews = promoted(conn), history(conn)
    configs = [TenantConfig.model_validate({**r["config"], "users": []}) for r in rows]
    tools = []
    for name, t in sorted(load_all().items()):
        used = sorted(c.id for c in configs if any(name in a.tools for a in c.agents.values() if a.enabled))
        tools.append({"name": name, "description": t.description, "status": effective_status(name, t, promos),
                      "owner": t.owner, "writes": t.writes, "used_by": used, "promotion": promos.get(name),
                      "changed": changed_since_review(t, promos.get(name))})
    agents = {}
    for c in configs:
        for a, ac in c.agents.items():
            if ac.enabled:
                agents.setdefault(a, []).append(c.id)
    return templates.TemplateResponse(request, "fde_catalog.html",
                                      {"who": _who(p), "nav": _staff_nav(p), "active": "/fde/catalog", "tools": tools,
                                       "agents": agents, "reviews": reviews})
