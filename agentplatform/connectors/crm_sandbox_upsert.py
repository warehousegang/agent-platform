"""CRM sandbox upsert: create or update a contact in the client's HubSpot CRM from a source document.

Scaffolded by `agentplatform tool new crm_sandbox_upsert --writes`. Status starts as experimental;
the platform team promotes it with `agentplatform tool promote` once it has proven itself at a
client. The contract harness tests it automatically (tests/test_tool_contracts.py).

README
------
What it does. Upserts one contact into HubSpot through the CRM v3 contacts API, keyed by email:
search by email first (POST /crm/v3/objects/contacts/search), then update the match
(PATCH /crm/v3/objects/contacts/{id}) or create one (POST /crm/v3/objects/contacts). A 409
"Contact already exists. Existing ID: N" from a create (HubSpot's search index lags a few seconds)
becomes an update of N, so a rerun never makes a duplicate. The saved contact is also recorded in
platform.crm_contacts with its HubSpot id, so evals and the value scoreboard work as before.

The write gate. The model only proposes. Before any request leaves the platform, the same
deterministic validator as the mock CRM runs: the email must be well formed and appear in a
source document this user may read. A hallucinated or cross-tenant value is never sent.

Credentials. Each client's private-app token lives in the host's secret store (a Railway variable)
and is named in that client's YAML, never written in the repo:

    connectors:
      crm_sandbox_upsert:
        secret: HUBSPOT_TOKEN_LAKESHORE           # the client's portal
        eval_secret: HUBSPOT_TOKEN_LAKESHORE_EVAL  # a HubSpot developer test account

The name must start with HUBSPOT_TOKEN_, so a config can't point the connector at a platform
secret such as PLATFORM_SIGNING_SECRET. The token is read from the environment at call time and
never logged, audited or returned. A missing or unnamed secret is a clean tool error and sends the
run to review; it never crashes the run. Eval sandboxes use eval_secret only: with none set, an eval
run refuses to write rather than put test contacts in the client's real CRM.

Network behavior. Timeouts of 5s to connect and 10s overall. Reads (search) and updates (PATCH,
idempotent) are retried once on a connection error or 5xx. Creates (POST) are never retried: if a
create times out the outcome is unknown, the run goes to review, and a rerun is safe because it
searches by email first. Set HUBSPOT_API_BASE only to point at a local fake in tests.

Time from scaffold to passing contract tests and evals: see the README ("A real CRM connector").
Owner: alex. Verified against a real HubSpot developer test account on 2026-12-23; the README says
what that covered.
"""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

import httpx

from ..identity import RunCredential
from ..registry import Tool, register
from .mock_crm import UpsertContactArgs, validate_contact

NAME = "crm_sandbox_upsert"
SECRET_PREFIX = "HUBSPOT_TOKEN_"
DEFAULT_BASE = "https://api.hubapi.com"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
EXISTING_ID_RE = re.compile(r"Existing ID:\s*(\d+)")


class CrmSandboxUpsertArgs(UpsertContactArgs, extra="forbid"):
    """Same arguments as the mock CRM, so agents and evals work unchanged. No identity fields."""


class ConnectorError(Exception):
    """A clean, reportable failure. The message never contains the token."""


def _base_url() -> str:
    base = os.environ.get("HUBSPOT_API_BASE", DEFAULT_BASE).rstrip("/")
    u = urlparse(base)
    if u.scheme != "https" and u.hostname not in {"127.0.0.1", "localhost"}:
        raise ConnectorError("HUBSPOT_API_BASE must be https (plain http only for a local fake)")
    return base


def _secret_name(conn) -> str:
    """The secret's *name*, from this tenant's config. RLS means only our own tenant row is visible."""
    row = conn.execute(
        """SELECT coalesce(config->>'kind', 'client') AS kind, config->'connectors'->%s AS c
             FROM platform.tenants WHERE id = platform.current_tenant()""", (NAME,)).fetchone()
    settings = (row or {}).get("c") or {}
    if row and row["kind"] == "eval":
        name = settings.get("eval_secret")
        if not name:
            raise ConnectorError("eval runs never write to the client's real CRM; set "
                                 f"connectors.{NAME}.eval_secret to a test account's token name")
    else:
        name = settings.get("secret")
        if not name:
            raise ConnectorError(f"connector not configured: set connectors.{NAME}.secret in the client's YAML")
    if not name.startswith(SECRET_PREFIX):
        raise ConnectorError(f"secret name '{name}' must start with {SECRET_PREFIX}")
    return name


def _properties(args: UpsertContactArgs) -> dict:
    first, _, last = args.name.strip().partition(" ")
    props = {"email": args.email.lower(), "firstname": first, "lastname": last}
    if args.company:
        props["company"] = args.company
    return props


def _error(resp: httpx.Response) -> ConnectorError:
    try:
        body = resp.json()
        detail = f"{body.get('category', '')}: {body.get('message', '')}".strip(": ")
    except ValueError:
        detail = ""
    hint = {401: "token rejected; check the secret's value", 403: "token lacks the crm.objects.contacts scopes",
            429: "HubSpot rate limit; try again later"}.get(resp.status_code, "")
    return ConnectorError(f"HubSpot returned {resp.status_code} {detail[:200]} {hint}".strip())


def _send(client: httpx.Client, method: str, path: str, body: dict, retry: bool) -> httpx.Response:
    attempts = 2 if retry else 1
    for i in range(attempts):
        try:
            resp = client.request(method, path, json=body)
        except httpx.TransportError as exc:
            if i + 1 < attempts:
                continue
            raise ConnectorError(f"could not reach HubSpot ({type(exc).__name__})") from None
        if resp.status_code >= 500 and i + 1 < attempts:
            continue
        return resp
    raise AssertionError("unreachable")


def upsert_in_hubspot(token: str, args: UpsertContactArgs) -> tuple[str, str]:
    """Returns (status, hubspot id). Idempotent by email. Raises ConnectorError."""
    props = _properties(args)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    with httpx.Client(base_url=_base_url(), headers=headers, timeout=TIMEOUT, follow_redirects=False) as client:
        found = _send(client, "POST", "/crm/v3/objects/contacts/search", {
            "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": props["email"]}]}],
            "properties": ["email"], "limit": 1}, retry=True)
        if found.status_code != 200:
            raise _error(found)
        results = found.json().get("results") or []
        existing = results[0]["id"] if results else None
        status = "updated"
        if existing is None:
            try:
                created = _send(client, "POST", "/crm/v3/objects/contacts", {"properties": props}, retry=False)
            except ConnectorError as exc:
                raise ConnectorError(f"{exc}; the create may or may not have happened. A rerun is safe: "
                                     "it searches by email first") from None
            if created.status_code == 201:
                return "created", str(created.json()["id"])
            match = EXISTING_ID_RE.search(created.text) if created.status_code == 409 else None
            if not match:
                raise _error(created)
            existing = match.group(1)  # created a moment ago and not yet in the search index
        updated = _send(client, "PATCH", f"/crm/v3/objects/contacts/{existing}", {"properties": props}, retry=True)
        if updated.status_code != 200:
            raise _error(updated)
        return status, str(existing)


def crm_sandbox_upsert(cred: RunCredential, conn, args: CrmSandboxUpsertArgs) -> dict:
    # The validator has already run (Tool.run). `conn` is bound to one tenant with RLS.
    token = ""
    try:
        secret = _secret_name(conn)
        token = os.environ.get(secret, "").strip()
        if not token:
            raise ConnectorError(f"secret {secret} is not set on this host; add it to the host's secret store")
        status, hubspot_id = upsert_in_hubspot(token, args)
    except ConnectorError as exc:
        reason = str(exc).replace(token, "[redacted]") if token else str(exc)
        return {"status": "error", "reason": reason, "needs_review": True}
    row = conn.execute(
        """INSERT INTO platform.crm_contacts
                  (name, company, email, source_document_id, created_by, external_system, external_id)
           VALUES (%s, %s, %s, %s::uuid, %s, 'hubspot', %s)
           ON CONFLICT (tenant_id, email) DO UPDATE
             SET name = EXCLUDED.name, company = EXCLUDED.company,
                 external_system = EXCLUDED.external_system, external_id = EXCLUDED.external_id
           RETURNING id::text""",
        (args.name.strip(), args.company, args.email.lower(), args.source_document_id, cred.user_id, hubspot_id),
    ).fetchone()
    return {"status": status, "contact_id": row["id"], "system": "hubspot", "external_id": hubspot_id}


register(Tool(
    NAME,
    "Create or update a contact in the client's HubSpot CRM from a source document. "
    "Copy the name and email exactly as written in the document.",
    CrmSandboxUpsertArgs,
    crm_sandbox_upsert,
    writes=True,
    validator=validate_contact,
    owner="alex",
    status="experimental",
    secret_prefix=SECRET_PREFIX,
    egress=lambda: [_base_url()],
    env=("HUBSPOT_API_BASE",),
    contract_args=lambda ctx: {"name": "Canary Person", "email": "canary@other.example",
                               "source_document_id": ctx.other_tenant_document_id},
))
