"""Runtime settings read from the environment."""

from __future__ import annotations

import os
from pathlib import Path

DEV_SIGNING_SECRET = "dev-only-signing-secret-change-me-in-prod"


def demo_mode() -> bool:
    """Public read-only demo: one-click sign-in, offline model only, capped runs, no API writes."""
    return os.environ.get("DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}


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
