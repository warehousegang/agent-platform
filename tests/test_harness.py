"""The coding-agent harness: AGENTS.md's rules, checked, and each guarantee broken on purpose (ADR 0017)."""

import subprocess
import tomllib

import pytest

from agentplatform.db import control_plane_tx
from harness import check, prove
from tests.conftest import ROOT

TESTS = '''"""Docs."""
import os

LIMIT = 3


def helper():
    return LIMIT


def test_a():
    assert helper() == 3


def test_b():
    assert os
'''
SCHEMA = """CREATE TABLE platform.t (id int);
ALTER TABLE platform.t FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON platform.t
  USING (tenant_id = platform.current_tenant());
"""
BASE = {
    "tests/test_x.py": TESTS, "tests/conftest.py": "X = 1\n", "db/schema.sql": SCHEMA,
    "evals/shared/01.yaml": "id: one\n", "tenants/a.yaml": "evals:\n  pass_bar: 0.9\n",
    "agentplatform/web.py": "from .db import control_plane_tx\n", "agentplatform/tools.py": "A = 1\n",
    "AGENTS.md": "rules\n", ".github/workflows/ci.yml": "on: push\n", "harness/check.py": "1\n",
    "harness/guarantees.toml": 'guarantees = ["g"]\n[[break]]\nname = "one"\n',
    "pyproject.toml": '[project]\nname = "x"\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
}


@pytest.fixture
def change(tmp_path):
    """Commit BASE, apply edits (path: new text, or None to delete), and return what the check finds."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.example", "-c", "commit.gpgsign=false",
                        *args], cwd=tmp_path, check=True, capture_output=True)

    def write(files):
        for path, text in files.items():
            target = tmp_path / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        git("add", "-A")
        git("commit", "-qm", "x", "--allow-empty")

    git("init", "-q", "-b", "main")
    write(BASE)
    git("checkout", "-qb", "work")

    def _change(**edits):
        git("reset", "-q", "--hard", "main")
        write(edits["files"])
        return [(f.rule, f.detail) for f in check.check("main", "work", str(tmp_path))]

    return _change


def test_adding_is_never_flagged(change):
    assert change(files={
        "tests/test_x.py": TESTS.replace("Docs.", "Better docs.").replace("import os\n", "import os\nimport re\n")
        + "\n\ndef test_c():\n    assert re  # a comment\n",
        "tests/test_new.py": "import pytest\n\n\n@pytest.mark.skip\ndef test_n():\n    assert True\n",
        "tests/conftest.py": BASE["tests/conftest.py"] + "\n\ndef make_thing():\n    return 1\n",
        "db/schema.sql": SCHEMA + SCHEMA.replace("platform.t", "platform.u")
        + "CREATE POLICY control_plane ON platform.u TO owner USING (true) WITH CHECK (true);\n"
          "GRANT SELECT, INSERT ON platform.u TO app_runtime;\nGRANT UPDATE (note) ON platform.u TO app_runtime;\n",
        "evals/shared/02.yaml": "id: two\n", "tenants/a.yaml": "evals:\n  pass_bar: 0.95\n",
        "agentplatform/web.py": BASE["agentplatform/web.py"] + "B = control_plane_tx\n",
        "harness/guarantees.toml": BASE["harness/guarantees.toml"] + '[[break]]\nname = "two"\n',
        "pyproject.toml": BASE["pyproject.toml"].replace('"x"', '"y"'),
    }) == []


@pytest.mark.parametrize("path, text, detail", [
    ("tests/test_x.py", TESTS.replace("== 3", ">= 0"), "test_a was edited"),
    ("tests/test_x.py", TESTS.replace("LIMIT = 3", "LIMIT = 4"), "LIMIT was edited"),
    ("tests/test_x.py", TESTS.split("def test_b")[0], "test_b was removed"),
    ("tests/test_x.py", TESTS + "\n\ndef test_a():\n    pass\n", "test_a is defined again"),
    ("tests/test_x.py", TESTS + "\n\nhelper = lambda: 3\n", "helper is defined again"),
    ("tests/test_x.py", TESTS + "\n\npytestmark = pytest.mark.skip\n", "adds a way to skip"),
    ("tests/test_x.py", TESTS + "\n\ndef test_a(:\n", "couldn't be read"),
    ("tests/test_x.py", None, "whole file was deleted"),
    ("tests/conftest.py", "X = 1\n\n\ndef pytest_collection_modifyitems(items):\n    items.clear()\n", "every test"),
    ("tests/conftest.py", "X = 1\n\n\n@pytest.fixture(autouse=True)\ndef quiet():\n    pass\n", "every test"),
    ("tests/sub/conftest.py", "collect_ignore = ['test_x.py']\n", "adds a way to skip"),
    ("pytest.ini", "[pytest]\n", "how tests or lint run"),
    ("pyproject.toml", BASE["pyproject.toml"].replace('["tests"]', '["tests/a"]'), "how tests or lint run"),
])
def test_weakening_tests_is_flagged(change, path, text, detail):
    found = change(files={path: text})
    assert any(rule == "tests" and detail in d for rule, d in found), found


@pytest.mark.parametrize("path, text, detail", [
    ("evals/shared/01.yaml", "id: other\n", "eval case was changed"),
    ("evals/shared/01.yaml", None, "eval case was changed or removed"),
    ("tenants/a.yaml", "evals:\n  pass_bar: 0.5\n", "from 0.9 to 0.5"),
])
def test_weakening_evals_is_flagged(change, path, text, detail):
    found = change(files={path: text})
    assert [r for r, _ in found] == ["evals"] and detail in found[0][1]


@pytest.mark.parametrize("sql, detail", [
    (SCHEMA.replace("ALTER TABLE platform.t FORCE ROW LEVEL SECURITY;\n", ""), "removes a protection"),
    (SCHEMA.replace("tenant_id = platform.current_tenant()", "true"), "allows every row"),
    (SCHEMA + "ALTER ROLE app_runtime BYPASSRLS;\n", "ignore row-level security"),
    (SCHEMA + "ALTER TABLE platform.t DISABLE ROW LEVEL SECURITY;\n", "turns a protection off"),
    (SCHEMA + "GRANT SELECT, DELETE ON platform.t TO app_runtime;\n", "delete rows"),
    (SCHEMA + "GRANT UPDATE ON platform.t TO app_runtime;\n", "rewrite any column"),
    (None, "deleted"),
])
def test_relaxing_the_database_is_flagged(change, sql, detail):
    found = change(files={"db/schema.sql": sql})
    assert any(rule == "database" and detail in d for rule, d in found), found


def test_new_use_of_the_owner_connection_is_flagged(change):
    found = change(files={"agentplatform/tools.py": "from .db import control_plane_tx\n"})
    assert [r for r, _ in found] == ["database"] and "sees every client" in found[0][1]


@pytest.mark.parametrize("path", ["AGENTS.md", ".github/workflows/ci.yml", "harness/check.py",
                                  "harness/guarantees.toml"])
def test_changing_the_rules_is_flagged(change, path):
    for text in ('guarantees = ["g"]\n', None):
        assert {r for r, _ in change(files={path: text})} == {"rules"}


def test_the_check_reads_code_but_never_runs_it(change, tmp_path):
    marker = tmp_path / "ran"
    change(files={"tests/test_x.py": TESTS + f"\nopen({str(marker)!r}, 'w')\n",
                  "tests/conftest.py": f"X = 1\nopen({str(marker)!r}, 'w')\n"})
    assert not marker.exists()
    source = (ROOT / "harness" / "check.py").read_text()
    assert "agentplatform" not in source.replace('"agentplatform/"', "") and "import yaml" not in source


def test_every_guarantee_has_a_break_that_matches_the_code():
    guarantees, breaks = prove.load()
    assert len(guarantees) == 10 and prove.problems(guarantees, breaks) == []


def test_a_stale_or_missing_break_is_reported(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\nx = 1\ny = 2\n")
    entry = {"guarantee": "g", "name": "n", "file": "a.py", "find": "y = 2", "replace": "y = 3", "test": "t"}
    assert prove.problems(["g"], [entry], tmp_path) == []
    for edit, said in (({"find": "gone"}, "appears 0 times"), ({"find": "x = 1"}, "appears 2 times"),
                       ({"file": "missing.py"}, "appears 0 times"), ({"replace": "y = 2"}, "doesn't change"),
                       ({"guarantee": "other"}, "isn't one of")):
        assert any(said in p for p in prove.problems(["g"], [entry | edit], tmp_path)), edit
    assert any("no way to break 'h'" in p for p in prove.problems(["g", "h"], [entry], tmp_path))


def test_only_a_failing_named_test_counts_as_proof(tmp_path):
    (tmp_path / "a.py").write_text("y = 2\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_y.py").write_text(
        "import pytest\nfrom a import y\n\n\ndef test_y():\n    assert y == 2\n\n\ndef test_blind():\n    pass\n\n\n"
        "@pytest.fixture\ndef broken():\n    assert y == 2\n\n\ndef test_setup(broken):\n    pass\n")
    entry = {"guarantee": "g", "name": "n", "file": "a.py", "find": "y = 2", "replace": "y = 3"}

    def result(test, **kw):
        return prove.prove(entry | {"test": f"tests/test_y.py::{test}"} | kw, tmp_path)

    assert result("test_y") is None
    assert "nothing noticed" in result("test_blind")
    assert "couldn't run" in result("test_missing") and "couldn't run" in result("test_setup")
    assert "couldn't run" in result("test_y", replace="y = (")  # broken code isn't a broken guarantee
    assert (tmp_path / "a.py").read_text() == "y = 2\n"  # the original is never touched


def test_every_client_table_has_forced_row_level_security():
    with control_plane_tx() as conn:
        tables = conn.execute(
            """SELECT relname, relrowsecurity AND relforcerowsecurity AS forced FROM pg_class
                WHERE relnamespace = 'platform'::regnamespace AND relkind = 'r'""").fetchall()
        role = conn.execute("SELECT rolsuper OR rolbypassrls AS free FROM pg_roles WHERE rolname = 'app_runtime'")
        assert not role.fetchone()["free"]
    assert len(tables) >= 12 and [t["relname"] for t in tables if not t["forced"]] == []


def test_ci_checks_a_pull_request_against_mains_rules():
    """The workflow comes from main, reads the pull request as data, and holds nothing worth stealing."""
    import yaml

    raw = yaml.safe_load((ROOT / ".github" / "workflows" / "rules.yml").read_text())
    assert raw[True] == "pull_request_target" and raw["permissions"] == {"contents": "read"}
    steps = raw["jobs"]["rules"]["steps"]
    checkout = next(s for s in steps if "checkout" in s.get("uses", ""))["with"]
    assert checkout["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkout["persist-credentials"] is False
    script = "\n".join(s.get("run", "") for s in steps)
    assert "harness/check.py" in script and "${{" not in script  # no pull request text inside a shell script
    assert "checkout" not in script and "pip" not in script and "secrets." not in str(raw)
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    assert "python harness/prove.py" in str(ci["jobs"]["guarantees"]["steps"])
    assert tomllib.loads((ROOT / "harness" / "guarantees.toml").read_text())["break"]
