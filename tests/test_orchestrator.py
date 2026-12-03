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
    assert set(steps(r)[1:3]) == {"policy_agent", "orders_agent"}  # same super-step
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
    r = run(graph, "Retry ORD-1004 again")  # already retried twice (Section 2.2)
    assert r["pending_action"] is None
    assert any(s["step"] == "actions_agent" and s["allowed"] is False for s in r["trace"])


def test_ticket_after_retries_exhausted_is_p2_integration():
    graph, _, _, repo = make()
    act = run(graph, "Open a ticket for ORD-1004")["pending_action"]
    assert act["priority"] == "P2" and act["team"] == "integration"  # Section 2.3
    res = decide_action(repo, act["id"], act["orderId"], "approve", "lead")
    assert "P2" in res["message"]


def test_retry_blocked_when_payment_refunded():
    ok, reason, _ = guardrails.check_action("retry_order", {"status": "failed", "retryCount": 1,
                                                            "paymentRefunded": True})
    assert not ok and "2.4" in reason


def test_retry_blocked_for_high_risk_order():
    graph, _, _, repo = make()
    r = run(graph, "Please retry ORD-1009")
    assert r["pending_action"] is None
    assert repo.get_order("ORD-1009")["status"] == "failed"


def test_retry_blocked_for_delivered_order():
    ok, reason, _ = guardrails.check_action("retry_order", {"status": "delivered"})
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


# ---------- risk agent ----------

def test_risk_question_routes_through_risk_agent():
    graph, *_ = make()
    r = run(graph, "Is ORD-1009 suspicious?")
    assert r["route"]["intents"] == ["order", "risk"]
    assert r["risk"]["level"] == "high" and r["risk"]["score"] >= 60
    assert steps(r) == ["supervisor", "orders_agent", "identity_agent", "risk_agent", "composer"]


def test_risk_scores_are_explained():
    from orderops import risk
    from tests.fakes import seeded_repo as sr
    out = risk.assess(sr().get_order("ORD-1010"))
    assert out["level"] == "medium" and all(s["reason"] for s in out["signals"])


# ---------- memory ----------

def test_follow_up_uses_active_order():
    from orderops.service import ask
    llm, retriever, repo = FakeLLM(), FakeRetriever(), seeded_repo()
    graph = build_graph(llm, retriever, repo)
    first = ask(graph, repo, "What is the status of ORD-1003?", "session-test-1")
    assert first["session"]["active_order"] == "ORD-1003"
    second = ask(graph, repo, "ok, retry it", "session-test-1")
    assert second["route"]["order_id"] == "ORD-1003"
    assert second["pending_action"]["type"] == "retry_order"
    assert len(repo.get_session("session-test-1")["turns"]) == 2


def test_follow_up_cannot_jump_to_unmentioned_order():
    plan, notes = guardrails.validate_plan(
        {"intents": ["order"], "order_id": "ORD-1009", "action": "none", "reason": ""},
        "what about it?", active_order="ORD-1003")
    assert plan["order_id"] is None and notes


def test_memory_window_is_bounded():
    from orderops import config
    from orderops.service import ask
    llm, retriever, repo = FakeLLM(), FakeRetriever(), seeded_repo()
    graph = build_graph(llm, retriever, repo)
    for i in range(config.SESSION_TURNS + 3):
        ask(graph, repo, "How long does a refund take?", "session-test-2")
    assert len(repo.get_session("session-test-2")["turns"]) == config.SESSION_TURNS


def test_bad_session_id_is_ignored():
    from orderops.service import ask
    graph, _, _, repo = make()
    assert ask(graph, repo, "How long does a refund take?", "../../etc")["session"] is None


# ---------- streaming and approvals queue ----------

def test_stream_emits_each_step_then_final():
    from orderops.graph import stream
    graph, *_ = make()
    events = list(stream(graph, "ORD-1002 is late, can I refund the shipping fee?"))
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "final" and kinds.count("step") == 4
    assert events[-1]["answer"] and events[-1]["order"]["id"] == "ORD-1002"


def test_pending_queue_lists_new_actions():
    graph, _, _, repo = make()
    run(graph, "Please retry ORD-1003")
    run(graph, "Open a ticket for ORD-1002")
    assert {a["orderId"] for a in repo.list_pending_actions()} == {"ORD-1003", "ORD-1002"}


# ---------- citation guard ----------

def test_made_up_citation_is_fixed_by_retry():
    class Cites(FakeLLM):
        def __init__(self):
            super().__init__(); self.composer_calls = 0
        def complete(self, instructions, prompt, json_schema=None, max_output_tokens=600):
            from orderops.llm import LLMResult
            if instructions.startswith("You write the final reply"):
                self.composer_calls += 1
                text = "High risk (Section 1.2)." if self.composer_calls == 1 else "High risk."
                return LLMResult(text, 100, 10)
            return super().complete(instructions, prompt, json_schema, max_output_tokens)

    llm = Cites()
    graph = build_graph(llm, FakeRetriever(), seeded_repo())
    r = run(graph, "Is ORD-1009 suspicious?")
    assert "1.2" not in r["answer"] and llm.composer_calls == 2
    assert r["trace"][-1]["citation_check"] == "fixed by retry"


def test_citation_removed_when_retry_still_invents():
    class Stubborn(FakeLLM):
        def complete(self, instructions, prompt, json_schema=None, max_output_tokens=600):
            from orderops.llm import LLMResult
            if instructions.startswith("You write the final reply"):
                return LLMResult("ORD-1009 is high risk, according to Section 1.2, so review it.", 100, 10)
            return super().complete(instructions, prompt, json_schema, max_output_tokens)

    r = run(build_graph(Stubborn(), FakeRetriever(), seeded_repo()), "Is ORD-1009 suspicious?")
    assert "1.2" not in r["answer"] and "high risk" in r["answer"]
    assert r["trace"][-1]["citation_check"] == "removed in code"


def test_real_rule_citations_are_kept():
    assert guardrails.unsupported_citations("Limit reached (Section 2.2).",
                                            '{"reason": "limit 2, Section 2.2"}') == set()


# ---------- identity agent ----------

def test_identity_question_runs_identity_only():
    graph, *_ = make()
    r = run(graph, "Does the identity on ORD-1009 check out?")
    assert r["route"]["intents"] == ["order", "identity"]
    assert r["identity"]["verdict"] == "unverified"
    assert "risk_agent" not in steps(r)


def test_identity_feeds_risk_score():
    from orderops import risk
    repo = seeded_repo()
    out = risk.assess(repo.get_order("ORD-1010"))
    assert any("identity partial" in s["reason"] for s in out["signals"])
    assert out["rules_version"]


# ---------- audit trail ----------

def test_actions_and_approvals_are_audited():
    from orderops.service import ask
    graph, _, _, repo = make()
    res = ask(graph, repo, "Please retry ORD-1003", "audit-test-01")
    act = res["pending_action"]
    decide_action(repo, act["id"], act["orderId"], "approve", "lead@contoso.test")
    kinds = [d["kind"] for d in repo.list_decisions("ORD-1003")]
    assert {"action_proposed", "action_executed", "agent_answer"} <= set(kinds)
    executed = next(d for d in repo.list_decisions("ORD-1003") if d["kind"] == "action_executed")
    assert executed["actor"] == "lead@contoso.test" and executed["rulesVersion"]
    answer = next(d for d in repo.list_decisions("ORD-1003") if d["kind"] == "agent_answer")
    assert answer["promptVersions"]["composer"].startswith("p-")


def test_refused_action_is_audited_with_reason():
    graph, _, _, repo = make()
    run(graph, "Retry ORD-1004 again")
    refused = [d for d in repo.list_decisions("ORD-1004") if d["kind"] == "action_refused"]
    assert refused and "2.2" in refused[0]["reason"]
