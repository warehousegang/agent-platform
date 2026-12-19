"""A regular (non-editable) install must contain every subpackage and template.

The Railway image does a regular install; a missing subpackage would crash the live demo.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_wheel_contains_every_subpackage_and_template(tmp_path):
    # Build from a clean copy: a stale build/ folder in the checkout can hide a missing package.
    import shutil

    src = tmp_path / "src"
    src.mkdir()
    for name in ("pyproject.toml", "README.md"):
        shutil.copy(ROOT / name, src / name)
    shutil.copytree(ROOT / "agentplatform", src / "agentplatform", ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp_path), str(src)],
                   check=True)
    import zipfile

    names = set(zipfile.ZipFile(next(tmp_path.glob("*.whl"))).namelist())
    for pkg in [p for p in (ROOT / "agentplatform").rglob("__init__.py")]:
        assert str(pkg.relative_to(ROOT)) in names, f"{pkg} missing from the wheel"
    for font in (ROOT / "agentplatform" / "static" / "fonts").glob("*.woff2"):
        assert str(font.relative_to(ROOT)) in names, f"{font.name} missing from the wheel"
    for tpl in (ROOT / "agentplatform" / "templates").glob("*.html"):
        assert str(tpl.relative_to(ROOT)) in names, f"{tpl.name} missing from the wheel"


def test_docker_image_ships_every_runtime_folder():
    """db/, tenants/ and evals/ are read at runtime; the image must copy them and not ignore them."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    ignored = {line.strip().rstrip("/") for line in (ROOT / ".dockerignore").read_text().splitlines()}
    for folder in ("db", "tenants", "evals", "agentplatform"):
        assert f"COPY {folder} ./{folder}" in dockerfile, f"Dockerfile doesn't copy {folder}/"
        assert folder not in ignored, f".dockerignore excludes {folder}/"
