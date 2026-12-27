"""Two copies of the app may start at the same moment on one database (ADR 0031)."""

import os
import threading

import psycopg
import pytest

from agentplatform import db, serve


@pytest.fixture
def start(monkeypatch):
    """Starts a copy, up to where it would open its port, and notes when it's changing the database."""
    monkeypatch.setenv("PLATFORM_SIGNING_SECRET", "s" * 40)
    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.delenv("PLATFORM_STAFF", raising=False)
    apply, inside, most, errors = db.apply_schema, [], [], []

    def watched():
        inside.append(1)
        most.append(len(inside))
        try:
            apply()
        finally:
            inside.pop()

    monkeypatch.setattr(db, "apply_schema", watched)

    def copy():
        try:
            serve.prepare()
        except Exception as exc:
            errors.append(exc)

    def go() -> threading.Thread:
        thread = threading.Thread(target=copy, daemon=True)
        thread.start()
        return thread

    return go, most, errors


def test_copies_that_start_together_take_turns(start):
    go, most, errors = start
    copies = [go() for _ in range(3)]
    for c in copies:
        c.join(60)
    assert not errors
    assert most == [1, 1, 1]  # every copy did its part, and none while another was at it


def test_a_copy_that_dies_while_starting_does_not_hold_up_the_next(start):
    go, most, errors = start
    owner = os.environ["OWNER_DATABASE_URL"]
    with psycopg.connect(owner, autocommit=True) as admin, serve._one_at_a_time(owner):
        second = go()
        second.join(1)
        assert second.is_alive() and not most  # it waits
        admin.execute("""SELECT pg_terminate_backend(pid) FROM pg_locks
                         WHERE locktype = 'advisory' AND granted AND pid <> pg_backend_pid()
                           AND database = (SELECT oid FROM pg_database WHERE datname = current_database())""")
        second.join(60)
        assert not second.is_alive() and most == [1] and not errors
