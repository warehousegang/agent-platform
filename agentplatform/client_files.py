"""Clients whose settings are kept in a private GitHub repo (ADR 0035).

A pull request there runs the client's tests here and changes nothing. A merge runs them again and uses the file. The
job proves which repo and branch it's for with a token GitHub signs for that job, so no password is stored there.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from .db import control_plane_tx
from .settings import demo_mode

GITHUB = "https://token.actions.githubusercontent.com"
REPO = re.compile(r"[A-Za-z0-9-]+@([0-9]+)/[A-Za-z0-9._-]+@([0-9]+)")  # owner@123/name@456

router = APIRouter(prefix="/v1/files")
log = logging.getLogger(__name__)
_keys: jwt.PyJWKClient | None = None
_lock = threading.Lock()


@dataclass(frozen=True)
class Job:
    """One run of the repo's workflow."""

    actor: str
    commit: str
    run_number: int
    from_main: bool

    @property
    def by(self) -> str:
        return f"github:{self.actor}"


def _signing_key(token: str):
    global _keys
    with _lock:
        _keys = _keys or jwt.PyJWKClient(f"{GITHUB}/.well-known/jwks", cache_keys=True, lifespan=300, timeout=10)
    return _keys.get_signing_key_from_jwt(token).key


def job(authorization: str = Header(default="")) -> Job:
    """Which job is calling. The repo and its owner are matched by number: a name can be given up and taken over."""
    repo = REPO.fullmatch(os.environ.get("PLATFORM_CLIENT_FILES", "").strip())
    here = os.environ.get("PLATFORM_PUBLIC_URL", "").rstrip("/")
    if demo_mode() or not repo or not here:
        raise HTTPException(404, "this site doesn't take clients from GitHub")
    scheme, _, token = authorization.partition(" ")
    try:
        claims = jwt.decode(token, _signing_key(token), algorithms=["RS256"], audience=here, issuer=GITHUB,
                            options={"require": ["exp", "iat", "aud", "iss"]})
        ours = (str(claims["repository_owner_id"]), str(claims["repository_id"])) == repo.groups()
        event = claims["event_name"]
        if scheme.lower() != "bearer" or not ours or event not in ("push", "pull_request"):
            raise KeyError("repository")
        return Job(str(claims["actor"])[:100], str(claims["sha"])[:64], int(claims["run_number"]),
                   event == "push" and claims["ref"] == "refs/heads/main")
    except jwt.PyJWKClientConnectionError as exc:
        raise HTTPException(503, "GitHub's keys can't be fetched right now") from exc
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        log.warning("a job from GitHub was refused: %s", type(exc).__name__)
        raise HTTPException(401, "this job isn't from the repo this site takes clients from") from exc


def main_only(j: Job = Depends(job)) -> Job:
    if not j.from_main:
        raise HTTPException(403, "only the main branch can change a client")
    return j


def digest(config: dict, tests: list[dict]) -> str:
    return hashlib.sha256(json.dumps([config, tests], sort_keys=True).encode()).hexdigest()


def kept(conn, tenant_id: str) -> dict | None:
    """The file this client belongs to, or None when it's managed on the site."""
    return conn.execute("""SELECT digest, tests, commit, run_number, saved_at FROM platform.client_files
                            WHERE tenant_id = %s""", (tenant_id,)).fetchone()


def own_tests(tenant_id: str) -> list[dict]:
    with control_plane_tx() as conn:
        row = kept(conn, tenant_id)
    return row["tests"] if row else []


def keep(conn, tenant_id: str, tests: list[dict], file: dict) -> None:
    conn.execute(
        """INSERT INTO platform.client_files (tenant_id, digest, tests, commit, run_number)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (tenant_id) DO UPDATE SET digest = excluded.digest, tests = excluded.tests,
             commit = excluded.commit, run_number = excluded.run_number, saved_at = now()""",
        (tenant_id, file["digest"], json.dumps(tests), file["commit"], file["run_number"]))


class File(BaseModel, extra="forbid"):
    config: dict
    tests: list[dict] = Field(default=[], max_length=50)


@router.get("")
def here_now(j: Job = Depends(job)) -> dict[str, str]:
    """What the site has from the repo, so a job sends only what's different."""
    with control_plane_tx() as conn:
        rows = conn.execute("SELECT tenant_id, digest FROM platform.client_files").fetchall()
    return {r["tenant_id"]: r["digest"] for r in rows}


@router.post("/{client_id}/test", status_code=202)
def test(client_id: str, body: File, j: Job = Depends(job)) -> dict:
    return {"change": _start(j, client_id, body, save=False)}


@router.post("/{client_id}/save", status_code=202)
def save(client_id: str, body: File, j: Job = Depends(main_only)) -> dict:
    return {"change": _start(j, client_id, body, save=True)}


@router.get("/{client_id}/changes/{change_id}")
def result(client_id: str, change_id: int, j: Job = Depends(job)) -> dict:
    from .live_clients import outcome

    return outcome(client_id, change_id, from_github=True)


@router.post("/{client_id}/hand-back")
def hand_back(client_id: str, j: Job = Depends(main_only)) -> dict:
    """Its file is gone, so the site manages it again. Its settings stay as they are."""
    from .connect import _lock as one_at_a_time
    from .switch_model import _log

    with control_plane_tx() as conn:
        one_at_a_time(conn, client_id)
        if (row := kept(conn, client_id)) is None:
            raise HTTPException(404, "client not found")
        _not_older(row, j.run_number)
        conn.execute("DELETE FROM platform.client_files WHERE tenant_id = %s", (client_id,))
        _log(conn, client_id, j.by, "config_handed_back", {"commit": j.commit})
    return {"status": "handed back"}


def _not_older(row: dict | None, run_number: int) -> None:
    if row and run_number < row["run_number"]:
        raise HTTPException(409, "a newer change is in use already. Merge a new pull request instead of an old job")


def _start(j: Job, client_id: str, body: File, save: bool) -> int:
    from .live_clients import read, start

    with control_plane_tx() as conn:
        now, row = read(conn, client_id), kept(conn, client_id)
    if now is None:
        raise HTTPException(404, "the site has no client with this ID. Add it there first, then fetch its file")
    if save:
        _not_older(row, j.run_number)
    file = {"digest": digest(body.config, body.tests), "commit": j.commit, "run_number": j.run_number}
    return start(now, body.config, j.by, save, body.tests, file, first=row is None)
