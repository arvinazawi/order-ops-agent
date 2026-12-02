import pytest

from orderops import guardrails
from orderops.agents import decide_action
from orderops.graph import build_graph, run
from orderops.repository import ConflictError
from tests.fakes import FakeLLM, FakeRetriever, seeded_repo


def make(plan_override=None):
    llm, retriever, repo = FakeLLM(plan_override), FakeRetriever(), seeded_repo()
    return build_graph(llm, retriever, repo), llm, retriever, repo


def steps(result):
    return [s["step"] for s in result["trace"]]


# ---------- routing ----------

def test_policy_only_skips_orders_and_composer_model_call():
    graph, llm, retriever, _ = make()
    r = run(graph, "How long does a refund take?")
    assert r["route"]["intents"] == ["policy"]
    assert steps(r) == ["supervisor", "policy_agent", "composer"]
    assert r["answer"].startswith("Refunds take")
    assert len(llm.calls) == 2  # supervisor + policy; composer fast path used no model
    assert r["usage"]["llm_calls"] == 2


def test_order_only_does_not_touch_search():
    graph, _, retriever, _ = make()
    r = run(graph, "What is the status of ORD-1002?")
    assert r["route"]["intents"] == ["order"]
    assert retriever.calls == 0
    assert "policy_agent" not in steps(r)


def test_combined_question_fans_out_in_parallel():
    graph, _, retriever, _ = make()
    r = run(graph, "ORD-1002 is late, can I refund the shipping fee?")
    assert r["route"]["intents"] == ["policy", "order"]
    # both branches ran in the same super-step, composer ran once after both
    assert set(steps(r)[1:3]) == {"policy_agent", "orders_agent"}
    assert steps(r).count("composer") == 1
    assert retriever.calls == 1


def test_composer_waits_for_longer_branch():
    graph, _, _, _ = make()
    r = run(graph, "How many retries are allowed? Please retry ORD-1003")
    s = steps(r)
    assert s[-1] == "composer" and s.count("composer") == 1
    assert s.index("actions_agent") < s.index("composer")


# ---------- guardrails ----------

def test_made_up_order_id_is_dropped():
    graph, *_ = make(plan_override={"intents": ["order"], "order_id": "ORD-9999",
                                    "action": "none", "reason": "x"})
    r = run(graph, "What's going on with my customer's order?")
    assert r["route"]["order_id"] is None


def test_action_without_order_id_is_not_proposed():
    plan, notes = guardrails.validate_plan(
        {"intents": ["action"], "order_id": None, "action": "retry_order", "reason": ""}, "retry it please")
    assert plan["action"] == "none" and "action" not in plan["intents"]
    assert notes


def test_bad_json_from_model_falls_back_to_policy():
    class BrokenLLM(FakeLLM):
        def complete(self, instructions, prompt, json_schema=None, max_output_tokens=600):
            from orderops.llm import LLMResult
            if json_schema:
                return LLMResult("not json", 10, 5)
            return super().complete(instructions, prompt, json_schema, max_output_tokens)

    graph = build_graph(BrokenLLM(), FakeRetriever(), seeded_repo())
    r = run(graph, "How long does a refund take?")
    assert r["route"]["intents"] == ["policy"]


def test_question_length_limit():
    assert guardrails.check_question("x" * 1001)
    assert guardrails.check_question("   ")
    assert guardrails.check_question("normal question") is None


# ---------- actions and human approval ----------

def test_retry_failed_order_creates_pending_action_but_changes_nothing():
    graph, _, _, repo = make()
    r = run(graph, "Please retry ORD-1003")
    assert r["pending_action"]["type"] == "retry_order"
    assert repo.get_order("ORD-1003")["status"] == "failed"  # nothing executed yet


def test_retry_blocked_when_limit_reached():
    graph, _, _, repo = make()
    r = run(graph, "Retry ORD-1004 again")
    assert r["pending_action"] is None
    assert any(s["step"] == "actions_agent" and s["allowed"] is False for s in r["trace"])


def test_retry_blocked_for_delivered_order():
    ok, reason = guardrails.check_action("retry_order", {"status": "delivered"})
    assert not ok and "failed" in reason


def test_ticket_blocked_when_one_is_open():
    graph, _, _, _ = make()
    r = run(graph, "Open a ticket for ORD-1007")
    assert r["pending_action"] is None


def test_approve_executes_once():
    graph, _, _, repo = make()
    r = run(graph, "Please retry ORD-1003")
    act = r["pending_action"]
    res = decide_action(repo, act["id"], act["orderId"], "approve", "lead@contoso.test")
    assert res["status"] == "executed"
    order = repo.get_order("ORD-1003")
    assert order["status"] == "retry_queued" and order["retryCount"] == 1
    again = decide_action(repo, act["id"], act["orderId"], "approve", "lead@contoso.test")
    assert again["status"] == "already_decided"
    assert repo.get_order("ORD-1003")["retryCount"] == 1


def test_reject_changes_nothing():
    graph, _, _, repo = make()
    act = run(graph, "Open a ticket for ORD-1002")["pending_action"]
    res = decide_action(repo, act["id"], act["orderId"], "reject", "lead@contoso.test")
    assert res["status"] == "rejected"
    assert repo.get_order("ORD-1002")["openTicketId"] is None


def test_rules_rechecked_at_approval_time():
    graph, _, _, repo = make()
    act = run(graph, "Open a ticket for ORD-1002")["pending_action"]
    order = repo.get_order("ORD-1002")
    order["openTicketId"] = "TCK-OTHER"  # someone opened a ticket meanwhile
    repo.save_order(order)
    res = decide_action(repo, act["id"], act["orderId"], "approve", "lead@contoso.test")
    assert res["status"] == "blocked"


def test_stale_write_raises_conflict():
    repo = seeded_repo()
    a, b = repo.get_order("ORD-1001"), repo.get_order("ORD-1001")
    repo.save_order(a)
    with pytest.raises(ConflictError):
        repo.save_order(b)


def test_trace_and_usage_reported():
    graph, *_ = make()
    r = run(graph, "ORD-1002 is late, can I refund the shipping fee?")
    assert r["usage"]["input_tokens"] > 0
    assert r["usage"]["est_cost_usd"] > 0
    assert all("ms" in s for s in r["trace"])
