"""Plain words for what the platform records, used by the pages only.

The log keeps its own terms. These say the same thing to someone who has never read the code, and never
say more than the event they describe: an event whose content is hidden gets no content here either.
"""

from __future__ import annotations

STATUS = {"completed": "Completed", "needs_review": "Needs review", "stopped_budget": "Stopped at limit",
          "failed": "Failed", "running": "Running"}
BASIS = {"measured": "Measured", "entered": "Entered by a person", "assumed": "Estimate", "simulated": "Simulated"}
AGENTS = {"document_intake": "Document intake", "context_lookup": "Record lookup"}
REASONS = {  # what a run's stop reason means: a headline, and what the platform did about it
    "a proposed write failed validation": (
        "The agent proposed something the document doesn't support",
        "Code checks every contact against its source document before saving. This one failed the check, so it "
        "wasn't saved."),
    "agent tried to set tenant or identity": (
        "The agent tried to choose a company or a user",
        "Only the signed-in user decides whose data a run may touch. Policy blocked the step. It reached nothing "
        "outside this company."),
    "a tool tried a blocked action in the sandbox": (
        "A tool tried something it isn't allowed to do", "The sandbox stopped it."),
    "the model was unavailable, so fixed rules finished this run": (
        "Fixed rules finished this run, not the AI model",
        "The model didn't answer, so simple rules took over. Check anything they saved."),
}


def label(value: str, table: dict[str, str]) -> str:
    return table.get(value) or value.replace("_", " ").capitalize()


def reasons(stop_reason: str | None) -> list[tuple[str, str]]:
    """One headline and explanation for each reason a run was flagged. Unknown ones are shown as logged."""
    parts = [p.strip() for p in (stop_reason or "").split(";") if p.strip()]
    return [REASONS.get(p, (p[:1].upper() + p[1:], "")) for p in parts]


def step(e: dict) -> dict | None:
    """One line of a run's story: title, text, and what was decided. None for events the story leaves out."""
    kind, hidden = e["event_type"], e["content_hidden"]
    result, args = e["result"] or {}, e["input"] or {}
    if kind == "model_step":  # every step the model proposes shows up as the action that follows
        return None
    if kind == "run_started":
        return _line(f"{e['user_id']} started the agent", "" if hidden else f"Task: {args.get('task', '')}")
    if kind == "run_ended":
        text = "" if hidden else e["reason"] or result.get("output") or ""
        return _line("The run ended", text[:1].upper() + text[1:])
    if kind == "model_fallback":
        return _line("The AI model didn't answer, so fixed rules took over", e["reason"] or "")
    if kind == "run_reviewed":
        verdict = {"approved": "accepted", "rejected": "rejected"}.get(result.get("review"), "reviewed")
        return _line(f"{e['user_id']} {verdict} the outcome" if not hidden else f"{e['user_id']} reviewed the run",
                     e["reason"] or "")
    if kind == "run_corrected":
        return _line(f"{e['user_id']} said what it should have saved", "")
    if kind == "tool_call":
        return _tool(e, result, args)
    return _line(kind.replace("_", " ").capitalize(), e["reason"] or "")


def _line(title: str, text: str, outcome: str | None = None, css: str = "") -> dict:
    return {"title": title, "text": text, "outcome": outcome, "css": css}


def _tool(e: dict, result: dict, args: dict) -> dict:
    tool, hidden = e["tool"] or "a tool", e["content_hidden"]
    done, tried = {
        "search_documents": ("Searched the company's documents", "Tried to search documents"),
        "read_document": ("Read a document", "Tried to read a document"),
        "crm_upsert_contact": ("Saved the contact", "Tried to save a contact"),
        "get_entity": ("Looked up a record", "Tried to look up a record"),
    }.get(tool, (f"Used {tool}", f"Tried to use {tool}"))
    if e["decision"] == "deny":
        return _line(tried, "" if hidden else f"Policy: {e['reason']}.", "Blocked", "deny")
    if hidden:
        return _line(tried, "", "Allowed", "allow")
    status = result.get("status")
    if status == "validation_failed":
        return _line(tried, f"The check refused it: {result.get('reason')}. Nothing was saved.", "Refused", "deny")
    if status in ("stopped", "error", "blocked"):
        return _line(tried, str(result.get("reason") or ""), "Stopped", "deny")
    if status == "not_found":
        return _line(tried, "Nothing by that id is visible to this user.", "Allowed", "allow")
    text = ""
    if tool == "search_documents":
        n = len(result.get("results") or [])
        text = f"Found {n} document{'' if n == 1 else 's'}."
    elif tool == "read_document":
        text = (result.get("document") or {}).get("title", "")
    elif status in ("created", "updated"):
        text = f"{args.get('name')}, {args.get('email')}. Checked against the document first."
    return _line(done, text, "Allowed", "allow")
