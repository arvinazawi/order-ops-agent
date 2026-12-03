"""Checks done in code, before and after the model.

The model is probabilistic, so anything that must always be true is enforced here:
- the order ID the model picked must be in the user's text or the conversation's active order
- an action needs an order ID
- business rules (from the policy document) decide whether an action is allowed, not the model
"""

import re

from . import config, risk

ORDER_ID_RE = re.compile(r"\bORD-\d{4,6}\b", re.IGNORECASE)
VALID_INTENTS = ["policy", "order", "identity", "risk", "action"]
VALID_ACTIONS = {"none", "retry_order", "create_ticket"}


def check_question(question: str) -> str | None:
    """Return an error message, or None if the question is acceptable."""
    if not question or not question.strip():
        return "The 'question' field is required."
    if len(question) > config.MAX_QUESTION_CHARS:
        return f"Questions are limited to {config.MAX_QUESTION_CHARS} characters."
    return None


def find_order_ids(text: str) -> list[str]:
    return [m.upper() for m in ORDER_ID_RE.findall(text or "")]


def validate_plan(raw: dict, question: str, active_order: str | None = None) -> tuple[dict, list[str]]:
    """Clean up the supervisor's plan. Returns (plan, notes) where notes explain fixes."""
    notes = []
    intents = [i for i in raw.get("intents", []) if i in VALID_INTENTS]
    action = raw.get("action") if raw.get("action") in VALID_ACTIONS else "none"

    ids_in_text = find_order_ids(question)
    allowed = set(ids_in_text) | ({active_order} if active_order else set())
    order_id = (raw.get("order_id") or "").upper() or None
    if order_id and order_id not in allowed:
        notes.append(f"Dropped order ID {order_id}: it is not in the question or the conversation.")
        order_id = None
    if not order_id and ids_in_text:
        order_id = ids_in_text[0]

    if action != "none" and "action" not in intents:
        intents.append("action")
    if "action" in intents and action == "none":
        intents.remove("action")
    if "action" in intents and not order_id:
        notes.append("An action needs an order ID, so no action was proposed.")
        intents.remove("action")
        action = "none"
        if "order" not in intents:
            intents.append("order")
    if {"action", "risk", "identity"} & set(intents) and "order" not in intents:
        intents.append("order")  # these agents always need the order's current data
    if not intents:
        intents = ["policy"]

    standalone = str(raw.get("standalone_question") or question).strip()[: config.MAX_QUESTION_CHARS]
    plan = {
        "intents": sorted(set(intents), key=VALID_INTENTS.index),
        "order_id": order_id,
        "action": action,
        "standalone_question": standalone,
        "reason": str(raw.get("reason", ""))[:200],
    }
    return plan, notes


def check_action(action: str, order: dict | None) -> tuple[bool, str, dict]:
    """Business rules for actions, taken from the policy document. Run when the action
    is proposed AND again when it is approved, because the order may have changed.
    Returns (allowed, reason, extra) where extra carries details such as ticket priority."""
    if order is None:
        return False, "Order not found.", {}
    if action == "retry_order":
        if order.get("status") != "failed":
            return False, f"Only failed orders can be retried; this order is '{order.get('status')}'.", {}
        if order.get("paymentRefunded"):
            return False, "The payment was already refunded, so the order must not be retried (Section 2.4).", {}
        retries = order.get("retryCount", 0)
        if retries >= config.MAX_RETRIES:
            return False, (
                f"This order has already been retried {retries} times (limit {config.MAX_RETRIES}, Section 2.2). "
                "Open a Priority 2 ticket with the integration team instead (Section 2.3)."
            ), {}
        r = risk.assess(order)
        if r["level"] == "high":
            return False, (
                f"Risk score {r['score']} is high, so a retry needs a manual risk review first. "
                "Open a ticket instead."
            ), {"risk": r}
        return True, f"Retry {retries + 1} of {config.MAX_RETRIES} (Section 2.2); payment not refunded (Section 2.4).", {}
    if action == "create_ticket":
        if order.get("openTicketId"):
            return False, f"Ticket {order['openTicketId']} is already open for this order.", {}
        exhausted = order.get("status") == "failed" and order.get("retryCount", 0) >= config.MAX_RETRIES
        if exhausted:
            return True, "Retries are used up, so this is a Priority 2 ticket for the integration team (Section 2.3).", \
                {"priority": "P2", "team": "integration"}
        if risk.assess(order)["level"] == "high":
            return True, "High-risk order: ticket goes to the risk review queue.", {"priority": "P2", "team": "risk-review"}
        return True, "No open ticket for this order.", {"priority": "P3", "team": "support"}
    return False, f"Unknown action '{action}'.", {}


SECTION_RE = re.compile(r"\bSections?\s+(\d+\.\d+)", re.IGNORECASE)


def cited_sections(text: str) -> set[str]:
    return set(SECTION_RE.findall(text or ""))


def unsupported_citations(answer: str, facts_text: str) -> set[str]:
    """Sections the answer cites that appear nowhere in the facts the agents produced.
    A citation is only trusted if a policy answer or a rule check actually contained it."""
    return cited_sections(answer) - cited_sections(facts_text)


def strip_citations(answer: str, bad: set[str]) -> str:
    for sec in bad:
        answer = re.sub(rf"\s*\(?(?:according to|per|under|see)?\s*Section\s+{re.escape(sec)}\)?,?",
                        "", answer, flags=re.IGNORECASE)
    return answer.strip()
