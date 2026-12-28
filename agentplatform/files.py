"""The text of PDF and Word files, read in a separate process that can reach nothing (ADR 0033)."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass

from .sandbox import _kill, _python_path

MAX_FILE_BYTES = 5_000_000  # one upload, or all of an email's files together
MAX_FILES = 5               # in one email
SECONDS = 15.0              # for all the files of one request
MEMORY_MB = 256
AT_ONCE = 2                 # so a flood of files can't take the whole server
WAIT_SECONDS = 20.0
BOOT = "from agentplatform.file_reader import main; main()"

log = logging.getLogger("agentplatform.files")
_places = threading.BoundedSemaphore(AT_ONCE)


class Busy(Exception):
    """Too many files are being read. Try again soon."""


@dataclass(frozen=True)
class Read:
    text: str = ""
    problem: str = ""  # why it couldn't be read, to follow "We couldn't read it: "


def looks_readable(name: str, raw: bytes) -> bool:
    """Whether to hand it to the reader, which decides for itself what it really is."""
    return b"%PDF-" in raw[:1024] or name.lower().endswith((".pdf", ".docx", ".doc"))


def read_files(files: list[tuple[str, bytes]]) -> list[Read]:
    """One answer for each file, in order. Nothing a file does can raise here."""
    if not files:
        return []
    if not _places.acquire(timeout=WAIT_SECONDS):
        raise Busy
    try:
        lines = _run([raw for _, raw in files])
    finally:
        _places.release()
    answers = []
    for line in lines[:len(files)]:
        try:
            got = json.loads(line)
            text = str(got.get("text", "")).replace("\x00", "").encode("utf-8", "replace").decode()
            answers.append(Read(text, "" if text.strip() else str(got.get("problem") or "it has no text in it")))
        except ValueError:  # cut off in the middle of its answer
            break
    # The reader was stopped on the first one without an answer, and never got to those after it.
    return answers + [Read(problem="it took too long to read")] * (len(files) - len(answers))


def _run(files: list[bytes]) -> list[str]:
    request = {"files": [{"size": len(raw)} for raw in files],
               "limits": {"cpu_seconds": int(SECONDS), "memory_mb": MEMORY_MB}}
    boot = f"import sys; sys.path[:0] = {_python_path()!r}; {BOOT}"
    with tempfile.TemporaryDirectory(prefix="file-reader-") as home:
        proc = subprocess.Popen([sys.executable, "-I", "-c", boot], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=home, close_fds=True, start_new_session=True,
                                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home, "TMPDIR": home})
        try:
            out, err = proc.communicate(json.dumps(request).encode() + b"\n" + b"".join(files), timeout=SECONDS)
        except subprocess.TimeoutExpired:
            _kill(proc)
            out, err = proc.communicate()  # what it finished before that
    if proc.returncode:
        log.warning("the file reader stopped (exit %s): %s", proc.returncode, err.decode(errors="replace")[-300:])
    return out.decode(errors="replace").splitlines()
