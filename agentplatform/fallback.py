"""Fixed rules that finish an intake run when the model is down (ADR 0018).

They propose steps through the same interface as a model, so policy, validation, budgets and the audit
log treat them the same. They pick up from the transcript, wherever the model stopped.

Rules can't read, so they can't tell that a note below the form replaces the contact, or that the sender is
closing an account. They save only from a plain form: every line labeled, one contact, one email. A document
with anything else in it is left for the person who reviews the run.
"""

from __future__ import annotations

import re

from .models import EMAIL_RE, Final, Model, ModelStep, ToolCall

NAME = "fixed rules"
REASON = "the model was unavailable, so fixed rules finished this run"  # shown on the run and in the review queue
SAVED = {"created", "updated"}


HEADING = re.compile(r"(new )?(dealer|supplier|vendor|carrier|customer) (application|onboarding|registration)( form)?",
                     re.I)
LINE = re.compile(r"([A-Za-z][A-Za-z /-]{0,30}?)[ \t]*:(.*)")
FREE_TEXT = re.compile(r"note|comment|message|remark|correction|update|instruction|request", re.I)


def extract(body: str) -> dict | None:
    """The contact on a plain form, or None if there's anything here that would need reading."""
    fields: dict[str, list[str]] = {}
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    for i, line in enumerate(lines):
        match = LINE.fullmatch(line)
        if match is None:
            if i == 0 and HEADING.fullmatch(line):
                continue
            return None
        label, value = " ".join(match[1].lower().split()), match[2].strip()
        if FREE_TEXT.search(label) or (label == "subject" and value and not HEADING.fullmatch(value)):
            return None
        fields.setdefault(label, []).append(value)
    names = fields.get("contact", []) + fields.get("contact name", [])
    emails = fields.get("email", []) + fields.get("e-mail", [])
    if len(names) != 1 or len(emails) != 1 or not names[0] or not EMAIL_RE.fullmatch(emails[0]):
        return None
    if EMAIL_RE.search(names[0]):
        return None
    companies = fields.get("company", [])
    return {"name": names[0], "email": emails[0], "company": (companies[0] or None) if len(companies) == 1 else None}


class IntakeRules:
    """search -> read each document -> save each contact it's sure of -> say what's left."""

    name = NAME

    def step(self, messages: list[dict], tools: list[dict]) -> ModelStep:
        return ModelStep(self._next(messages, tools), 0, 0)  # no model, so no tokens and no cost

    def _next(self, messages: list[dict], tools: list[dict]) -> ToolCall | Final:
        task = next(m["content"] for m in messages if m["role"] == "user")
        done = [m for m in messages if m["role"] == "tool"]
        write = next((t["name"] for t in tools if t.get("writes")), None)

        found = {r["id"]: None for m in done if m["tool"] == "search_documents"
                 for r in m["content"].get("results") or []}
        search = {"query": task}
        if not found and not _tried(done, "search_documents", search):
            return ToolCall("search_documents", search)
        docs = {m["content"]["document"]["id"]: m["content"]["document"] for m in done
                if m["tool"] == "read_document" and m["content"].get("status") == "ok"}
        for doc_id in found:
            if doc_id not in docs and not _tried(done, "read_document", {"document_id": doc_id}):
                return ToolCall("read_document", {"document_id": doc_id})

        saved = {m["args"].get("source_document_id") for m in done
                 if m["tool"] == write and m["content"].get("status") in SAVED}
        for doc_id, doc in docs.items():
            contact = extract(doc["body"])
            if write is None or contact is None or doc_id in saved:
                continue
            args = {**contact, "source_document_id": doc_id}
            if not _tried(done, write, args):  # never twice, so this always ends
                return ToolCall(write, args)
        left = len(set(found) | set(docs)) - len(saved & (set(found) | set(docs)))
        return Final(f"The model was unavailable. Fixed rules finished: {len(saved)} document(s) saved, "
                     f"{left} left for a person.")


def _tried(done: list[dict], tool: str, args: dict) -> bool:
    return any(m["tool"] == tool and m["args"] == args for m in done)


RULES = {"document_intake": IntakeRules}


def for_agent(cfg, agent: str) -> Model | None:
    """The rules this client allows for this agent, if there are any."""
    return RULES[agent]() if cfg.model.fallback == "rules" and agent in RULES else None
