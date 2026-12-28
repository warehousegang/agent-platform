"""HTTP API for the data plane, plus the platform-admin scoreboard."""

from __future__ import annotations

from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .db import control_plane_tx, tenant_tx
from .identity import AuthError, Principal, verify_user_token
from .models import build_model
from .replay import ReplayError, replay_run
from .runtime import AgentNotAllowed, load_tenant_config, run_agent
from .scoreboard import scoreboard
from .trails import load_trail

app = FastAPI(title="Agent platform", version="0.1.0")


def _mount_pages() -> None:
    from pathlib import Path

    from fastapi.exception_handlers import http_exception_handler
    from fastapi.staticfiles import StaticFiles
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from .client_files import router as files_router
    from .ingest import router as ingest_router
    from .live_clients import router as live_router
    from .mailbox import router as mail_router
    from .passkeys import router as passkey_router
    from .settings import demo_mode
    from .sso import router as sso_router
    from .terminal import router as terminal_router
    from .web import router, sign_in_ways, templates

    app.include_router(router)
    app.include_router(sso_router)
    app.include_router(passkey_router)
    app.include_router(ingest_router)
    app.include_router(mail_router)
    app.include_router(terminal_router)
    app.include_router(live_router)
    app.include_router(files_router)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    @app.exception_handler(StarletteHTTPException)
    async def page_errors(request, exc):
        # JSON for the API, a readable page for browsers
        if request.url.path.startswith("/v1/") or "text/html" not in request.headers.get("accept", ""):
            return await http_exception_handler(request, exc)
        detail = str(exc.detail)
        detail = detail[:1].upper() + detail[1:] + "."
        if request.url.path.startswith("/sso/") and not demo_mode():  # back where they can try again
            return templates.TemplateResponse(request, "login.html", {"who": None, "error": detail, **sign_in_ways()},
                                              status_code=exc.status_code)
        titles = {403: "Not allowed", 404: "Not found", 429: "Slow down"}
        return templates.TemplateResponse(
            request, "error.html",
            {"who": None, "status": exc.status_code, "title": titles.get(exc.status_code, "Something went wrong"),
             "detail": detail},
            status_code=exc.status_code)


_mount_pages()


def principal(authorization: str = Header(...)) -> Principal:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "bearer token required")
    try:
        return verify_user_token(token)
    except AuthError as exc:
        raise HTTPException(401, str(exc)) from exc


def tenant_principal(p: Principal = Depends(principal)) -> Principal:
    from .settings import demo_mode

    if demo_mode():
        raise HTTPException(403, "the public demo is read-only; use the demo pages")
    if p.is_platform_staff:
        raise HTTPException(403, "platform staff do not act inside tenants")
    return p


class DocumentIn(BaseModel, extra="forbid"):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=50_000)
    acl_roles: list[str] = Field(min_length=1)


class RunIn(BaseModel, extra="forbid"):
    agent: str
    task: str = Field(min_length=1, max_length=500)
    document_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=50)  # limit the run to these


@app.post("/v1/documents", status_code=201)
def add_document(doc: DocumentIn, p: Principal = Depends(tenant_principal)) -> dict:
    cfg = load_tenant_config(p.tenant_id)
    if not p.roles & set(cfg.roles.get("ingest_documents", [])):
        raise HTTPException(403, "role may not ingest documents")
    with tenant_tx(p.tenant_id) as conn:
        known = {r for roles in cfg.roles.values() for r in roles}
        known |= {r for u in conn.execute("SELECT roles FROM platform.users") for r in u["roles"]}
        if unknown := sorted(set(doc.acl_roles) - known):
            raise HTTPException(422, f"acl_roles has roles this company doesn't use: {', '.join(unknown)[:200]}")
        row = conn.execute(
            "INSERT INTO platform.documents (title, body, acl_roles) VALUES (%s, %s, %s) RETURNING id::text",
            (doc.title, doc.body, doc.acl_roles)).fetchone()
    return {"id": row["id"]}


@app.post("/v1/runs")
def create_run(body: RunIn, p: Principal = Depends(tenant_principal)) -> dict:
    try:
        model = build_model(load_tenant_config(p.tenant_id).model)
        result = run_agent(p, body.agent, body.task, model,
                           frozenset(map(str, body.document_ids)) if body.document_ids else None)
    except AgentNotAllowed as exc:
        raise HTTPException(403, str(exc)) from exc
    return result.__dict__


@app.get("/v1/runs/{run_id}/audit")
def run_audit(run_id: str, p: Principal = Depends(tenant_principal)) -> list[dict]:
    with tenant_tx(p.tenant_id) as conn:
        trail = load_trail(conn, p, run_id)
    if trail is None:  # another tenant's run looks exactly like a missing one
        raise HTTPException(404, "run not found")
    return trail[1]


@app.get("/v1/runs/{run_id}/replay")
def run_replay(run_id: str, p: Principal = Depends(tenant_principal)) -> dict:
    """Replay the run from its log under its own rules and today's. Nothing is called or changed."""
    with tenant_tx(p.tenant_id) as conn:
        try:
            return replay_run(conn, p, run_id)
        except ReplayError as exc:
            raise HTTPException(exc.status, str(exc)) from None


@app.get("/v1/scoreboard")
def tenant_scoreboard(p: Principal = Depends(tenant_principal)) -> list[dict]:
    with tenant_tx(p.tenant_id) as conn:
        return scoreboard(conn)


@app.get("/v1/admin/scoreboard")
def admin_scoreboard(p: Principal = Depends(principal)) -> list[dict]:
    if not p.is_platform_admin:
        raise HTTPException(403, "platform admin only")
    with control_plane_tx() as conn:
        return scoreboard(conn)
