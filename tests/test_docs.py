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
