"""Runtime settings read from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

DEV_SIGNING_SECRET = "dev-only-signing-secret-change-me-in-prod"


def demo_mode() -> bool:
    """Public read-only demo: one-click sign-in, offline model only, capped runs, no API writes."""
    return os.environ.get("DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}


def secure_cookies(scheme: str) -> bool:
    """Whether a browser reaches this deployment over HTTPS, given the scheme of the request as it arrived here.

    A proxy can end HTTPS and pass the request on as http (CloudFront and a load balancer, ADR 0020), so
    the public address decides when it's set.
    """
    return scheme == "https" or os.environ.get("PLATFORM_PUBLIC_URL", "").lower().startswith("https://")


def visitor_address(headers: Mapping[str, str], peer: str | None) -> str:
    """The visitor's address, for the demo's per-visitor cap.

    Behind CloudFront, VISITOR_ADDRESS_HEADER names a header CloudFront sets itself, as ``address:port``.
    X-Forwarded-For won't do there: a visitor can put anything in it. If the named header is missing,
    those visitors share one cap.
    """
    name = os.environ.get("VISITOR_ADDRESS_HEADER", "")
    if name:
        return headers.get(name, "").rpartition(":")[0] or "unknown"
    return peer or "unknown"


def project_root() -> Path:
    """Where db/ and tenants/ live.

    AGENT_PLATFORM_ROOT if set (the Docker image sets /app), else the checkout this package sits
    in, else the working directory. Needed because a regular install puts the package in
    site-packages, away from the schema and tenant files.
    """
    if os.environ.get("AGENT_PLATFORM_ROOT"):
        return Path(os.environ["AGENT_PLATFORM_ROOT"])
    checkout = Path(__file__).resolve().parent.parent
    return checkout if (checkout / "db" / "schema.sql").exists() else Path.cwd()
