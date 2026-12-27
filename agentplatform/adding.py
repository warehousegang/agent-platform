"""Adding a client from the site without keeping the page waiting (ADR 0027).

A new client's tests can take longer than a page may (AWS cuts one off after 60 seconds). So they run beside the
page: a quick result is shown at once, as before, and a slow one on the engineer's list of clients.
"""

from __future__ import annotations

import json
import logging
import threading

import psycopg

from .config import TenantConfig
from .db import control_plane_tx
from .onboarding import Refused, add_client, check_new
from .turns import turn

log = logging.getLogger(__name__)

PAGE_WAITS_SECONDS = 20
GIVEN_UP_AFTER = "15 minutes"  # one this old was cut off by a restart


class Adding:
    """One client being tested and added. ``wait`` returns whether it's in use yet, or raises Refused."""

    def __init__(self, cfg: TenantConfig, typed: dict, by: str):
        check_new(cfg)
        self.cfg, self.by, self.problems = cfg, by, None
        try:
            with control_plane_tx() as conn:
                conn.execute(f"""UPDATE platform.new_clients SET outcome = 'failed', ended_at = now()
                                  WHERE client_id = %s AND outcome IS NULL
                                    AND started_at < now() - interval '{GIVEN_UP_AFTER}'""", (cfg.id,))
                self.id = conn.execute("""INSERT INTO platform.new_clients (client_id, name, typed, asked_by)
                                          VALUES (%s, %s, %s, %s) RETURNING id""",
                                       (cfg.id, cfg.name, json.dumps(typed), by)).fetchone()["id"]
        except psycopg.errors.UniqueViolation as exc:
            raise Refused([f"'{cfg.id}' is already being added. It will be on the list of clients soon."]) from exc
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"add-{cfg.id}")
        self._thread.start()

    def _run(self) -> None:
        try:
            with turn("new_clients", self.id):
                add_client(self.cfg, self.by)
            outcome, self.problems = "added", []
        except Refused as exc:
            outcome, self.problems = "refused", exc.problems
        except Exception:
            log.exception("adding %s broke", self.cfg.id)
            outcome, self.problems = "failed", ["Something broke before it was added. The app's log says why."]
        with control_plane_tx() as conn:
            conn.execute("""UPDATE platform.new_clients SET outcome = %s, reasons = %s, ended_at = now(),
                                   typed = CASE WHEN %s = 'added' THEN NULL ELSE typed END
                             WHERE id = %s AND outcome IS NULL""", (outcome, self.problems, outcome, self.id))

    def wait(self, seconds: float) -> bool:
        self._thread.join(seconds)
        if self._thread.is_alive():
            return False
        if self.problems:
            raise Refused(self.problems)
        return True


def unfinished(conn, by: str) -> list[dict]:
    """What this engineer is adding, or tried to this week, unless it has since been added."""
    return conn.execute(
        f"""SELECT * FROM (
              SELECT DISTINCT ON (client_id) id, client_id, name, started_at, reasons, waiting,
                     CASE WHEN outcome IS NULL AND started_at < now() - interval '{GIVEN_UP_AFTER}'
                          THEN 'failed' ELSE coalesce(outcome, 'running') END AS outcome
                FROM platform.new_clients WHERE asked_by = %s AND started_at > now() - interval '7 days'
               ORDER BY client_id, id DESC) newest
             WHERE outcome <> 'added'
               AND NOT EXISTS (SELECT 1 FROM platform.tenants t WHERE t.id = newest.client_id)
             ORDER BY id DESC""", (by,)).fetchall()


def typed_before(conn, adding_id: int, by: str) -> dict:
    """What this engineer typed, to correct and send again."""
    row = conn.execute("SELECT typed FROM platform.new_clients WHERE id = %s AND asked_by = %s",
                       (adding_id, by)).fetchone()
    return (row and row["typed"]) or {}
