"""Mint a dev user token for the pages and API.

    python -m agentplatform.tokens dana northwind-hvac
    python -m agentplatform.tokens --admin

Roles come from the control plane (the tenant's YAML), so a token can't grant more than the
user has. Dev only: production users sign in through their company's identity provider.
"""

from __future__ import annotations

import argparse
import sys

from .db import control_plane_tx
from .identity import issue_user_token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("user", nargs="?")
    parser.add_argument("tenant", nargs="?")
    parser.add_argument("--admin", action="store_true", help="a platform-admin token (scoreboard only)")
    args = parser.parse_args(argv)

    if args.admin:
        print(issue_user_token("platform-admin", "platform", ["platform_admin"]))
        return 0
    if not (args.user and args.tenant):
        parser.error("give a user and a tenant, or --admin")
    with control_plane_tx() as conn:
        row = conn.execute("SELECT roles FROM platform.users WHERE tenant_id = %s AND id = %s",
                           (args.tenant, args.user)).fetchone()
    if row is None:
        print(f"no user '{args.user}' in tenant '{args.tenant}' (run the demo or sync tenants first)", file=sys.stderr)
        return 1
    print(issue_user_token(args.user, args.tenant, row["roles"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
