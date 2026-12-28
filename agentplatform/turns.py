"""One client's tests at a time on this server (ADR 0030).

Every run in a test has a time limit. Three clients tested at once on a small server ran past it and were refused,
though nothing was wrong with them. So the tests started from the site take turns. The lock is this process's own,
because what they share is this server's processor: another copy of the app has its own.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from .db import control_plane_tx

log = logging.getLogger(__name__)

_testing = threading.Lock()
STILL_HERE_SECONDS = 30.0  # far less than the 15 minutes after which a test counts as cut off

_MARK = {
    "config_changes":
        "UPDATE platform.config_changes SET waiting = %s, started_at = now() WHERE id = %s AND outcome IS NULL",
    "model_tests": "UPDATE platform.model_tests SET waiting = %s, started_at = now() WHERE id = %s AND outcome IS NULL",
    "new_clients": "UPDATE platform.new_clients SET waiting = %s, started_at = now() WHERE id = %s AND outcome IS NULL",
}


@contextmanager
def turn(table: str, row_id: int) -> Iterator[None]:
    """Wait for the test before this one. The row says so, and its clock starts when its turn comes."""

    def mark(waiting: bool) -> None:
        try:
            with control_plane_tx() as conn:
                conn.execute(_MARK[table], (waiting, row_id))
        except psycopg.Error:  # what the page says isn't worth losing the test, or the turn, over
            log.exception("couldn't mark %s %s", table, row_id)

    waited = not _testing.acquire(blocking=False)
    if waited:
        mark(True)
        while not _testing.acquire(timeout=STILL_HERE_SECONDS):
            mark(True)  # a restart ends these marks, and the row then counts as cut off
    try:
        if waited:
            mark(False)
        yield
    finally:
        _testing.release()
