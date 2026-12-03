"""Decision audit trail.

Every decision about an order is written to the Cosmos DB "decisions" container
(partition key /orderId), so "why was this order held?" has a reproducible answer:
- what was decided, by which agent or person
- the inputs it used (signals, rule check)
- the rules version, and for AI steps the model and the prompt version
- how long it took

Audit writes never break the main request: a failed write is logged, not raised.
"""

import hashlib
import logging
import os
import uuid

from . import config
from .repository import now_iso


def prompt_version(prompt: str) -> str:
    """Short hash of the prompt text: changes whenever the prompt changes."""
    return "p-" + hashlib.sha256(prompt.encode()).hexdigest()[:8]


def model_name() -> str:
    return os.environ.get("CHAT_DEPLOYMENT", "chat")


def record(repo, order_id: str, kind: str, actor: str, agent: str, outcome: str, **detail) -> dict | None:
    if not order_id:
        return None
    doc = {
        "id": detail.pop("id", None) or f"AUD-{uuid.uuid4().hex[:10].upper()}",
        "orderId": order_id,
        "kind": kind,
        "at": detail.pop("at", None) or now_iso(precise=True),
        "actor": actor,
        "agent": agent,
        "outcome": outcome,
        "rulesVersion": config.RULES_VERSION,
        **detail,
    }
    try:
        repo.add_decision(doc)
    except Exception:  # audit must not take the service down
        logging.exception("audit write failed for %s", order_id)
    return doc
