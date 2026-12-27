"""The platform's own staff, and the identity provider they sign in through (ADR 0025).

``PLATFORM_STAFF`` holds it as JSON, because who runs a deployment is a fact about that deployment, not
about the code:

    {"sso": {"issuer": "https://example.okta.com", "client_id": "0oa..."},
     "people": [{"id": "alex", "email": "alex@example.com", "roles": ["fde"]}]}

The rules are the ones for clients (ADR 0010): only people listed here get in, with at most the roles
listed here, and the issuer decides that a token is for staff.
"""

from __future__ import annotations

import os
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from .config import SSOConfig

PLATFORM = "platform"


class StaffError(ValueError):
    """PLATFORM_STAFF can't be used. The message never repeats its values."""


class Person(BaseModel, extra="forbid"):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")  # what a client's team.fdes lists
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$")
    roles: list[Literal["fde", "platform_admin"]] = Field(min_length=1)


class Staff(BaseModel, extra="forbid"):
    sso: SSOConfig
    people: list[Person] = Field(min_length=1)

    @model_validator(mode="after")
    def everyone_once(self) -> Staff:
        for what in ({p.id for p in self.people}, {p.email.lower() for p in self.people}):
            if len(what) != len(self.people):
                raise ValueError("two people have the same id or email")
        return self

    def person(self, email: str) -> Person | None:
        return next((p for p in self.people if p.email.lower() == email.lower()), None)


def staff() -> Staff | None:
    """Who may sign in as staff, or None where that isn't set up."""
    raw = os.environ.get("PLATFORM_STAFF", "").strip()
    if not raw:
        return None
    try:
        return Staff.model_validate_json(raw)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'value'}: {e['msg']}" for e in exc.errors())
        raise StaffError(f"PLATFORM_STAFF isn't valid: {problems}") from None
