"""Moving a client to Claude from the site (ADR 0027).

A client added from the site starts on the offline practice model. An engineer asks for the switch, and the
client's own tests decide: they run on Claude in throwaway sandboxes, and only a pass changes the client.
The model comes from the deployment (``CLIENT_MODEL``), never from the browser.
"""

from __future__ import annotations

import json
import logging
import os
import threading

import psycopg
from pydantic import ValidationError

from .client_files import kept
from .config import BEDROCK_MODEL, ModelConfig, TenantConfig, config_hash
from .connect import _lock, status
from .db import control_plane_tx
from .onboarding import Refused, check_config
from .turns import turn

log = logging.getLogger(__name__)

TRIALS = 3  # a real model doesn't answer the same way every time
GIVEN_UP_AFTER = "15 minutes"  # a test this old was cut off by a restart


def offered() -> ModelConfig | None:
    """The model clients may move to, or None where the deployment names none."""
    name = os.environ.get("CLIENT_MODEL", "").strip()
    if not name:
        return None
    try:
        return ModelConfig(provider="bedrock" if BEDROCK_MODEL.fullmatch(name) else "anthropic", name=name)
    except ValidationError:  # a Bedrock model whose price isn't known here, so its budget couldn't be kept
        log.exception("CLIENT_MODEL can't be offered to clients")
        return None


def latest(conn, tenant_id: str) -> dict | None:
    """The newest test, for the client's page. One that was cut off counts as failed."""
    return conn.execute(
        f"""SELECT id, model->>'name' AS model, asked_by, started_at, reasons, waiting,
                   CASE WHEN outcome IS NULL AND started_at < now() - interval '{GIVEN_UP_AFTER}'
                        THEN 'failed' ELSE coalesce(outcome, 'running') END AS outcome
              FROM platform.model_tests WHERE tenant_id = %s ORDER BY id DESC LIMIT 1""", (tenant_id,)).fetchone()


def ask(cfg: TenantConfig, by: str) -> int:
    """Record the request. Returns the test's id, for ``run``."""
    model = offered()
    if model is None:
        raise Refused(["This deployment has no Claude model set up for clients."])
    if (cfg.model.provider, cfg.model.name) == (model.provider, model.name):
        raise Refused(["This client already uses that model."])
    errors = [f"{f.message}. Fix: {f.fix}." for f in check_config(_with(cfg, model)) if f.level == "error"]
    if errors:
        raise Refused(errors)
    try:
        with control_plane_tx() as conn:
            if not status(conn, cfg.id)["here"]:
                raise Refused(["This client is managed by its file in tenants/. Change its model there."])
            _lock(conn, cfg.id)
            if kept(conn, cfg.id):
                raise Refused(["This client's settings are kept on GitHub. Change its model in its file there."])
            conn.execute(f"""UPDATE platform.model_tests SET outcome = 'failed', ended_at = now()
                              WHERE tenant_id = %s AND outcome IS NULL
                                AND started_at < now() - interval '{GIVEN_UP_AFTER}'""", (cfg.id,))
            row = conn.execute("""INSERT INTO platform.model_tests (tenant_id, model, config_hash, asked_by)
                                  VALUES (%s, %s, %s, %s) RETURNING id""",
                               (cfg.id, model.model_dump_json(), config_hash(cfg), by)).fetchone()
            _log(conn, cfg.id, by, "model_test_started", {"from": cfg.model.name, "to": model.name})
    except psycopg.errors.UniqueViolation as exc:
        raise Refused(["A test is already running for this client."]) from exc
    return row["id"]


def start(cfg: TenantConfig, by: str) -> None:
    """Ask, then test in the background: it takes minutes, longer than a page may."""
    threading.Thread(target=run, args=(cfg, ask(cfg, by)), daemon=True, name=f"model-test-{cfg.id}").start()


def run(cfg: TenantConfig, test_id: int) -> str:
    """Test the client on the model, when its turn comes, and switch it only if the gate passes."""
    with turn("model_tests", test_id):
        return _run(cfg, test_id)


def _run(cfg: TenantConfig, test_id: int) -> str:
    from .evals import failures, gate_verdict, record_results, run_suite, summarize

    with control_plane_tx() as conn:
        model = ModelConfig.model_validate(
            conn.execute("SELECT model FROM platform.model_tests WHERE id = %s", (test_id,)).fetchone()["model"])
    summary, proposed = None, _with(cfg, model)
    try:
        if problem := _no_answer(model):
            outcome, reasons = "failed", [problem]
        else:
            summary = summarize(run_suite([proposed], TRIALS, model.name), [proposed]) | {"model": model.name}
            ok, reasons = gate_verdict(summary)
            outcome = "switched" if ok else "refused"
            reasons += [] if ok else failures(summary)
    except Exception:
        log.exception("model test %s for %s broke", test_id, cfg.id)
        outcome, reasons = "failed", ["The test broke before it finished. The app's log says why."]
    outcome = _finish(cfg, proposed, test_id, outcome, reasons)
    if summary:
        record_results(summary, TRIALS)
    return outcome


def _with(cfg: TenantConfig, model: ModelConfig) -> TenantConfig:
    chosen = model.model_copy(update={"fallback": cfg.model.fallback, "max_output_tokens": cfg.model.max_output_tokens})
    return cfg.model_copy(update={"model": chosen})


def _no_answer(model: ModelConfig) -> str | None:
    """One small question first, so a model that can't be reached isn't reported as a client failing its tests."""
    from .models import ModelError, build_model

    try:
        build_model(model).step([{"role": "user", "content": "Reply with ok."}], [])
    except ModelError as exc:
        return f"Claude didn't answer, so nothing was tested. {str(exc)[:300]}"
    return None


def _finish(cfg: TenantConfig, proposed: TenantConfig, test_id: int, outcome: str, reasons: list[str]) -> str:
    with control_plane_tx() as conn:
        _lock(conn, cfg.id)
        test = conn.execute("SELECT config_hash, asked_by FROM platform.model_tests WHERE id = %s AND outcome IS NULL",
                            (test_id,)).fetchone()
        if test is None:  # given up on, and perhaps started again
            return "failed"
        if outcome == "switched":
            changed = None if kept(conn, cfg.id) else conn.execute(
                """UPDATE platform.tenants SET config = %s, config_hash = %s, updated_at = now()
                    WHERE id = %s AND config_hash = %s RETURNING id""",
                (json.dumps(proposed.public_json()), config_hash(proposed), cfg.id, test["config_hash"])).fetchone()
            if changed is None:  # what passed isn't what the client would get
                outcome, reasons = "failed", ["The client's settings changed during the test. Start it again."]
        conn.execute("UPDATE platform.model_tests SET outcome = %s, reasons = %s, ended_at = now() WHERE id = %s",
                     (outcome, reasons, test_id))
        _log(conn, cfg.id, test["asked_by"], "model_switched" if outcome == "switched" else "model_not_switched",
             {"from": cfg.model.name, "to": proposed.model.name, "reasons": reasons})
    return outcome


def _log(conn, tenant_id: str, user_id: str, event: str, result: dict) -> None:
    conn.execute("INSERT INTO platform.audit_events (tenant_id, user_id, event_type, result) VALUES (%s, %s, %s, %s)",
                 (tenant_id, user_id, event, json.dumps(result)))
