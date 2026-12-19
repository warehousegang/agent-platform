"""An in-process fake OpenID Connect provider, so SSO is tested with no real identity provider.

It serves a discovery document, a JWKS and a token endpoint over HTTP on 127.0.0.1, signs ID
tokens with its own RSA (or EC) key, checks client credentials, the redirect URI and the PKCE
verifier, and makes every code single use. ``authorize`` stands in for the user signing in at
the IdP's own page. Tests can bend the next ID token (``next_id_token``) to play a broken or
hostile provider.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeIdP:
    def __init__(self, client_id: str = "switchyard", client_secret: str = "fake-idp-secret", alg: str = "RS256"):
        self.client_id, self.client_secret, self.alg = client_id, client_secret, alg
        self.kid = uuid.uuid4().hex[:8]
        if alg == "ES256":
            self.key = ec.generate_private_key(ec.SECP256R1())
            jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(self.key.public_key()))
        else:
            self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        self.jwk = {**jwk, "kid": self.kid, "use": "sig", "alg": alg}
        self.codes: dict[str, dict] = {}
        self.pkce_checked = 0
        self.next_id_token: Callable[[dict], str] | None = None  # claims -> token, once
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        # a unique path per instance, so a reused port can never look like the same issuer
        self.issuer = f"http://127.0.0.1:{self.server.server_port}/{uuid.uuid4().hex[:8]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # ------------------------------------------------------------------ tokens

    def mint(self, claims: dict, alg: str | None = None, key=None, kid: str | None = None) -> str:
        return jwt.encode(claims, key or self.key, algorithm=alg or self.alg, headers={"kid": kid or self.kid})

    def claims_for(self, request_nonce: str, **overrides) -> dict:
        now = int(time.time())
        base = {"iss": self.issuer, "aud": self.client_id, "sub": f"idp-{uuid.uuid4().hex[:6]}",
                "email": "dana@northwind.example", "email_verified": True, "groups": ["ops-team"],
                "nonce": request_nonce, "iat": now, "exp": now + 300}
        return {**base, **overrides}

    def authorize(self, login_location: str, **claims) -> tuple[str, str]:
        """Play the user signing in at the IdP. Returns (code, state) to send to the callback."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(login_location).query))
        assert q["response_type"] == "code" and q["client_id"] == self.client_id
        assert q["code_challenge_method"] == "S256" and q["state"] and q["nonce"]
        code = secrets.token_urlsafe(16)
        self.codes[code] = {"redirect_uri": q["redirect_uri"], "challenge": q["code_challenge"],
                            "claims": self.claims_for(q["nonce"], **claims)}
        return code, q["state"]

    # ------------------------------------------------------------------ HTTP

    def _token_response(self, form: dict, auth: str) -> tuple[int, dict]:
        expected = "Basic " + base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        if auth != expected:
            return 401, {"error": "invalid_client"}
        grant = self.codes.pop(form.get("code", ""), None)  # single use
        if grant is None or form.get("grant_type") != "authorization_code":
            return 400, {"error": "invalid_grant"}
        if form.get("redirect_uri") != grant["redirect_uri"]:
            return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
        verifier = form.get("code_verifier", "")
        if b64url(hashlib.sha256(verifier.encode()).digest()) != grant["challenge"]:
            return 400, {"error": "invalid_grant", "error_description": "PKCE verifier mismatch"}
        self.pkce_checked += 1
        make, self.next_id_token = self.next_id_token or self.mint, None
        return 200, {"access_token": "opaque", "token_type": "Bearer", "id_token": make(grant["claims"])}

    def _handler(self):
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/.well-known/openid-configuration"):
                    self._send(200, {"issuer": idp.issuer, "authorization_endpoint": f"{idp.issuer}/authorize",
                                     "token_endpoint": f"{idp.issuer}/token", "jwks_uri": f"{idp.issuer}/jwks",
                                     "id_token_signing_alg_values_supported": [idp.alg]})
                elif self.path.endswith("/jwks"):
                    self._send(200, {"keys": [idp.jwk]})
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self):
                if not self.path.endswith("/token"):
                    return self._send(404, {"error": "not_found"})
                length = int(self.headers.get("Content-Length", 0))
                form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
                self._send(*idp._token_response(form, self.headers.get("Authorization", "")))

        return Handler
