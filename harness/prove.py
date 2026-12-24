"""Prove each guarantee by breaking it on purpose (ADR 0017).

    python harness/prove.py                 # every entry in guarantees.toml
    python harness/prove.py --only NAME

Each entry names one line of protection, what to replace it with, and the test that must notice. The
replacement is made in a scratch copy of the repo and only that test is run. If it still passes, nothing
is guarding that line. An entry that no longer matches the code, or whose test can't run, also fails.

Needs a Postgres it may create scratch databases in, found through PGHOST and friends, as pytest does.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", "venv", "build",
                              "*.egg-info", ".env")
TIMEOUT = 300


def load(path: Path = ROOT / "harness" / "guarantees.toml") -> tuple[list[str], list[dict]]:
    raw = tomllib.loads(path.read_text())
    return raw["guarantees"], raw["break"]


def problems(guarantees: list[str], breaks: list[dict], root: Path = ROOT) -> list[str]:
    """What's wrong with the list itself, before running anything."""
    out = [f"no way to break '{g}' is recorded" for g in guarantees if g not in {b["guarantee"] for b in breaks}]
    names = [b["name"] for b in breaks]
    out += [f"the name '{n}' is used twice" for n in sorted({n for n in names if names.count(n) > 1})]
    for b in breaks:
        if b["guarantee"] not in guarantees:
            out.append(f"{b['name']}: '{b['guarantee']}' isn't one of the guarantees")
        target = root / b["file"]
        n = target.read_text().count(b["find"]) if target.is_file() else 0
        if n != 1:
            out.append(f"{b['name']}: its line appears {n} times in {b['file']}, expected once")
        if b["find"] == b["replace"]:
            out.append(f"{b['name']}: it doesn't change anything")
    return out


def run_tests(src: Path, tests: list[str], mode: str, db: str) -> tuple[int, str]:
    env = os.environ | {"PYTHONPATH": str(src), "AGENTPLATFORM_TEST_DB": db, "TOOL_EXECUTION": mode,
                        "AGENTPLATFORM_PROMOTE_DB": f"{db}_p", "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", *tests],
                           cwd=src, env=env, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    return r.returncode, r.stdout + r.stderr


def drop(db: str) -> None:
    import psycopg

    conninfo = {"host": os.environ.get("PGHOST", "localhost"), "user": os.environ.get("PGUSER", "postgres")}
    with psycopg.connect(dbname="postgres", autocommit=True, **conninfo) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')


def verdict(code: int, output: str, test: str) -> str | None:
    """None if the named test failed, which is what should happen. Otherwise, what went wrong."""
    if code == 0:
        return f"nothing noticed: {test} still passes"
    if code == 1 and re.search(rf"^FAILED {re.escape(test)}(\[| |$)", output, re.M):
        return None
    last = next((x for x in reversed(output.splitlines()) if x.strip()), "no output")
    return f"{test} couldn't run: {last[:200]}"


def prove(b: dict, root: Path = ROOT) -> str | None:
    with tempfile.TemporaryDirectory(prefix="prove-") as tmp:
        src = Path(tmp) / "src"
        shutil.copytree(root, src, ignore=SKIP)
        target = src / b["file"]
        target.write_text(target.read_text().replace(b["find"], b["replace"]))
        db = "prove_" + re.sub(r"\W", "_", b["name"])[:50]
        try:
            code, output = run_tests(src, [b["test"]], b.get("mode", "inprocess"), db)
        finally:
            drop(db)
        return verdict(code, output, b["test"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Break each guarantee on purpose and require a test to notice")
    ap.add_argument("--only", help="run one entry, by name")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args(argv)
    guarantees, breaks = load()
    if bad := problems(guarantees, breaks):
        print("The list needs fixing first:\n" + "\n".join(f"- {p}" for p in bad))
        return 1
    if args.only:
        breaks = [b for b in breaks if b["name"] == args.only]
        if not breaks:
            print(f"no entry is called '{args.only}'")
            return 1

    # First, unbroken: a test that already fails would look like it noticed.
    for mode in sorted({b.get("mode", "inprocess") for b in breaks}):
        tests = sorted({b["test"] for b in breaks if b.get("mode", "inprocess") == mode})
        code, output = run_tests(ROOT, tests, mode, "prove_unbroken")
        drop("prove_unbroken")
        if code:
            print(f"These tests must pass before anything is broken ({mode}):\n{output[-3000:]}")
            return 1

    failed = 0
    with ThreadPoolExecutor(args.jobs) as pool:
        for b, wrong in zip(breaks, pool.map(prove, breaks), strict=True):
            failed += wrong is not None
            print(f"{'NOT PROVEN' if wrong else 'proven':10}  {b['guarantee']:22}  {b['name']}"
                  + (f"\n            {wrong}" if wrong else ""), flush=True)
    print(f"\n{len(breaks) - failed} of {len(breaks)} proven.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
