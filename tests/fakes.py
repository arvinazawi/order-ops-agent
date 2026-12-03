"""Test doubles: a scripted model and a retriever that returns fixed policy text."""

import json
import re
from pathlib import Path

from orderops.llm import LLMResult
from orderops.repository import InMemoryOrderRepository

DATA = Path(__file__).resolve().parent.parent / "data" / "orders.json"


def seeded_repo() -> InMemoryOrderRepository:
    return InMemoryOrderRepository(json.loads(DATA.read_text()))


class FakeRetriever:
    def __init__(self):
        self.calls = 0

    def retrieve(self, question, top=3):
        self.calls += 1
        return ["Section 2.1 Refunds: refunds are paid within 5 to 7 business days."]


class FakeLLM:
    """Routes by keywords so tests are deterministic. `plan_override` lets a test
    simulate a model that returns a bad plan (for example a made-up order ID)."""

    def __init__(self, plan_override: dict | None = None):
        self.plan_override = plan_override
        self.calls = []

    def complete(self, instructions, prompt, json_schema=None, max_output_tokens=600):
        self.calls.append(instructions[:30])
        if json_schema:
            if self.plan_override is not None:
                return LLMResult(json.dumps(self.plan_override), 50, 20)
            # The supervisor prompt ends with "Question: ..."; route on that line only.
            q = prompt.rsplit("Question:", 1)[-1].lower()
            active = re.search(r"active order: (ord-\d+)", prompt.lower())
            intents, action = [], "none"
            if any(w in q for w in ["policy", "refund", "return", "how many", "can i"]):
                intents.append("policy")
            m = re.search(r"ord-\d+", q)
            oid = m.group(0).upper() if m else None
            if not oid and active and any(w in q for w in [" it", "that", "this order"]):
                oid = active.group(1).upper()
            if oid:
                intents.append("order")
            if "identity" in q:
                intents.append("identity")
            if any(w in q for w in ["risk", "suspicious"]):
                intents.append("risk")
            if "retry" in q and oid:
                action = "retry_order"
            if "ticket" in q and oid:
                action = "create_ticket"
            if action != "none":
                intents.append("action")
            return LLMResult(json.dumps({
                "intents": intents, "order_id": oid, "action": action,
                "standalone_question": q.strip().replace(" it", f" {oid}") if oid else q.strip(),
                "reason": "fake"}), 50, 20)
        if instructions.startswith("You are an order operations"):
            return LLMResult("Refunds take 5 to 7 business days (Section 2.1).", 200, 30)
        return LLMResult("COMPOSED: " + prompt[:80], 300, 60)
