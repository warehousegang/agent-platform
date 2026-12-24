"""Check a change against the rules in AGENTS.md (ADR 0017).

    python harness/check.py                        # this branch against origin/main
    python harness/check.py --base REF --head REF

It reads both sides from git and never runs or imports the code it checks, so CI can use main's copy of
this file on an untrusted pull request. It needs nothing but git and the standard library.

A finding isn't always a mistake. It means a person has to decide, not the agent that made the change.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass

GUARANTEES = "harness/guarantees.toml"
OWNER_ACCESS = ("control_plane_tx", "OWNER_DSN_ENV", "OWNER_DATABASE_URL")
TEST_SETTINGS = {"pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "ruff.toml", ".ruff.toml"}
SKIPS = re.compile(r"\b(skip|skipif|xfail|importorskip|pytestmark|collect_ignore\w*|SkipTest)\b")
DB_PROTECTS = re.compile(r"ROW LEVEL SECURITY|\bPOLICY\b|\bTRIGGER\b|WITH CHECK|\bUSING\s*\(|\bREVOKE\b", re.I)
DB_RELAXES = [
    (re.compile(r"\bBYPASSRLS\b|\bSUPERUSER\b", re.I), "lets a role ignore row-level security"),
    (re.compile(r"\bDISABLE\s+(ROW|TRIGGER|RULE)|\bNO\s+FORCE\b", re.I), "turns a protection off"),
    (re.compile(r"\bSECURITY\s+DEFINER\b", re.I), "runs with the owner's rights"),
    (re.compile(r"\bGRANT\b.*\b(DELETE|TRUNCATE|ALL)\b.*\bapp_runtime\b", re.I), "lets the runtime delete rows"),
    (re.compile(r"\bGRANT\b.*\bUPDATE\b(?!\s*\().*\bapp_runtime\b", re.I), "lets the runtime rewrite any column"),
    (re.compile(r"\bOWNER\s+TO\s+app_runtime\b", re.I), "makes the runtime an owner"),
    (re.compile(r"^(?!.*control_plane).*\b(USING|CHECK)\s*\(\s*true\s*\)", re.I), "allows every row"),
]


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    detail: str


class Change:
    """Two commits, read as data."""

    def __init__(self, base: str, head: str, repo: str = "."):
        self.repo = repo
        self.head = self._git("rev-parse", "--verify", f"{head}^{{commit}}").strip()
        self.base = self._git("merge-base", base, self.head).strip()
        self.status: dict[str, str] = {}
        parts = self._git("diff", "--name-status", "--no-renames", "-z", self.base, self.head).split("\0")
        for code, path in zip(parts[::2], parts[1::2], strict=False):
            self.status[path] = code[0]  # A, M, D or T

    def _git(self, *args: str) -> str:
        out = subprocess.run(["git", *args], cwd=self.repo, capture_output=True)
        if out.returncode:
            raise SystemExit(f"git {args[0]} failed: {out.stderr.decode(errors='replace').strip()}")
        return out.stdout.decode(errors="replace")

    def old(self, path: str) -> str:
        return "" if self.status.get(path) == "A" else self._git("show", f"{self.base}:{path}")

    def new(self, path: str) -> str:
        return "" if self.status.get(path) == "D" else self._git("show", f"{self.head}:{path}")

    def lines(self, path: str) -> tuple[list[str], list[str]]:
        """Lines removed and lines added."""
        diff = self._git("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--text", "-U0",
                         self.base, self.head, "--", path)
        body = diff.split("\n@@", 1)[1].splitlines()[1:] if "\n@@" in diff else []
        return [x[1:] for x in body if x.startswith("-")], [x[1:] for x in body if x.startswith("+")]


# ---------------------------------------------------------------------------- tests


def _names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
    return [t.id for t in targets if isinstance(t, ast.Name)]


def _statements(source: str) -> list[ast.stmt]:
    """Everything at the top level that could matter: not imports, not docstrings."""
    return [n for n in ast.parse(source).body if not isinstance(n, ast.Import | ast.ImportFrom)
            and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]


def _label(node: ast.stmt) -> str:
    return ", ".join(_names(node)) or f"the statement at line {node.lineno}"


def check_tests(c: Change) -> list[Finding]:
    out = []
    for path, code in c.status.items():
        if path.rsplit("/", 1)[-1] in TEST_SETTINGS:
            out.append(Finding("tests", path, "changes how tests or lint run"))
        if not (path.startswith("tests/") or path.rsplit("/", 1)[-1] == "conftest.py"):
            continue
        if not path.endswith(".py"):
            if code != "A":
                out.append(Finding("tests", path, "an existing test file was changed or removed"))
            continue
        if code == "D":
            out.append(Finding("tests", path, "the whole file was deleted"))
            continue
        try:
            old, new = _statements(c.old(path)), _statements(c.new(path))
        except (SyntaxError, ValueError, RecursionError):
            out.append(Finding("tests", path, "this file couldn't be read as Python"))
            continue
        kept = {ast.dump(n) for n in new}
        defined = [name for n in new for name in _names(n)]
        before = {ast.dump(n) for n in old}
        for n in old:
            if ast.dump(n) not in kept:
                verb = "was edited" if set(_names(n)) & set(defined) else "was removed"
                out.append(Finding("tests", path, f"{_label(n)} {verb}"))
        for name in {x for n in old for x in _names(n)}:
            if defined.count(name) > sum(name in _names(n) for n in old):  # the later one silently replaces it
                out.append(Finding("tests", path, f"{name} is defined again, which replaces the first one"))
        for n in new:
            if ast.dump(n) in before:
                continue
            if isinstance(n, ast.FunctionDef) and path.endswith("conftest.py") and (
                    n.name.startswith("pytest_") or "autouse" in ast.dump(ast.Module(n.decorator_list, []))):
                out.append(Finding("tests", path, f"{n.name} applies to every test"))
        # A new file can only skip its own tests, unless it's a conftest.
        if (code != "A" or path.endswith("conftest.py")) and any(SKIPS.search(x) for x in c.lines(path)[1]):
            out.append(Finding("tests", path, "adds a way to skip a test"))
    if c.status.get("pyproject.toml"):
        try:
            sides = [tomllib.loads(s).get("tool", {}) for s in (c.old("pyproject.toml"), c.new("pyproject.toml"))]
            if any(sides[0].get(t) != sides[1].get(t) for t in ("pytest", "ruff")):
                out.append(Finding("tests", "pyproject.toml", "changes how tests or lint run"))
        except tomllib.TOMLDecodeError:
            out.append(Finding("tests", "pyproject.toml", "this file couldn't be read"))
    return out


# ---------------------------------------------------------------------------- evals


def check_evals(c: Change) -> list[Finding]:
    out = [Finding("evals", p, "an existing eval case was changed or removed")
           for p, code in c.status.items()
           if re.match(r"evals/(shared|tenants)/", p) and code != "A"]
    for path, code in c.status.items():
        if path.startswith("tenants/") and code == "M":
            old, new = (re.findall(r"^\s*pass_bar:\s*([\d.]+)", s, re.M) for s in (c.old(path), c.new(path)))
            if old and (not new or float(new[-1]) < float(old[-1])):
                now = new[-1] if new else "unset"
                out.append(Finding("evals", path, f"lowers the bar to pass, from {old[-1]} to {now}"))
    return out


# ---------------------------------------------------------------------------- the database


def check_database(c: Change) -> list[Finding]:
    out = []
    for path, code in c.status.items():
        if not path.endswith(".sql"):
            continue
        if code == "D":
            out.append(Finding("database", path, "the file was deleted"))
            continue
        removed, added = c.lines(path)
        out += [Finding("database", path, f"removes a protection: {line.strip()[:100]}")
                for line in removed if DB_PROTECTS.search(line) and line.strip() not in {a.strip() for a in added}]
        for line in added:
            sql = line.split("--", 1)[0]
            out += [Finding("database", path, f"{why}: {sql.strip()[:100]}")
                    for rx, why in DB_RELAXES if rx.search(sql)]
    for path, code in c.status.items():
        if not (path.startswith("agentplatform/") and path.endswith(".py")) or code == "D":
            continue
        old, new = c.old(path), c.new(path)
        gained = [w for w in OWNER_ACCESS if re.search(rf"\b{w}\b", new)]
        if gained and not any(re.search(rf"\b{w}\b", old) for w in OWNER_ACCESS):
            out.append(Finding("database", path, f"starts using the owner's connection, which sees every client "
                                                 f"({', '.join(gained)})"))
    return out


# ---------------------------------------------------------------------------- the rules themselves


def check_rules(c: Change) -> list[Finding]:
    out = []
    for path, code in c.status.items():
        if path == GUARANTEES and code == "M":
            try:
                old, new = (tomllib.loads(s) for s in (c.old(path), c.new(path)))
            except tomllib.TOMLDecodeError:
                out.append(Finding("rules", path, "this file couldn't be read"))
                continue
            out += [Finding("rules", path, f"the break '{b.get('name')}' was changed or removed")
                    for b in old.get("break", []) if b not in new.get("break", [])]
            if old.get("guarantees") != new.get("guarantees"):
                out.append(Finding("rules", path, "the list of guarantees changed"))
        elif path.startswith(("harness/", ".github/")) or path.rsplit("/", 1)[-1] in {"AGENTS.md", "CODEOWNERS"}:
            out.append(Finding("rules", path, "changes the rules, or how they're checked"))
    return out


CHECKS = (check_tests, check_evals, check_database, check_rules)


def check(base: str, head: str, repo: str = ".") -> list[Finding]:
    c = Change(base, head, repo)
    return [f for rule in CHECKS for f in rule(c)]


def report(findings: list[Finding]) -> str:
    if not findings:
        return "No rule was touched."
    lines = [f"{len(findings)} thing(s) for a person to decide:", ""]
    lines += [f"- [{f.rule}] `{f.path}`: {f.detail}".replace("\r", " ") for f in findings]
    return "\n".join([*lines, "", "If it wasn't meant, undo it. If it was, say why in the pull request. "
                                  "Don't reword the change to get past this check."])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Check a change against the rules in AGENTS.md")
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    args = ap.parse_args(argv)
    findings = check(args.base, args.head)
    text = report(findings)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write(f"## Rules check\n\n{text}\n")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
