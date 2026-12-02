"""Conversation memory around the graph.

Each browser tab sends a session ID. We keep the last few turns and the "active order"
in Cosmos DB, so follow-ups like "retry it" or "is that one risky?" work.
Only a short window is kept (config.SESSION_TURNS) and answers are trimmed, so memory
cannot grow the prompt without limit. Sessions expire after a day (container TTL).
"""

import re

from . import config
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


def ask(graph, repo, question: str, session_id: str | None = None) -> dict:
    session = _load(repo, session_id)
    result = run(graph, question, session)
    _save(repo, session, question, result)
    result["session"] = {"id": session_id, "active_order": session.get("activeOrderId")} if session else None
    return result


def ask_stream(graph, repo, question: str, session_id: str | None = None):
    session = _load(repo, session_id)
    for event in stream(graph, question, session):
        if event["type"] == "final":
            _save(repo, session, question, event)
            event["session"] = {"id": session_id, "active_order": session.get("activeOrderId")} if session else None
        yield event
