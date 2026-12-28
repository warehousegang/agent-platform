"""The command line's side of managing clients on a running deployment (ADR 0034). The rules are on the server.

    agentplatform login https://switchyard.example.com
    agentplatform live list                    # your clients and what each still needs
    agentplatform live pull elm-heating        # fetch its settings into a file
    agentplatform live check elm-heating       # quick checks on the file
    agentplatform live test elm-heating        # run the client's tests on it, change nothing
    agentplatform live push elm-heating        # run the tests, and use it if they pass

Files go in ~/switchyard-clients unless --dir says otherwise: a client's settings don't belong in a public repo.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import yaml

from .terminal import challenge_for

LOGIN_WAITS_SECONDS = 300
ASK_AGAIN_SECONDS = 3.0
CLIENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")


class Stop(Exception):
    """Ends the command with a message for the engineer."""


def _login_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "agentplatform" / "login.json"


def _write(path: Path, text: str, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(path.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o644), "w") as f:
        f.write(text)
    new.replace(path)


# ---------------------------------------------------------------------------- signing in


def login(site: str, show=webbrowser.open) -> str:
    """Sign in through the browser. Returns who that is."""
    at = urlsplit(site if "://" in site else f"https://{site}")
    if not at.hostname or not (at.scheme == "https" or at.hostname in ("localhost", "127.0.0.1")):
        raise Stop("give the site's https address")
    site = f"{at.scheme}://{at.netloc}"
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(24)
    with _Listener(state) as here:
        page = f"{site}/terminal?" + urlencode(
            {"port": here.server_port, "challenge": challenge_for(verifier), "state": state})
        print(f"Opening your browser to sign in. If it doesn't open, go to:\n  {page}")
        show(page)
        code = here.wait()
    got = _answer(httpx.post(f"{site}/v1/terminal/token", json={"code": code, "verifier": verifier}, timeout=30))
    _write(_login_file(), json.dumps({"site": site} | got), private=True)
    return got["user"]


class _Listener(HTTPServer):
    """Waits on this computer for the browser to bring the code."""

    def __init__(self, state: str):
        self.state, self.code, self.timeout = state, None, 1.0
        super().__init__(("127.0.0.1", 0), _Page)

    def wait(self) -> str:
        until = time.monotonic() + LOGIN_WAITS_SECONDS
        while self.code is None:
            if time.monotonic() > until:
                raise Stop("nobody signed in within 5 minutes. Run it again when you're ready")
            self.handle_request()
        return self.code


class _Page(BaseHTTPRequestHandler):
    timeout = 5  # a connection that says nothing must not keep the real one out

    def do_GET(self) -> None:
        sent = parse_qs(urlsplit(self.path).query)
        ours = secrets.compare_digest((sent.get("state") or [""])[0].encode(), self.server.state.encode())
        if ours and sent.get("code"):
            self.server.code = sent["code"][0]
        text = b"You're signed in. Go back to your terminal." if self.server.code else b"Not found."
        self.send_response(200 if self.server.code else 404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text)

    def log_message(self, *args) -> None:
        """Say nothing: the address holds the code."""


# ---------------------------------------------------------------------------- talking to the site


def _answer(r: httpx.Response):
    if r.is_success:
        return r.json()
    try:
        why = r.json()["detail"]
    except (ValueError, KeyError, TypeError):
        why = f"the site answered {r.status_code}"
    raise Stop("\n".join(f"- {line}" for line in why) if isinstance(why, list) else str(why))


def _call(method: str, path: str, **kw):
    try:
        saved = json.loads(_login_file().read_text())
    except (OSError, ValueError):
        raise Stop("sign in first with: agentplatform login <the site's address>") from None
    if saved["expires_at"] <= time.time():
        raise Stop(f"your hour is up. Sign in again with: agentplatform login {saved['site']}")
    return _answer(httpx.request(method, f"{saved['site']}/v1/live{path}", timeout=60,
                                 headers={"Authorization": f"Bearer {saved['token']}"}, **kw))


def _file(folder: Path, client_id: str) -> Path:
    if not CLIENT_ID.fullmatch(client_id):
        raise Stop("that isn't a client ID, such as elm-heating")
    return folder / "tenants" / f"{client_id}.yaml"


def _notes(folder: Path) -> dict:
    """What was fetched when, so nothing gets overwritten: on the site, or in this folder."""
    path = folder / ".fetched.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def pull(folder: Path, client_id: str, force: bool = False) -> Path:
    path, notes = _file(folder, client_id), _notes(folder)
    if path.exists() and not force and _digest(path.read_text()) != notes.get(client_id, {}).get("file"):
        raise Stop(f"{path} has changes that aren't on the site. Push them, or use --force to throw them away")
    got = _call("GET", f"/clients/{client_id}")
    text = ("# Emails aren't shown. Someone new needs one: {id: ..., email: ..., roles: [...]}\n"
            + yaml.safe_dump(got["config"], sort_keys=False, width=100, allow_unicode=True))
    _write(path, text)
    notes[client_id] = {"version": got["version"], "file": _digest(text)}
    _write(folder / ".fetched.json", json.dumps(notes))
    return path


def _change(folder: Path, client_id: str) -> dict:
    path = _file(folder, client_id)
    if not path.exists():
        raise Stop(f"there's no {path}. Fetch it with: agentplatform live pull {client_id}")
    try:
        config = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise Stop(f"{path} isn't valid YAML: {str(exc).splitlines()[0]}") from None
    if not isinstance(config, dict):
        raise Stop(f"{path} has no settings in it")
    return {"config": json.loads(json.dumps(config, default=str)),
            "base": _notes(folder).get(client_id, {}).get("version", "")}


def check(folder: Path, client_id: str) -> dict:
    return _call("POST", f"/clients/{client_id}/check", json=_change(folder, client_id))


def send(folder: Path, client_id: str, save: bool) -> dict:
    """Start the tests and wait for how they end."""
    change = _call("POST", f"/clients/{client_id}/{'save' if save else 'test'}",
                   json=_change(folder, client_id))["change"]
    print("Running the client's tests there. On a real model this takes a few minutes.")
    while (got := _call("GET", f"/clients/{client_id}/changes/{change}"))["outcome"] == "running":
        time.sleep(ASK_AGAIN_SECONDS)
    if got["outcome"] == "saved":  # what's in the folder is now what the site has
        pull(folder, client_id, force=True)
    return got


# ---------------------------------------------------------------------------- the commands


def add_commands(sub) -> None:
    c = sub.add_parser("login", help="sign in to a running deployment, through the browser")
    c.add_argument("site", help="its address, such as https://switchyard.example.com")
    c.set_defaults(fn=lambda a: _say(lambda: print(f"  ok  signed in as {login(a.site)}, for one hour")))
    live = sub.add_parser("live", help="manage clients on the deployment you signed in to"
                          ).add_subparsers(dest="cmd", required=True)
    live.add_parser("list", help="your clients, and what each still needs").set_defaults(fn=lambda a: _say(_list))
    for name, fn, text in (("pull", _pull, "fetch a client's settings into a file"),
                           ("check", _check, "quick checks on the file"),
                           ("test", _send, "run the client's tests on the file, and change nothing"),
                           ("push", _send, "run the tests, and use the file if they pass")):
        c = live.add_parser(name, help=text)
        c.add_argument("id")
        c.add_argument("--dir", type=Path, default=Path.home() / "switchyard-clients", help="where the files are")
        if name == "pull":
            c.add_argument("--force", action="store_true", help="throw away changes in the file")
        c.set_defaults(fn=lambda a, fn=fn: _say(lambda: fn(a)))


def _say(do) -> int:
    try:
        return do() or 0
    except Stop as exc:
        print(exc, file=sys.stderr)
    except httpx.HTTPError as exc:
        print(f"couldn't reach the site: {type(exc).__name__}", file=sys.stderr)
    return 1


def _list() -> None:
    for c in _call("GET", "/clients"):
        print(f"{c['id']:28} {c['name']:28} {c['model']:40} "
              f"{'live' if c['live'] else 'still needs: ' + '; '.join(c['to_do'])}")


def _pull(args) -> None:
    print(f"  ok  {pull(args.dir, args.id, args.force)}")


def _check(args) -> int:
    got = check(args.dir, args.id)
    for level in ("errors", "warnings"):
        for line in got[level]:
            print(f"  {level[:-1]:7}  {line}")
    if got["errors"]:
        return 1
    print(f"  ok  {'changes: ' + ', '.join(got['changed']) if got['changed'] else 'the same as on the site'}")
    return 0


def _send(args) -> int:
    got = send(args.dir, args.id, args.cmd == "push")
    words = {"saved": f"passed, and {args.id} uses these settings now", "passed": "passed. Nothing was changed",
             "refused": "The tests didn't pass, so nothing was changed.", "failed": "That didn't work out."}
    good = got["outcome"] in ("saved", "passed")
    print(("  ok  " if good else "") + words[got["outcome"]])
    for reason in got["reasons"]:
        print(f"- {reason}")
    return 0 if good else 1
