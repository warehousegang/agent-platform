"""Reads the text out of PDF and Word files in its own process, then exits (ADR 0033).

    started by ``agentplatform.files``, never by hand

The files come from strangers, so this process has nothing worth taking: no secrets in its environment, no network,
no database and no way to start a program. It may open only the libraries it runs on. Time and memory are limited.

Input: one JSON line, ``{"files": [{"size": ...}], "limits": {...}}``, then the files' bytes in order.
Output: one JSON line per file as it's done, ``{"text": ...}`` or ``{"problem": ...}``. If one file uses up the time or
memory, the ones before it still count.
"""

from __future__ import annotations

import io
import json
import os
import sys
import zipfile
from xml.etree import ElementTree

MAX_PAGES = 100
MAX_CHARS = 60_000             # more than a document may hold, so the app can tell that it was too long
MAX_XML_BYTES = 20_000_000     # a Word file's text, unpacked
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


class CannotRead(Exception):
    """The reason, in words for the person who sent or added the file."""


def read(raw: bytes) -> str:
    """The text of one file. What it is comes from its content, never from its name."""
    if b"%PDF-" in raw[:1024]:
        text = _pdf(raw)
    elif raw.startswith(b"PK\x03\x04"):
        text = _word(raw)
    elif raw.startswith(b"\xd0\xcf\x11\xe0"):
        raise CannotRead("it's in the old Word format or has a password. Save it as .docx or PDF")
    else:
        raise CannotRead("it isn't a PDF or Word file")
    if not text.strip():
        raise CannotRead("it has no text in it. It may be a scan or a photo")
    return text[:MAX_CHARS]


def _pdf(raw: bytes) -> str:
    from pypdf import PdfReader

    pdf = PdfReader(io.BytesIO(raw))
    if pdf.is_encrypted and not pdf.decrypt(""):  # many are locked against changes only, with an empty password
        raise CannotRead("it has a password")
    if len(pdf.pages) > MAX_PAGES:
        raise CannotRead(f"it has more than {MAX_PAGES} pages")
    parts, size = [], 0
    for page in pdf.pages:
        parts.append(page.extract_text().strip())
        size += len(parts[-1])
        if size > MAX_CHARS:
            break
    # What someone typed into a fillable form isn't part of the page's own text.
    fields = [(str(name), str(f.get("/V"))) for name, f in (pdf.get_fields() or {}).items()
              if f.get("/FT") in ("/Tx", "/Ch") and f.get("/V")]
    if fields:
        parts.append("Filled in:\n" + "\n".join(f"{name}: {value}" for name, value in fields))
    return "\n\n".join(p for p in parts if p)


def _word(raw: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if "word/document.xml" not in z.namelist():
            raise CannotRead("it isn't a PDF or Word file")
        with z.open("word/document.xml") as f:
            xml = f.read(MAX_XML_BYTES + 1)  # counted as it's unpacked. The size the file claims proves nothing
    if len(xml) > MAX_XML_BYTES:
        raise CannotRead("it's too big once unpacked")
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:  # Word never writes these. They're used to blow up a parser
        raise CannotRead("it isn't a normal Word file")
    return "\n".join(_lines(ElementTree.fromstring(xml))).strip()


def _lines(node) -> list[str]:
    """Paragraphs as lines, and each table row as one line, so a label stays beside its value."""
    if node.tag == FALLBACK:  # the same text box again, for old versions of Word
        return []
    if node.tag == W + "p":
        words, boxes = _paragraph(node)
        return [words, *boxes]
    if node.tag == W + "tr":
        cells = [" ".join(line for line in _lines(c) if line.strip()) for c in node.iter(W + "tc")]
        return [" | ".join(c for c in cells if c)]
    return [line for child in node for line in _lines(child)]


def _paragraph(node) -> tuple[str, list[str]]:
    words, boxes = [], []
    for child in node:
        if child.tag == W + "t":
            words.append(child.text or "")
        elif child.tag in (W + "tab", W + "br", W + "cr"):
            words.append("\t" if child.tag == W + "tab" else "\n")
        elif child.tag in (W + "p", W + "tbl", FALLBACK):  # a text box inside the paragraph
            boxes += _lines(child)
        else:
            inner, more = _paragraph(child)
            words.append(inner)
            boxes += more
    return "".join(words), boxes


def _close_the_door() -> None:
    """From here on: no network, no programs, and no files but the libraries this runs on."""
    from .worker import install_guard

    install_guard((set(), set(), set()), [])
    libraries = tuple({os.path.realpath(p) + os.sep for p in (sys.prefix, sys.base_prefix, *sys.path) if p})

    def hook(event: str, args: tuple) -> None:
        if event != "open" or not args or isinstance(args[0], int):
            return
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        writes = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
        if writes or not os.path.realpath(os.fsdecode(args[0])).startswith(libraries):
            raise PermissionError("the file reader may not open files")

    sys.addaudithook(hook)


def main() -> None:
    import pypdf  # noqa: F401  (loaded before the limits)

    from .worker import apply_limits

    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)  # anything a library prints goes to stderr
    request = json.loads(sys.stdin.buffer.readline())
    files = [sys.stdin.buffer.read(f["size"]) for f in request["files"]]
    apply_limits(request["limits"])  # first, because it looks up its own size in a file
    _close_the_door()
    for raw in files:
        try:
            answer = {"text": read(raw)}
        except CannotRead as exc:
            answer = {"problem": str(exc)}
        except (MemoryError, RecursionError):
            answer = {"problem": "it's too big or too complicated"}
        except Exception as exc:  # a broken or hostile file can fail in many ways inside the parser
            print(f"unreadable file: {type(exc).__name__}", file=sys.stderr)
            answer = {"problem": "it's damaged, or not really a PDF or Word file"}
        out.write(json.dumps(answer) + "\n")
        out.flush()
    os._exit(0)
