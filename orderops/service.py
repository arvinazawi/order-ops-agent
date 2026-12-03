"""Conversation memory around the graph.

Each browser tab sends a session ID. We keep the last few turns and the "active order"
in Cosmos DB, so follow-ups like "retry it" or "is that one risky?" work.
Only a short window is kept (config.SESSION_TURNS) and answers are trimmed, so memory
cannot grow the prompt without limit. Sessions expire after a day (container TTL).
"""

import re

from . import audit, config
from .graph import run, stream
from .repository import now_iso

SESSION_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def _load(repo, session_id):
    if not session_id or not SESSION_RE.match(session_id):
        return None
    return repo.get_session(session_id) or {"id": session_id, "turns": [], "activeOrderId": None}


def _save(repo, session, question, result):
    if session is None:
        return
    order_id = (result.get("route") or {}).get("order_id")
    if order_id:
        session["activeOrderId"] = order_id
    session["turns"] = (session.get("turns", []) + [{
        "q": question[:300],
        "a": (result.get("answer") or "")[:300],
        "order_id": order_id,
        "at": now_iso(),
    }])[-config.SESSION_TURNS:]
    session["updatedAt"] = now_iso()
    repo.save_session(session)


def _audit_answer(repo, question, result):
    """Record what the agent told the user about an order, and which prompt and model produced it."""
    from .agents import PROMPT_VERSIONS

    route = result.get("route") or {}
    composer = next((s for s in result.get("trace", []) if s["step"] == "composer"), {})
    audit.record(repo, route.get("order_id"), kind="agent_answer", actor="support user", agent="orchestrator",
                 outcome=",".join(route.get("intents", [])), question=question[:300],
                 answer=(result.get("answer") or "")[:600], model=audit.model_name(),
                 promptVersions=PROMPT_VERSIONS, citationCheck=composer.get("citation_check"),
                 tokens=result.get("usage", {}).get("input_tokens", 0) + result.get("usage", {}).get("output_tokens", 0),
                 latencyMs=result.get("latency_ms"))


def ask(graph, repo, question: str, session_id: str | None = None) -> dict:
    session = _load(repo, session_id)
    result = run(graph, question, session)
    _save(repo, session, question, result)
    _audit_answer(repo, question, result)
    result["session"] = {"id": session_id, "active_order": session.get("activeOrderId")} if session else None
    return result


def ask_stream(graph, repo, question: str, session_id: str | None = None):
    session = _load(repo, session_id)
    for event in stream(graph, question, session):
        if event["type"] == "final":
            _save(repo, session, question, event)
            _audit_answer(repo, question, event)
            event["session"] = {"id": session_id, "active_order": session.get("activeOrderId")} if session else None
        yield event
