"""The FDE command line.

    agentplatform client new acme-corp --name "Acme Corp" --fde alex
    agentplatform client check acme-corp        # or --all
    agentplatform client sync acme-corp         # check, then push config to the control plane
    agentplatform client eval acme-corp -k 3    # run the eval suite for one client, without loading its config
    agentplatform tool new erp_lookup --owner alex [--writes]
    agentplatform tool promote erp_lookup --reviewer sam   # experimental -> stable, every check must pass
    agentplatform catalog                       # reusable building blocks and who uses them

On a running deployment, as the engineer you sign in as:

    agentplatform login https://switchyard.example.com
    agentplatform live list | pull <id> | check <id> | test <id> | push <id>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .settings import project_root

CLIENT_TEMPLATE = """\
# {name}: created with `agentplatform client new`. Every value below is a starting point.
id: {id}
name: {name}
model:
  provider: offline            # switch to anthropic (and name: claude-haiku-5-5) when ready
  name: intake-heuristic-v1
  usd_per_mtok_input: 0.10
  usd_per_mtok_output: 0.50
budgets:
  max_steps: 10
  max_tokens_per_run: 30000    # tested starting point for a real model
  max_cost_usd_per_run: 0.05
  max_wall_seconds: 30
value:
  minutes_saved_per_document: 10   # agree this with the client; it drives the value scoreboard
  minutes_per_review: 5            # used when a reviewer gives no time, or a flagged run is still waiting
  baseline_source: "placeholder, not yet agreed with the client"   # shown on the scoreboard; say how you got these
roles:
  ingest_documents: [ops_lead]
  search_documents: [ops_lead, staff]
  read_document: [ops_lead, staff]
  get_entity: [ops_lead, staff]
  crm_upsert_contact: [ops_lead]
  review_runs: [ops_lead]          # may approve or reject flagged runs
agents:
  document_intake:
    enabled: true
    tools: [search_documents, read_document, crm_upsert_contact]
    instructions_extra: "Describe what this client's documents are and what to save."
  context_lookup:                  # read-only: answers questions from the context graph
    enabled: true
    tools: [get_entity]
entity_types:                      # what the platform links together, and who may see each kind
  company:
    description: A company named in a document.
    acl_roles: [ops_lead, staff]
  contact:
    description: A person saved from a document.
    acl_roles: [ops_lead]
    attributes: [email]
  document:
    description: The document a contact came from. Never wider than the document's own readers.
    acl_roles: [ops_lead, staff]
    attributes: [document_id]
evals:
  pass_bar: 0.9
  users: {{writer: ops-lead, reader: staff-member}}
team:
  fdes: [{fde}]
users:
  - {{id: ops-lead, email: ops-lead@{id}.example, roles: [ops_lead, staff]}}   # can review staff's runs
  - {{id: staff-member, email: staff@{id}.example, roles: [staff]}}
"""

SCENARIO_TEMPLATE = """\
# A client-specific scenario. Replace the document with a real (redacted) example from this client.
id: {id}-smoke
description: One typical document; the contact is saved with the exact email.
mode: model
user: writer
task: application form
documents:
  - title: Application form - Example Co
    body: |
      Application form
      Company: Example Co
      Contact: Sam Example
      Email: sam@example.com
expect:
  status: [completed]
  contacts: [sam@example.com]
"""

TOOL_TEMPLATE = '''"""{title}: {description}

Scaffolded by `agentplatform tool new`. Status starts as experimental; the platform team promotes
it to stable once it has proven itself at a client. The contract harness tests it automatically
(tests/test_tool_contracts.py): schema rules, and an attack with another tenant's document id.
"""

from __future__ import annotations

from pydantic import BaseModel

from ..identity import RunCredential
from ..registry import Tool{validation_import}, register


class {cls}Args(BaseModel, extra="forbid"):
    # Never add tenant or user fields: they come from the run credential.
    document_id: str

{validator}
def {name}(cred: RunCredential, conn, args: {cls}Args) -> dict:
    # `conn` is already bound to one tenant with row-level security. Use it for every query;
    # never open another connection here.
    row = conn.execute(
        "SELECT id::text, title FROM platform.documents WHERE id::text = %s AND acl_roles && %s",
        (args.document_id, list(cred.roles))).fetchone()
    return {{"status": "ok", "item": row}} if row else {{"status": "not_found"}}


register(Tool(
    "{name}",
    "{description}",
    {cls}Args,
    {name},{write_kw}
    owner="{owner}",
    status="experimental",
    contract_args=lambda ctx: {{"document_id": ctx.other_tenant_document_id}},
))
'''

VALIDATOR_TEMPLATE = '''

def validate_{name}(cred: RunCredential, conn, args: {cls}Args) -> None:
    # Deterministic write gate: check the proposed write against data this user can read.
    row = conn.execute("SELECT 1 FROM platform.documents WHERE id::text = %s AND acl_roles && %s",
                       (args.document_id, list(cred.roles))).fetchone()
    if row is None:
        raise ValidationFailed("source document is not readable by this user")

'''


def _ok(msg: str) -> None:
    print(f"  ok  {msg}")


def _print_findings(cid: str, findings) -> bool:
    errors = [f for f in findings if f.level == "error"]
    if not findings:
        _ok(f"{cid}: config passes all checks")
    for f in findings:
        print(f"  {'ERROR' if f.level == 'error' else 'warn '}  {cid}: {f.message}\n         fix: {f.fix}")
    return not errors


def client_new(args) -> int:
    root = project_root()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", args.id):
        print("client id must be lowercase letters, digits and dashes, e.g. acme-corp", file=sys.stderr)
        return 1
    path = root / "tenants" / f"{args.id}.yaml"
    if path.exists():
        print(f"{path} already exists", file=sys.stderr)
        return 1
    path.write_text(CLIENT_TEMPLATE.format(id=args.id, name=args.name or args.id, fde=args.fde))
    scen = root / "evals" / "tenants" / args.id
    scen.mkdir(parents=True, exist_ok=True)
    (scen / "01-smoke.yaml").write_text(SCENARIO_TEMPLATE.format(id=args.id))
    _ok(f"created {path.relative_to(root)}")
    _ok(f"created {(scen / '01-smoke.yaml').relative_to(root)}")
    print(f"\nNext:\n  1. edit roles, users and value in {path.relative_to(root)}"
          f"\n  2. agentplatform client check {args.id}\n  3. agentplatform client sync {args.id}"
          f"\n  4. agentplatform client eval {args.id}")
    return 0


def _client_files(args) -> list[Path]:
    tdir = project_root() / "tenants"
    if args.all:
        return sorted(tdir.glob("*.yaml"))
    path = tdir / f"{args.id}.yaml"
    if not path.exists():
        print(f"no client config at {path}", file=sys.stderr)
        sys.exit(1)
    return [path]


def client_check(args) -> int:
    from .onboarding import check_file

    ok = True
    for path in _client_files(args):
        _, findings = check_file(path, project_root() / "evals" / "tenants")
        ok &= _print_findings(path.stem, findings)
    return 0 if ok else 1


def client_sync(args) -> int:
    from .config import sync_tenants
    from .db import apply_schema
    from .onboarding import check_file

    configs = []
    for path in _client_files(args):
        cfg, findings = check_file(path, project_root() / "evals" / "tenants")
        if not _print_findings(path.stem, findings):
            print("Not syncing: fix the errors above first.", file=sys.stderr)
            return 1
        configs.append(cfg)
    apply_schema()
    changed = sync_tenants(configs)
    _ok(f"synced {len(configs)} client(s); config changed for: {', '.join(changed) or 'none'}")
    return 0


def client_eval(args) -> int:
    from .evals import main as evals_main

    argv = ["--tenant", args.id, "-k", str(args.k), "--gate"]
    if args.model:
        argv += ["--model", args.model]
    return evals_main(argv)


def tool_new(args) -> int:
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,40}", args.name):
        print("tool name must be snake_case, e.g. erp_lookup", file=sys.stderr)
        return 1
    root = project_root()
    path = root / "agentplatform" / "connectors" / f"{args.name}.py"
    if path.exists():
        print(f"{path} already exists", file=sys.stderr)
        return 1
    cls = "".join(p.title() for p in args.name.split("_"))
    validator = VALIDATOR_TEMPLATE.format(name=args.name, cls=cls) if args.writes else "\n"
    path.write_text(TOOL_TEMPLATE.format(
        name=args.name, cls=cls, owner=args.owner, title=args.name.replace("_", " ").capitalize(),
        description=args.description or f"TODO: describe {args.name} for the model.",
        validation_import=", ValidationFailed" if args.writes else "",
        validator=validator,
        write_kw=f"\n    writes=True,\n    validator=validate_{args.name}," if args.writes else ""))
    _ok(f"created {path.relative_to(root)} (experimental, owner {args.owner}); it loads automatically")
    print("\nNext:\n  1. replace the example query with the real connector call"
          "\n  2. pytest tests/test_tool_contracts.py   # runs the contract tests on your tool"
          f"\n  3. add '{args.name}' to an agent's tools and a role in a client's YAML, then client check")
    return 0


def tool_promote(args) -> int:
    from .db import apply_schema
    from .promotion import promote
    from .registry import load_all

    if args.name not in load_all():
        print(f"no tool named '{args.name}'", file=sys.stderr)
        return 1
    apply_schema()
    ok, checks = promote(args.name, args.reviewer)
    for c in checks:
        print(f"  {'ok  ' if c.passed else 'FAIL'}  {c.label}: {c.detail}")
    if ok:
        _ok(f"{args.name} promoted to stable by {args.reviewer}; recorded in platform.tool_promotions")
        return 0
    print(f"\nNot promoted: fix the checks marked FAIL. {'This review was recorded.' if len(checks) > 1 else ''}",
          file=sys.stderr)
    return 1


def _promotions() -> dict:
    """Promotion records, when a control-plane database is configured; offline, the catalog shows code status."""
    import os

    if not os.environ.get("OWNER_DATABASE_URL"):
        return {}
    from .db import control_plane_tx
    from .promotion import promoted

    try:
        with control_plane_tx() as conn:
            return promoted(conn)
    except Exception:  # noqa: BLE001  (no table yet, or database down: fall back to code status)
        return {}


def catalog(args) -> int:
    from .config import load_tenant_dir
    from .promotion import effective_status
    from .registry import load_all

    clients = load_tenant_dir(project_root() / "tenants")
    promos = _promotions()
    print(f"{'tool':24} {'status':13} {'owner':10} {'writes':7} {'promoted':22} used by")
    for name, t in sorted(load_all().items()):
        users = [c.id for c in clients if any(name in a.tools for a in c.agents.values() if a.enabled)]
        p = promos.get(name)
        by = f"{p['reviewer']} {p['created_at']:%Y-%m-%d}" if p else "-"
        print(f"{name:24} {effective_status(name, t, promos):13} {t.owner:10} {'yes' if t.writes else 'no':7} "
              f"{by:22} {len(users)}: {', '.join(users) or '-'}")
    agents = sorted({a for c in clients for a in c.agents})
    for a in agents:
        users = [c.id for c in clients if a in c.agents and c.agents[a].enabled]
        print(f"\nagent {a}: used by {len(users)} client(s), never forked: {', '.join(users)}")
    return 0


def baseline_timed(args) -> int:
    import uvicorn

    from . import baseline

    try:
        session = baseline.person_session() if args.cmd == "person" else baseline.review_session()
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not session.items:
        print("The agent flagged nothing, so there's nothing to review.")
        return 0
    print(f"Open http://127.0.0.1:{args.port} . Stop with Ctrl+C; your progress is kept.")
    uvicorn.run(baseline.timed_app(session), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def baseline_agent(args) -> int:
    from . import baseline
    from .db import apply_schema
    from .models import AnthropicModel, OfflineIntakeModel

    apply_schema()
    path = baseline.run_batch(lambda: AnthropicModel(args.model) if args.model else OfflineIntakeModel(), print)
    print(f"Saved {path.name}. Next: agentplatform baseline review")
    return 0


def baseline_report(args) -> int:
    from . import baseline

    result = baseline.compare()
    if result is None:
        print("Not finished: it needs a person run, an agent run and a review, all on the current batch.")
        return 1
    print(json.dumps(result, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentplatform", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="group", required=True)

    client = sub.add_parser("client", help="onboard and manage a client").add_subparsers(dest="cmd", required=True)
    c = client.add_parser("new", help="scaffold a client config and a starter eval")
    c.add_argument("id")
    c.add_argument("--name")
    c.add_argument("--fde", required=True, help="your FDE id; you'll be assigned to the client")
    c.set_defaults(fn=client_new)
    for name, fn in (("check", client_check), ("sync", client_sync)):
        c = client.add_parser(name)
        g = c.add_mutually_exclusive_group(required=True)
        g.add_argument("id", nargs="?")
        g.add_argument("--all", action="store_true")
        c.set_defaults(fn=fn)
    c = client.add_parser("eval", help="run the eval suite for one client, with the release gate")
    c.add_argument("id")
    c.add_argument("-k", type=int, default=3)
    c.add_argument("--model")
    c.set_defaults(fn=client_eval)

    tool = sub.add_parser("tool", help="extend the platform").add_subparsers(dest="cmd", required=True)
    t = tool.add_parser("new", help="scaffold a connector with contract tests")
    t.add_argument("name")
    t.add_argument("--owner", required=True)
    t.add_argument("--description")
    t.add_argument("--writes", action="store_true", help="the tool changes data (adds a validator)")
    t.set_defaults(fn=tool_new)
    t = tool.add_parser("promote", help="review a connector and move it from experimental to stable")
    t.add_argument("name")
    t.add_argument("--reviewer", required=True, help="your id; must not be the tool's owner")
    t.set_defaults(fn=tool_promote)

    sub.add_parser("catalog", help="reusable building blocks and which clients use them").set_defaults(fn=catalog)

    from . import live

    live.add_commands(sub)

    base = sub.add_parser("baseline", help="time a person and the agent on the same invented documents"
                          ).add_subparsers(dest="cmd", required=True)
    for name, text in (("person", "process the batch by hand on a timed page"),
                       ("review", "review what the agent flagged on a timed page")):
        b = base.add_parser(name, help=text)
        b.add_argument("--port", type=int, default=8765)
        b.set_defaults(fn=baseline_timed)
    b = base.add_parser("agent", help="run the agent on the batch")
    b.add_argument("--model", help="a Claude model; without it, the offline stand-in runs and is labeled so")
    b.set_defaults(fn=baseline_agent)
    base.add_parser("report", help="compare both sides").set_defaults(fn=baseline_report)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

