"""The agents. Each one is a plain function that reads the shared state and
returns only the keys it changes. LangGraph merges those updates."""

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import audit, config, guardrails, identity, risk
from .llm import LLM
from .repository import OrderRepository, now_iso
from .retrieval import Retriever

# ---------------- prompts ----------------

SUPERVISOR_PROMPT = """You route questions from Contoso order support staff to specialist agents.
Pick every intent that applies:
- "policy": what the rules are (refunds, retries, duplicates, cancellations, escalation).
  A general question about rules with no specific order (for example "two orders have the same ID,
  which is valid?") is policy only.
- "order": a specific order's status, details or history.
- "identity": whether the customer's identity details on an order check out (email, phone, address, location).
- "risk": whether an order looks suspicious or risky, or needs a risk review.
- "action": the user asks to DO something: retry a failed order, or open a support ticket.
order_id: the order the question is about, exactly as written (format ORD-1234). If the question says
"it", "that order" or similar, use the active order from the conversation. Otherwise null. Never invent one.
action: "retry_order", "create_ticket" or "none".
standalone_question: rewrite the question so it makes sense without the conversation
(replace "it" or "that" with what it refers to). If it already stands alone, copy it.
Return JSON only."""

PLAN_SCHEMA = {
    "name": "route_plan",
    "schema": {
        "type": "object",
        "properties": {
            "intents": {
                "type": "array",
                "items": {"type": "string", "enum": ["policy", "order", "identity", "risk", "action"]},
            },
            "order_id": {"type": ["string", "null"]},
            "action": {"type": "string", "enum": ["none", "retry_order", "create_ticket"]},
            "standalone_question": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["intents", "order_id", "action", "standalone_question", "reason"],
        "additionalProperties": False,
    },
}

POLICY_PROMPT = """You are an order operations assistant for Contoso support staff.
Answer ONLY using the policy text provided in the context.
If the context does not contain the answer, say the policy does not cover it and suggest escalating.
Always cite the policy section number (for example: Section 1.2)."""

COMPOSER_PROMPT = """You write the final reply for a Contoso support agent.
Use ONLY the facts given: the policy answer, the order record, the identity check, the risk review and the action result.
Rules:
- Lead with what the agent most needs to know about this order.
- Keep policy citations exactly as given (for example: Section 1.2).
- Cite a policy section ONLY if it appears in the policy answer or the action result. Never add others.
- If a risk review is given, state the level and the main reasons in plain words. It is a rules screen, not a fraud verdict.
- If an identity check is given, state the verdict and which checks failed. It is a consistency check on demo data, not identity verification.
- If an action is pending approval, say clearly that nothing has been done yet and a human must approve it.
- If an action was refused, say why, using the reason given.
- Never invent order details, dates or policy.
- Be brief: at most 6 short sentences."""


PROMPT_VERSIONS = {}  # filled below; recorded in the audit trail with every AI answer

# ---------------- helpers ----------------

def _step(name, started, tokens_in=0, tokens_out=0, **detail):
    return {
        "step": name,
        "ms": round((time.perf_counter() - started) * 1000),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        **detail,
    }


def order_summary(order: dict) -> dict:
    """Only the fields the model needs. Less text in = fewer tokens and less to misread."""
    keep = [
        "id", "status", "customerName", "placedAt", "promisedDate", "deliveredAt", "carrier",
        "trackingStatus", "shippingMethod", "failureReason", "retryCount", "paymentRefunded",
        "openTicketId", "total",
    ]
    summary = {k: order[k] for k in keep if order.get(k) is not None}
    summary["recentEvents"] = order.get("events", [])[-3:]
    return summary


def _history_text(history: list[dict]) -> str:
    if not history:
        return ""
    lines = [f"- Q: {t['q']}\n  A: {t['a']}" for t in history]
    return "Conversation so far (oldest first):\n" + "\n".join(lines)


# ---------------- agents ----------------

def make_agents(llm: LLM, retriever: Retriever, repo: OrderRepository):

    def supervisor(state):
        started = time.perf_counter()
        question = state["question"]
        active = state.get("active_order")
        context = _history_text(state.get("history", []))
        prompt = (f"{context}\nActive order: {active or 'none'}\n\n" if context or active else "") + \
            f"Question: {question}"
        result = llm.complete(SUPERVISOR_PROMPT, prompt, json_schema=PLAN_SCHEMA, max_output_tokens=200)
        try:
            raw = result.as_json()
        except (json.JSONDecodeError, TypeError):
            raw = {"intents": ["policy"], "order_id": None, "action": "none", "reason": "unparseable plan"}
        plan, notes = guardrails.validate_plan(raw, question, active)
        return {
            "plan": plan,
            "notes": notes,
            "trace": [_step("supervisor", started, result.input_tokens, result.output_tokens,
                            route=plan["intents"], order_id=plan["order_id"], action=plan["action"],
                            rewritten=plan["standalone_question"] != question)],
        }

    def policy_agent(state):
        started = time.perf_counter()
        q = state["plan"]["standalone_question"]  # follow-ups are rewritten, so search sees the full question
        chunks = retriever.retrieve(q)
        context = "\n\n---\n\n".join(chunks)
        result = llm.complete(POLICY_PROMPT, f"Context:\n{context}\n\nQuestion: {q}", max_output_tokens=400)
        return {
            "outputs": {"policy": result.text},
            "trace": [_step("policy_agent", started, result.input_tokens, result.output_tokens,
                            chunks=len(chunks))],
        }

    def orders_agent(state):
        # No model call: a database read does not need an LLM.
        started = time.perf_counter()
        order_id = state["plan"]["order_id"]
        order = None
        if not order_id:
            out = {"found": False, "message": "No order ID was given. Ask for one in the form ORD-1234."}
        else:
            order = repo.get_order(order_id)
            out = {"found": bool(order), "order_id": order_id}
            if order:
                out["order"] = order_summary(order)
            else:
                out["message"] = f"No order {order_id} exists."
        return {
            "outputs": {"orders": out},
            "order_record": order,
            "trace": [_step("orders_agent", started, found=out["found"])],
        }

    def identity_agent(state):
        # Consistency checks in code; the composer explains them.
        started = time.perf_counter()
        order = state.get("order_record")
        out = identity.check(order) if order else {"verdict": "unknown", "message": "No order to check."}
        return {
            "outputs": {"identity": out},
            "trace": [_step("identity_agent", started, verdict=out.get("verdict"))],
        }

    def risk_agent(state):
        # Rules score in code: reproducible and explainable. The composer turns it into words.
        started = time.perf_counter()
        order = state.get("order_record")
        out = risk.assess(order) if order else {"level": "unknown", "message": "No order to review."}
        return {
            "outputs": {"risk": out},
            "trace": [_step("risk_agent", started, level=out.get("level"), score=out.get("score"))],
        }

    def actions_agent(state):
        # The model only asked for the action. Code decides if it is allowed,
        # and a human approves before anything changes.
        started = time.perf_counter()
        plan = state["plan"]
        order = state.get("order_record")
        allowed, reason, extra = guardrails.check_action(plan["action"], order)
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
                **({"priority": extra["priority"], "team": extra["team"]} if "priority" in extra else {}),
            })
            pending = {k: doc.get(k) for k in ("id", "orderId", "type", "expiresAt", "priority", "team", "ruleCheck")}
            out["pending_action_id"] = doc["id"]
        audit.record(repo, plan["order_id"], kind="action_proposed" if allowed else "action_refused",
                     actor="support user (via agent)", agent="actions_agent", outcome=plan["action"],
                     reason=reason, request=state["question"][:300],
                     actionId=(pending or {}).get("id"))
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
        facts = dict(outputs)
        if notes:
            facts["notes"] = notes
        recent = _history_text(state.get("history", [])[-2:])
        prompt = (
            (recent + "\n\n" if recent else "")
            + f"Support agent's question: {state['plan']['standalone_question']}\n\n"
            + f"Facts (JSON):\n{json.dumps(facts, indent=2, default=str)}"
        )
        result = llm.complete(COMPOSER_PROMPT, prompt, max_output_tokens=350)
        answer, tin, tout = result.text, result.input_tokens, result.output_tokens

        # Citation guard: every "Section x.y" in the reply must exist in the facts.
        facts_text = json.dumps(facts, default=str)
        bad = guardrails.unsupported_citations(answer, facts_text)
        check = "passed"
        if bad:
            retry = llm.complete(
                COMPOSER_PROMPT,
                prompt + f"\n\nYour previous reply cited {', '.join(sorted(bad))}, which is not in the facts. "
                         "Rewrite the reply without citing it.",
                max_output_tokens=350)
            tin, tout = tin + retry.input_tokens, tout + retry.output_tokens
            answer = retry.text
            still = guardrails.unsupported_citations(answer, facts_text)
            check = "fixed by retry" if not still else "removed in code"
            if still:
                answer = guardrails.strip_citations(answer, still)
        return {
            "answer": answer,
            "trace": [_step("composer", started, tin, tout, citation_check=check)],
        }

    return {
        "supervisor": supervisor,
        "policy_agent": policy_agent,
        "orders_agent": orders_agent,
        "identity_agent": identity_agent,
        "risk_agent": risk_agent,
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
        audit.record(repo, order_id, kind="action_rejected", actor=approver, agent="human approval",
                     outcome=action["type"], actionId=action_id)
        return {"status": "rejected", "message": f"{action_id} rejected. Nothing was changed."}

    # Re-check the rules: the order may have changed since the action was proposed.
    order = repo.get_order(order_id)
    allowed, reason, extra = guardrails.check_action(action["type"], order)
    if not allowed:
        action.update(status="blocked", decidedBy=approver, decidedAt=now_iso(), blockedReason=reason)
        repo.save_action(action)
        audit.record(repo, order_id, kind="action_blocked", actor=approver, agent="human approval",
                     outcome=action["type"], actionId=action_id, reason=reason)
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
        priority, team = extra.get("priority", "P3"), extra.get("team", "support")
        event["type"] = f"ticket_created {ticket_id} ({priority}, {team})"
        message = f"Ticket {ticket_id} opened for order {order_id}: {priority}, routed to {team}."
    order.setdefault("events", []).append(event)
    repo.save_order(order)

    action.update(status="executed", executedAt=now_iso(), result=message)
    repo.save_action(action)
    audit.record(repo, order_id, kind="action_executed", actor=approver, agent="human approval",
                 outcome=action["type"], actionId=action_id, result=message)
    return {"status": "executed", "message": message, "order": order_summary(order)}


PROMPT_VERSIONS.update({
    "supervisor": audit.prompt_version(SUPERVISOR_PROMPT),
    "policy": audit.prompt_version(POLICY_PROMPT),
    "composer": audit.prompt_version(COMPOSER_PROMPT),
})
