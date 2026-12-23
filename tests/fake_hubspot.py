"""A local fake of HubSpot's CRM v3 contacts API, for tests only. No network leaves the machine.

It mirrors the request and response shapes in HubSpot's public API docs as we know them:

* POST  /crm/v3/objects/contacts/search  {"filterGroups": [{"filters": [{"propertyName": "email",
  "operator": "EQ", "value": ...}]}], ...}  -> 200 {"total": n, "results": [{"id", "properties", ...}]}
* POST  /crm/v3/objects/contacts {"properties": {...}} -> 201 {"id", "properties", "createdAt", ...}
  or 409 {"status": "error", "message": "Contact already exists. Existing ID: N", "category": "CONFLICT"}
  or 400 {"category": "VALIDATION_ERROR", ... INVALID_EMAIL} for an address HubSpot won't accept. The
  live check on 2026-12-23 showed that this includes the reserved .example domain, which the fake
  used to accept, so test contacts that reach HubSpot use example.com
* PATCH /crm/v3/objects/contacts/{id} {"properties": {...}} -> 200, or 404 OBJECT_NOT_FOUND
* A missing or unknown Bearer token -> 401 {"category": "INVALID_AUTHENTICATION"}

Each token is its own portal, so tests can show that one client's writes never land in another's.
Knobs: ``search_lag`` (search can't see new contacts yet, like HubSpot's index), ``fail_next``
(status codes to return for the next requests) and ``hang_create`` (a create that times out).
The shapes the connector relies on were checked against a real developer test account on 2026-12-23;
rate limits, 5xx errors and timeouts have only been seen here, on the fake.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeHubSpot:
    def __init__(self, tokens: list[str]):
        self.portals: dict[str, dict[str, dict]] = {t: {} for t in tokens}  # token -> id -> contact
        self.requests: list[dict] = []  # method, path, auth header, body
        self.search_lag = False
        self.hang_create = 0.0
        self.fail_next: list[int] = []
        self._next_id = 1001
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep test output quiet
                pass

            def _reply(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                auth = self.headers.get("Authorization", "")
                fake.requests.append({"method": method, "path": self.path, "auth": auth, "body": body})
                code, out = fake.handle(method, self.path, auth, body)
                self._reply(code, out)

            def do_POST(self):
                self._handle("POST")

            def do_PATCH(self):
                self._handle("PATCH")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakeHubSpot:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()

    def emails(self, token: str) -> set[str]:
        return {c["properties"]["email"] for c in self.portals[token].values()}

    @staticmethod
    def _err(code: int, category: str, message: str) -> tuple[int, dict]:
        return code, {"status": "error", "message": message, "correlationId": "fake", "category": category}

    def handle(self, method: str, path: str, auth: str, body: dict) -> tuple[int, dict]:
        if self.fail_next:
            code = self.fail_next.pop(0)
            return self._err(code, "RATE_LIMITS" if code == 429 else "INTERNAL_ERROR", "injected failure")
        token = auth.removeprefix("Bearer ")
        if not auth.startswith("Bearer ") or token not in self.portals:
            return self._err(401, "INVALID_AUTHENTICATION", "Authentication credentials not found.")
        portal = self.portals[token]
        now = datetime.now(UTC).isoformat()
        with self._lock:
            if method == "POST" and path == "/crm/v3/objects/contacts/search":
                f = body["filterGroups"][0]["filters"][0]
                assert f["propertyName"] == "email" and f["operator"] == "EQ"
                hits = [] if self.search_lag else [
                    c for c in portal.values() if c["properties"]["email"] == f["value"].lower()]
                return 200, {"total": len(hits), "results": hits[: body.get("limit", 10)]}
            if method == "POST" and path == "/crm/v3/objects/contacts":
                if self.hang_create:
                    time.sleep(self.hang_create)
                props = body["properties"]
                if props["email"].lower().endswith(".example"):
                    why = f"Email address {props['email']} is invalid"
                    detail = json.dumps([{"isValid": False, "message": why, "error": "INVALID_EMAIL",
                                          "name": "email", "details": []}], separators=(",", ":"))
                    code, err = self._err(400, "VALIDATION_ERROR", f"Property values were not valid: {detail}")
                    return code, {**err, "errors": [{"message": why, "code": "INVALID_EMAIL",
                                                     "context": {"propertyName": ["email"]}}]}
                for c in portal.values():
                    if c["properties"]["email"] == props["email"].lower():
                        return self._err(409, "CONFLICT", f"Contact already exists. Existing ID: {c['id']}")
                cid = str(self._next_id)
                self._next_id += 1
                portal[cid] = {"id": cid, "properties": {**props, "email": props["email"].lower()},
                               "createdAt": now, "updatedAt": now, "archived": False}
                return 201, portal[cid]
            if method == "PATCH" and path.startswith("/crm/v3/objects/contacts/"):
                cid = path.rsplit("/", 1)[1]
                if cid not in portal:
                    return self._err(404, "OBJECT_NOT_FOUND", "resource not found")
                portal[cid]["properties"].update(body["properties"])
                portal[cid]["updatedAt"] = now
                return 200, portal[cid]
        return self._err(404, "NOT_FOUND", f"no route {method} {path}")
