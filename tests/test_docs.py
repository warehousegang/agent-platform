"""The pictures the docs show are in the repo and can be drawn."""

import re
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent.parent
IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")


def test_every_picture_in_the_docs_exists():
    pages = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    images = [(page, src) for page in pages for src in IMAGE.findall(page.read_text())
              if not src.startswith(("http://", "https://"))]
    assert (ROOT / "docs" / "architecture.md", "img/architecture.svg") in images
    assert [f"{page.name}: {src}" for page, src in images if not (page.parent / src).is_file()] == []


def test_architecture_diagram_is_a_self_contained_svg():
    # GitHub shows an SVG as an image, so scripts don't run and outside files never load.
    tree = ElementTree.parse(ROOT / "docs" / "img" / "architecture.svg")
    assert tree.getroot().tag == "{http://www.w3.org/2000/svg}svg"
    tags = {el.tag.rpartition("}")[2] for el in tree.iter()}
    assert not tags & {"script", "image", "foreignObject"}
    assert "@import" not in "".join(tree.getroot().itertext())


def test_architecture_diagram_shows_every_part():
    root = ElementTree.parse(ROOT / "docs" / "img" / "architecture.svg").getroot()
    labels = {"".join(el.itertext()) for el in root.iter("{http://www.w3.org/2000/svg}text")}
    parts = {"Engineer", "tenants/*.yaml", "Eval gate", "Client config", "Tool registry",
             "Start", "1. Model", "2. Budget", "3. Policy", "4. Tool worker",
             "Audit log", "Client data", "Client's systems", "Claude", "Client's CRM",
             "Corrections", "Review queue", "Trail and replay", "Scoreboard"}
    assert parts - labels == set()


def test_architecture_diagram_names_every_group():
    root = ElementTree.parse(ROOT / "docs" / "img" / "architecture.svg").getroot()
    svg = "{http://www.w3.org/2000/svg}"
    names = {el.text for el in root.iter(f"{svg}tspan") if el.get("class") == "h"}
    assert names == {"Before a run: the control plane", "During a run: the data plane", "Agent loop",
                     "Postgres database", "After a run"}
    labels = ["".join(el.itertext()) for el in root.iter(f"{svg}text")]
    assert "API and pages" in labels
    outside = [el for el in root.iter(f"{svg}rect") if "out" in el.get("class", "").split()]
    assert labels.count("Outside switchyard") == len(outside) == 3


def test_no_page_links_to_the_retired_demo():
    pages = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    assert [page.name for page in pages if ".up.railway.app" in page.read_text()] == []
