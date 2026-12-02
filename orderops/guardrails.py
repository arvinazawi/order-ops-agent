"""Checks done in code, before and after the model.

The model is probabilistic, so anything that must always be true is enforced here:
- the order ID the model extracted must really appear in the user's text
- an action needs an order ID
- business rules decide whether an action is allowed, not the model
"""

import re

from . import config

ORDER_ID_RE = re.compile(r"\bORD-\d{4,6}\b", re.IGNORECASE)
VALID_INTENTS = {"policy", "order", "action"}
VALID_ACTIONS = {"none", "retry_order", "create_ticket"}


def check_question(question: str) -> str | None:
    """Return an error message, or None if the question is acceptable."""
    if not question or not question.strip():
        return "The 'question' field is required."
    if len(question) > config.MAX_QUESTION_CHARS:
        return f"Questions are limited to {config.MAX_QUESTION_CHARS} characters."
    return None


def find_order_ids(text: str) -> list[str]:
    return [m.upper() for m in ORDER_ID_RE.findall(text)]


def validate_plan(raw: dict, question: str) -> tuple[dict, list[str]]:
    """Clean up the supervisor's plan. Returns (plan, notes) where notes explain fixes."""
    notes = []
    intents = [i for i in raw.get("intents", []) if i in VALID_INTENTS]
    action = raw.get("action") if raw.get("action") in VALID_ACTIONS else "none"

    ids_in_text = find_order_ids(question)
    order_id = (raw.get("order_id") or "").upper() or None
    if order_id and order_id not in ids_in_text:
        notes.append(f"Dropped order ID {order_id}: it is not in the question.")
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
    if "action" in intents and "order" not in intents:
        intents.append("order")  # an action always needs the order's current data
    if not intents:
        intents = ["policy"]

    order = ["policy", "order", "action"]
    plan = {
        "intents": sorted(set(intents), key=order.index),
        "order_id": order_id,
        "action": action,
        "reason": str(raw.get("reason", ""))[:200],
    }
    return plan, notes


def check_action(action: str, order: dict | None) -> tuple[bool, str]:
    """Business rules for actions. Run when the action is proposed AND again when
    it is approved, because the order may have changed in between."""
    if order is None:
        return False, "Order not found."
    if action == "retry_order":
        if order.get("status") != "failed":
            return False, f"Only failed orders can be retried; this order is '{order.get('status')}'."
        retries = order.get("retryCount", 0)
        if retries >= config.MAX_RETRIES:
            return False, (
                f"This order has already been retried {retries} times "
                f"(limit {config.MAX_RETRIES}). It needs a support ticket instead."
            )
        return True, f"Retry {retries + 1} of {config.MAX_RETRIES}."
    if action == "create_ticket":
        if order.get("openTicketId"):
            return False, f"Ticket {order['openTicketId']} is already open for this order."
        return True, "No open ticket for this order."
    return False, f"Unknown action '{action}'."
