"""Claude through Amazon Bedrock (FAC-182, ADR 0024): signed by the AWS role, same checks as any model.

A local stand-in answers in Bedrock's place, so these show what the platform sends. They can't show that AWS accepts it.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote

import pytest
from conftest import dealer_application
from pydantic import ValidationError

from agentplatform import evals, sandbox
from agentplatform.config import ModelConfig
from agentplatform.db import tenant_tx
from agentplatform.identity import Principal
from agentplatform.models import AnthropicModel, OfflineIntakeModel, build_model
from agentplatform.runtime import run_agent

HAIKU = "us.anthropic.claude-haiku-5-5"
BEDROCK = {"provider": "bedrock", "name": HAIKU, "usd_per_mtok_input": 0.11, "usd_per_mtok_output": 0.55}


@pytest.fixture
def bedrock(monkeypatch):
    """A local server in Bedrock's place, and made-up AWS credentials. Returns the requests it got, and its answers."""
    got, answers = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append({"path": unquote(self.path), "headers": dict(self.headers.items()), "body": body})
            status, reply = answers.pop(0) if answers else (200, final("ok"))
            raw = json.dumps(reply(body) if callable(reply) else reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BEDROCK_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "made-up-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "made-up-session")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    yield got, answers
    server.shutdown()


def reply(block, stop):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [block],
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20}}


def final(text):
    return reply({"type": "text", "text": text}, "end_turn")


def call(name, args):
    return reply({"type": "tool_use", "id": "toolu_1", "name": name, "input": args}, "tool_use")


def intake(cfg):
    return run_agent(Principal("dana", cfg.id, frozenset({"ops_manager"})), "document_intake", "dealer application",
                     build_model(cfg.model))


def test_a_run_on_bedrock_goes_through_the_same_checks(make_tenant, add_doc, bedrock):
    got, answers = bedrock
    cfg = make_tenant(model=BEDROCK)
    doc = add_doc(cfg.id, "Dealer application", dealer_application("Elm Heating", "Ana Ruiz", "ana@elm.example"))
    contact = {"name": "Ana Ruiz", "company": "Elm Heating", "source_document_id": doc}
    answers += [(200, call("read_document", {"document_id": doc})),
                (200, call("crm_upsert_contact", contact | {"email": "made-up@elm.example"})),  # not in the document
                (200, call("crm_upsert_contact", contact | {"email": "ana@elm.example"})), (200, final("Saved one."))]
    result = intake(cfg)
    with tenant_tx(cfg.id) as conn:
        saved = conn.execute("SELECT email FROM platform.crm_contacts").fetchall()
        run = conn.execute("SELECT model FROM platform.runs").fetchone()
    assert [r["email"] for r in saved] == ["ana@elm.example"] and run["model"] == HAIKU
    assert got[0]["path"] == f"/model/{HAIKU}/invoke" and len(got) == 4 and result.tokens == 4 * 120
    assert {t["name"] for t in got[0]["body"]["tools"]} == {"search_documents", "read_document", "crm_upsert_contact"}

    answers += [(200, call("read_document", {"document_id": doc, "tenant_id": "brightsmile-dental"})),
                (200, final("done"))]
    assert intake(cfg).status == "needs_review"
    answers += [(403, {"message": "not authorized to perform bedrock:InvokeModel"})]
    refused = intake(cfg)
    assert refused.status == "failed" and "not authorized" in refused.stop_reason


def test_requests_are_signed_by_the_aws_role(bedrock, monkeypatch):
    got, _ = bedrock
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a-key-for-another-service")
    build_model(ModelConfig(**BEDROCK)).step([{"role": "user", "content": "hi"}], [])
    [sent] = got
    headers = {k.lower(): v for k, v in sent["headers"].items()}
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=made-up-id/")
    assert "/us-east-1/bedrock/aws4_request" in headers["authorization"]
    assert headers["x-amz-security-token"] == "made-up-session"
    assert "a-key-for-another-service" not in str(sent) and "made-up-secret" not in str(sent)


@pytest.mark.parametrize("provider,name", [
    ("bedrock", "claude-haiku-5-5"), ("bedrock", "anthropic.claude-haiku-5-5"), ("bedrock", "us.meta.llama-9"),
    ("bedrock", f"{HAIKU}/../other"), ("anthropic", HAIKU)])
def test_a_model_id_for_the_wrong_provider_is_refused(provider, name):
    with pytest.raises(ValidationError, match="Bedrock model id"):
        ModelConfig(provider=provider, name=name, usd_per_mtok_input=1, usd_per_mtok_output=1)


def test_bedrock_costs_its_own_price(make_tenant, bedrock):
    cfg = make_tenant(model=BEDROCK)
    assert intake(cfg).cost_usd == pytest.approx((100 * 0.11 + 20 * 0.55) / 1e6)  # the US profile costs 10% more
    assert ModelConfig(provider="bedrock", name=HAIKU) == cfg.model  # the same price when none is given
    with pytest.raises(ValidationError, match="usd_per_mtok_input: 0.11"):  # a client file written for Claude's own API
        ModelConfig(**BEDROCK | {"usd_per_mtok_input": 0.10, "usd_per_mtok_output": 0.50})
    anywhere = ModelConfig(provider="bedrock", name="global.anthropic.claude-haiku-5-5")
    assert (anywhere.usd_per_mtok_input, anywhere.usd_per_mtok_output) == (0.10, 0.50)
    assert ModelConfig(**cfg.model.model_dump()) == cfg.model  # the same after it's been stored
    other = {"provider": "bedrock", "name": "us.anthropic.claude-opus-5-5"}
    for prices in ({}, {"usd_per_mtok_input": 4.4}):
        with pytest.raises(ValidationError, match="usd_per_mtok_output"):
            ModelConfig(**other, **prices)
    assert ModelConfig(**other, usd_per_mtok_input=4.4, usd_per_mtok_output=22).usd_per_mtok_output == 22


def test_the_demo_never_uses_a_real_model(bedrock, monkeypatch):
    got, _ = bedrock
    monkeypatch.setenv("DEMO_MODE", "1")
    for cfg in (ModelConfig(**BEDROCK), ModelConfig(provider="anthropic", name="claude-haiku-5-5")):
        assert isinstance(build_model(cfg), OfflineIntakeModel)
    assert got == []


def test_tool_workers_get_no_aws_access(bedrock, monkeypatch):
    # On Fargate this path, on a fixed address, is all it takes to ask for the role's credentials.
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/made-up")
    env = sandbox.worker_env()
    assert not [k for k in env if k.startswith("AWS")] and "made-up" not in str(env)


def test_evals_can_use_bedrock(bedrock):
    got, _ = bedrock
    model = evals._agent_model(HAIKU)
    model.step([{"role": "user", "content": "hi"}], [])
    assert model.name == HAIKU and len(got) == 1


def test_with_a_fallback_bedrock_gets_little_time_too(bedrock):
    quick = build_model(ModelConfig(**BEDROCK, fallback="rules")).client
    assert (quick.max_retries, quick.timeout) == (1, 10.0) and AnthropicModel(HAIKU).client.max_retries == 2
