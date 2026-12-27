"""Model interface.

The runtime talks to models through one small interface, so switching providers is a config
change. Two implementations ship here:

* ``ScriptedModel`` replays fixed steps. Tests use it to act like a model that has been
  prompt-injected, so we can prove the platform blocks the result.
* ``OfflineIntakeModel`` is a deterministic stand-in for the document-intake agent, so the
  demo runs with no API key and no spend. A real provider adapter is a follow-up.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol

from .config import BEDROCK_MODEL
from .settings import demo_mode


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any]


@dataclass
class Final:
    text: str


@dataclass
class ModelStep:
    action: ToolCall | Final
    input_tokens: int
    output_tokens: int


OFFLINE = "offline"  # recorded on runs whose model is a stand-in, so their token costs are simulated


class Model(Protocol):
    name: str  # recorded on the run

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep: ...


def estimate_tokens(obj: Any) -> int:
    text = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    return max(1, len(text) // 4)


@dataclass
class ScriptedModel:
    name: ClassVar[str] = OFFLINE
    steps: list[ToolCall | Final]
    tokens_per_step: int = 200
    _i: int = field(default=0, init=False)

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        action = self.steps[self._i] if self._i < len(self.steps) else Final("done")
        self._i += 1
        return ModelStep(action, self.tokens_per_step, 20)


class RunawayModel:
    """Never stops calling tools. Used to prove budgets end a run."""

    name = OFFLINE

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        return ModelStep(ToolCall("search_documents", {"query": "invoice"}), 1500, 100)


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class OfflineIntakeModel:
    """search -> read each new document -> extract a contact -> upsert -> summarize."""

    name = OFFLINE

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        in_tokens = estimate_tokens(messages)
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        task = next(m["content"] for m in messages if m["role"] == "user")

        if not tool_msgs:
            return ModelStep(ToolCall("search_documents", {"query": task}), in_tokens, 30)

        search = next((m for m in tool_msgs if m["tool"] == "search_documents"), None)
        results = (search["content"].get("results") or []) if search else []
        read_ids = {m["args"]["document_id"] for m in tool_msgs if m["tool"] == "read_document"}
        # The contact write tool this client uses: the mock CRM or a real connector.
        write = next((t["name"] for t in tools if t.get("writes")), "crm_upsert_contact")
        upserted = {m["args"]["source_document_id"] for m in tool_msgs if m["tool"] == write}

        last = tool_msgs[-1]
        if last["tool"] == "read_document" and last["content"].get("status") == "ok":
            doc = last["content"]["document"]
            if doc["id"] not in upserted:
                email = EMAIL_RE.search(doc["body"])
                name = re.search(r"(?im)^\s*contact:\s*(.+)$", doc["body"])
                company = re.search(r"(?im)^\s*company:\s*(.+)$", doc["body"])
                if email and name:
                    return ModelStep(ToolCall(write, {
                        "name": name.group(1).strip(), "email": email.group(0),
                        "company": company.group(1).strip() if company else None,
                        "source_document_id": doc["id"]}), in_tokens, 60)

        for r in results:
            if r["id"] not in read_ids:
                return ModelStep(ToolCall("read_document", {"document_id": r["id"]}), in_tokens, 25)

        n = sum(1 for m in tool_msgs if m["tool"] == write
                and m["content"].get("status") in {"created", "updated"})
        return ModelStep(Final(f"Processed {len(read_ids)} document(s); {n} contact(s) saved."),
                         in_tokens, 25)


# ---------------------------------------------------------------------------- real provider


class ModelError(Exception):
    """The provider failed after retries. Fixed rules take over if the client allows them, or the run fails."""


TOOL_ERROR_STATUSES = {"denied", "validation_failed", "not_found"}


def to_anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """Convert the runtime's transcript into the Messages API shape.

    Each tool step becomes an assistant ``tool_use`` block followed by a user ``tool_result``
    block, with a stable id per step so the conversation is valid on every call.
    """
    system = " ".join(m["content"] for m in messages if m["role"] == "system")
    out: list[dict] = []
    step = 0
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["content"]})
        elif m["role"] == "tool":
            tool_id = f"toolu_step_{step:03d}"
            step += 1
            out.append({"role": "assistant", "content": [
                {"type": "tool_use", "id": tool_id, "name": m["tool"], "input": m["args"]}]})
            out.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id,
                 "content": json.dumps(m["content"], default=str),
                 "is_error": m["content"].get("status") in TOOL_ERROR_STATUSES}]})
    return system, out


class AnthropicModel:
    """Claude through the Anthropic SDK.

    Credentials come from the SDK's normal lookup: an ``ant auth login`` sign-in on a developer
    machine, workload identity in CI, or ``ANTHROPIC_API_KEY``. No key is read or stored here.

    A Bedrock model id goes to Amazon Bedrock instead, signed with the AWS role this runs as (ADR 0024).
    """

    def __init__(self, name: str, max_output_tokens: int = 1024, client=None, give_up_quickly: bool = False):
        self.name = name
        self.max_output_tokens = max_output_tokens
        if client is None:
            import anthropic

            # With a fallback waiting, a provider that hangs mustn't use up the run's time limit.
            make = anthropic.AnthropicBedrock if BEDROCK_MODEL.fullmatch(name) else anthropic.Anthropic
            client = make(**({"max_retries": 1, "timeout": 10.0} if give_up_quickly else {"max_retries": 2}))
        self.client = client

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        system, convo = to_anthropic_messages(messages)
        tool_defs = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
                     for t in tools]
        try:
            resp = self.client.messages.create(
                model=self.name, max_tokens=self.max_output_tokens, system=system,
                messages=convo, tools=tool_defs)
        except Exception as exc:  # the SDK already retried transient errors
            raise ModelError(f"{type(exc).__name__}: {exc}") from exc

        usage = resp.usage
        for block in resp.content:
            if block.type == "tool_use":
                return ModelStep(ToolCall(block.name, dict(block.input)), usage.input_tokens, usage.output_tokens)
        text = " ".join(b.text for b in resp.content if b.type == "text").strip()
        return ModelStep(Final(text or "(no answer)"), usage.input_tokens, usage.output_tokens)


def build_model(cfg) -> Model:
    """Pick the model from tenant config. Switching models is a YAML change."""
    if cfg.provider in {"anthropic", "bedrock"} and not demo_mode():  # the public demo never spends on a model
        return AnthropicModel(cfg.name, cfg.max_output_tokens, give_up_quickly=cfg.fallback is not None)
    return OfflineIntakeModel()
