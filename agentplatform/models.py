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
from typing import Any, Protocol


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


class Model(Protocol):
    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep: ...


def estimate_tokens(obj: Any) -> int:
    text = obj if isinstance(obj, str) else json.dumps(obj, default=str)
    return max(1, len(text) // 4)


@dataclass
class ScriptedModel:
    steps: list[ToolCall | Final]
    tokens_per_step: int = 200
    _i: int = field(default=0, init=False)

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        action = self.steps[self._i] if self._i < len(self.steps) else Final("done")
        self._i += 1
        return ModelStep(action, self.tokens_per_step, 20)


class RunawayModel:
    """Never stops calling tools. Used to prove budgets end a run."""

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        return ModelStep(ToolCall("search_documents", {"query": "invoice"}), 1500, 100)


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class OfflineIntakeModel:
    """search -> read each new document -> extract a contact -> upsert -> summarize."""

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        in_tokens = estimate_tokens(messages)
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        task = next(m["content"] for m in messages if m["role"] == "user")

        if not tool_msgs:
            return ModelStep(ToolCall("search_documents", {"query": task}), in_tokens, 30)

        search = next((m for m in tool_msgs if m["tool"] == "search_documents"), None)
        results = (search["content"].get("results") or []) if search else []
        read_ids = {m["args"]["document_id"] for m in tool_msgs if m["tool"] == "read_document"}
        upserted = {m["args"]["source_document_id"] for m in tool_msgs if m["tool"] == "crm_upsert_contact"}

        last = tool_msgs[-1]
        if last["tool"] == "read_document" and last["content"].get("status") == "ok":
            doc = last["content"]["document"]
            if doc["id"] not in upserted:
                email = EMAIL_RE.search(doc["body"])
                name = re.search(r"(?im)^\s*contact:\s*(.+)$", doc["body"])
                company = re.search(r"(?im)^\s*company:\s*(.+)$", doc["body"])
                if email and name:
                    return ModelStep(ToolCall("crm_upsert_contact", {
                        "name": name.group(1).strip(), "email": email.group(0),
                        "company": company.group(1).strip() if company else None,
                        "source_document_id": doc["id"]}), in_tokens, 60)

        for r in results:
            if r["id"] not in read_ids:
                return ModelStep(ToolCall("read_document", {"document_id": r["id"]}), in_tokens, 25)

        n = sum(1 for m in tool_msgs if m["tool"] == "crm_upsert_contact"
                and m["content"].get("status") in {"created", "updated"})
        return ModelStep(Final(f"Processed {len(read_ids)} document(s); {n} contact(s) saved."),
                         in_tokens, 25)
