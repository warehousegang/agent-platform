"""A stand-in for a phone or laptop that holds passkeys, so sign-in is tested without a browser."""

import base64
import hashlib
import json
import secrets

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Device:
    """Answers like a real one. The attributes can be changed to answer wrongly."""

    def __init__(self, origin="http://testserver", site="testserver"):
        self.origin, self.site = origin, site
        self.key, self.id, self.count = ec.generate_private_key(ec.SECP256R1()), secrets.token_bytes(32), 0
        self.checked_person = True  # by fingerprint, face or PIN

    def _data(self, extra=b"", flags=0):
        self.count += 1
        flags |= 0x01 | (0x04 if self.checked_person else 0)
        return hashlib.sha256(self.site.encode()).digest() + bytes([flags]) + self.count.to_bytes(4) + extra

    def _client(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def _credential(self, **response):
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key",
                "response": {k: b64(v) for k, v in response.items()}}

    def create(self, options):
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32), -3: n.y.to_bytes(32)})
        data = self._data(bytes(16) + len(self.id).to_bytes(2) + self.id + cose, 0x40)
        return self._credential(clientDataJSON=self._client("webauthn.create", options["challenge"]),
                                attestationObject=cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}))

    def get(self, options):
        client, data = self._client("webauthn.get", options["challenge"]), self._data()
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._credential(clientDataJSON=client, authenticatorData=data, signature=signature)
