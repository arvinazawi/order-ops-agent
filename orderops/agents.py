"""The agents. Each one is a plain function that reads the shared state and
returns only the keys it changes. LangGraph merges those updates."""

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import config, guardrails
from .llm import LLM
from .repository import OrderRepository, now_iso
from .retrieval import Retriever

# ---------------- prompts ----------------

SUPERVISOR_PROMPT = """You route questions from Contoso order support staff.
Pick every intent that applies:
- "policy": the question asks what the rules are (returns, refunds, shipping, cancellation, damaged items, retries).
- "order": the question is about a specific order's status, details or history.
- "action": the user asks to DO something to an order: retry a failed order, or open a support ticket.
Extract the order ID exactly as written (format ORD-1234), or null.
action is "retry_order", "create_ticket" or "none".
Never invent an order ID. Return JSON only."""

PLAN_SCHEMA = {
    "name": "route_plan",
    "schema": {
        "type": "object",
        "properties": {
            "intents": {
                "type": "array",
                "items": {"type": "string", "enum": ["policy", "order", "action"]},
            },
            "order_id": {"type": ["string", "null"]},
            "action": {"type": "string", "enum": ["none", "retry_order", "create_ticket"]},
            "reason": {"type": "string"},
        },
        "required": ["intents", "order_id", "action", "reason"],
        "additionalProperties": False,
    },
}

POLICY_PROMPT = """You are an order operations assistant for Contoso support staff.
Answer ONLY using the policy text provided in the context.
If the context does not contain the answer, say you don't know and suggest escalating.
Always cite the policy section number (for example: Section 1.2)."""

COMPOSER_PROMPT = """You write the final reply for a Contoso support agent.
Use ONLY the facts given: the policy answer, the order record, and the action result.
Rules:
- Lead with what the agent most needs to know about this order.
- Keep policy citations exactly as given (for example: Section 1.2).
- Cite a policy section ONLY if it appears in the policy answer. If there is no policy answer, cite no sections and do not describe policy.
- If an action is pending approval, say clearly that nothing has been done yet and a human must approve it.
- If an action was refused, say why, using the reason given.
- Never invent order details, dates or policy.
- Be brief: at most 6 short sentences."""


# ---------------- helpers ----------------

def _step(name, started, tokens_in=0, tokens_out=0, **detail):
    return {
        "step": name,
        "ms": round((time.perf_counter() - started) * 1000),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        **detail,
    }


def _order_summary(order: dict) -> dict:
    """Only the fields the model needs. Less text in = fewer tokens and less to misread."""
    keep = [
        "id", "status", "customerName", "placedAt", "promisedDate", "deliveredAt",
        "carrier", "trackingStatus", "failureReason", "retryCount", "openTicketId", "total",
    ]
    summary = {k: order[k] for k in keep if order.get(k) is not None}
    summary["recentEvents"] = order.get("events", [])[-3:]
    return summary


# ---------------- agents ----------------

def make_agents(llm: LLM, retriever: Retriever, repo: OrderRepository):

    def supervisor(state):
        started = time.perf_counter()
        question = state["question"]
        result = llm.complete(SUPERVISOR_PROMPT, question, json_schema=PLAN_SCHEMA, max_output_tokens=150)
        try:
            raw = result.as_json()
        except (json.JSONDecodeError, TypeError):
            raw = {"intents": ["policy"], "order_id": None, "action": "none", "reason": "unparseable plan"}
        plan, notes = guardrails.validate_plan(raw, question)
        return {
            "plan": plan,
            "notes": notes,
            "trace": [_step("supervisor", started, result.input_tokens, result.output_tokens,
                            route=plan["intents"], order_id=plan["order_id"], action=plan["action"])],
        }

    def policy_agent(state):
        started = time.perf_counter()
        chunks = retriever.retrieve(state["question"])
        context = "\n\n---\n\n".join(chunks)
        result = llm.complete(
            POLICY_PROMPT, f"Context:\n{context}\n\nQuestion: {state['question']}", max_output_tokens=400
        )
        return {
            "outputs": {"policy": result.text},
            "trace": [_step("policy_agent", started, result.input_tokens, result.output_tokens,
                            chunks=len(chunks))],
        }

    def orders_agent(state):
        # No model call: a database read does not need an LLM.
        started = time.perf_counter()
        order_id = state["plan"]["order_id"]
        if not order_id:
            out = {"found": False, "message": "No order ID was given. Ask for one in the form ORD-1234."}
        else:
            order = repo.get_order(order_id)
            out = {"found": bool(order), "order_id": order_id}
            if order:
                out["order"] = _order_summary(order)
            else:
                out["message"] = f"No order {order_id} exists."
        return {
            "outputs": {"orders": out},
            "trace": [_step("orders_agent", started, found=out["found"])],
        }

    def actions_agent(state):
        # The model only asked for the action. Code decides if it is allowed,
        # and a human approves before anything changes.
        started = time.perf_counter()
        plan = state["plan"]
        order = repo.get_order(plan["order_id"]) if plan["order_id"] else None
        allowed, reason = guardrails.check_action(plan["action"], order)
        out = {"action": plan["action"], "allowed": allowed, "reason": reason}
        pending = None
        if allowed:
            expires = datetime.now(timezone.utc) + timedelta(minutes=config.APPROVAL_TTL_MINUTES)
            doc = repo.create_action({
                "id": f"ACT-{uuid.uuid4().hex[:8].upper()}",
                "orderId": plan["order_id"],
                "type": plan["action"],
                "status": "pending_approval",
                "requestedAt": now_iso(),
                "expiresAt": expires.isoformat(timespec="seconds"),
                "request": state["question"][:500],
                "ruleCheck": reason,
            })
            pending = {"id": doc["id"], "orderId": doc["orderId"], "type": doc["type"],
                       "expiresAt": doc["expiresAt"]}
            out["pending_action_id"] = doc["id"]
        return {
            "outputs": {"action": out},
            "pending_action": pending,
            "trace": [_step("actions_agent", started, action=plan["action"], allowed=allowed)],
        }

    def composer(state):
        started = time.perf_counter()
        outputs = state.get("outputs", {})
        notes = state.get("notes", [])
        # Fast path: a pure policy question already has its final answer. Skip a model call.
        if set(outputs) == {"policy"} and not notes:
            return {"answer": outputs["policy"], "trace": [_step("composer", started, skipped=True)]}
        facts = {k: v for k, v in outputs.items()}
        if notes:
            facts["notes"] = notes
        prompt = (
            f"Support agent's question: {state['question']}\n\n"
            f"Facts (JSON):\n{json.dumps(facts, indent=2, default=str)}"
        )
        result = llm.complete(COMPOSER_PROMPT, prompt, max_output_tokens=350)
        return {
            "answer": result.text,
            "trace": [_step("composer", started, result.input_tokens, result.output_tokens)],
        }

    return {
        "supervisor": supervisor,
        "policy_agent": policy_agent,
        "orders_agent": orders_agent,
        "actions_agent": actions_agent,
        "composer": composer,
    }


# ---------------- human approval (runs outside the graph, in its own request) ----------------

def decide_action(repo: OrderRepository, action_id: str, order_id: str, decision: str, approver: str) -> dict:
    """Approve or reject a pending action. Returns a result dict with 'status' and 'message'."""
    action = repo.get_action(action_id, order_id)
    if not action:
        return {"status": "not_found", "message": "No such pending action."}
    if action["status"] != "pending_approval":
        return {"status": "already_decided", "message": f"This action is already {action['status']}."}
    if datetime.fromisoformat(action["expiresAt"]) < datetime.now(timezone.utc):
        action.update(status="expired", decidedAt=now_iso())
        repo.save_action(action)
        return {"status": "expired", "message": "The approval window has passed. Ask again."}

    if decision == "reject":
        action.update(status="rejected", decidedBy=approver, decidedAt=now_iso())
        repo.save_action(action)  # ConflictError here means someone else decided first
        return {"status": "rejected", "message": f"{action_id} rejected. Nothing was changed."}

    # Re-check the rules: the order may have changed since the action was proposed.
    order = repo.get_order(order_id)
    allowed, reason = guardrails.check_action(action["type"], order)
    if not allowed:
        action.update(status="blocked", decidedBy=approver, decidedAt=now_iso(), blockedReason=reason)
        repo.save_action(action)
        return {"status": "blocked", "message": reason}

    # Claim the action first, so a second approver gets a conflict instead of a double run.
    action.update(status="approved", decidedBy=approver, decidedAt=now_iso())
    action = repo.save_action(action)

    event = {"at": now_iso(), "by": approver, "actionId": action_id}
    if action["type"] == "retry_order":
        order["retryCount"] = order.get("retryCount", 0) + 1
        order["status"] = "retry_queued"
        event["type"] = f"retry_queued (attempt {order['retryCount']})"
        message = f"Order {order_id} queued for retry (attempt {order['retryCount']} of {config.MAX_RETRIES})."
    else:
        ticket_id = f"TCK-{uuid.uuid4().hex[:6].upper()}"
        order["openTicketId"] = ticket_id
        event["type"] = f"ticket_created {ticket_id}"
        message = f"Ticket {ticket_id} opened for order {order_id}."
    order.setdefault("events", []).append(event)
    repo.save_order(order)

    action.update(status="executed", executedAt=now_iso(), result=message)
    repo.save_action(action)
    return {"status": "executed", "message": message}
