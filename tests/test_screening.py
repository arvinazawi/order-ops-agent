import random

from orderops import screening
from orderops.simulate import make_orders
from tests.fakes import FakeLLM, seeded_repo


def test_fast_path_decides_without_a_model_and_is_quick():
    repo = seeded_repo()
    doc = screening.screen(repo.get_order("ORD-1009"), repo)
    assert doc["outcome"] == "hold" and doc["caseOpened"] is True
    assert doc["fastPathMs"] < 50
    assert doc["identity"]["verdict"] == "unverified" and doc["identity"]["failed"]
    assert repo.list_decisions("ORD-1009")[0]["kind"] == "screening"


def test_outcomes_follow_risk_levels():
    repo = seeded_repo()
    assert screening.screen(repo.get_order("ORD-1001"), repo)["outcome"] == "pass"
    assert screening.screen(repo.get_order("ORD-1010"), repo)["outcome"] == "review"


def test_same_order_version_is_screened_once():
    repo = seeded_repo()
    order = repo.get_order("ORD-1009")
    order["_ts"] = 111
    screening.screen(order, repo)
    screening.screen(order, repo)  # change feed retry
    assert len([d for d in repo.list_decisions("ORD-1009") if d["kind"] == "screening"]) == 1


def test_slow_path_adds_explanation_with_model_and_prompt_version():
    repo = seeded_repo()
    doc = screening.screen(repo.get_order("ORD-1009"), repo)
    screening.explain(doc, FakeLLM(), repo)
    saved = repo.list_decisions("ORD-1009")[0]
    assert saved["explanation"] and saved["model"] and saved["promptVersion"].startswith("p-")


def test_simulated_orders_are_valid_and_expire():
    orders = make_orders(30, random.Random(1))
    from orderops import guardrails
    assert all(guardrails.find_order_ids(o["id"]) == [o["id"]] for o in orders)
    assert all(o["ttl"] == 86400 and o["simulated"] for o in orders)
    assert {o["profile"] for o in orders} >= {"clean", "new_customer"}


def test_lag_is_measured_from_creation():
    repo = seeded_repo()
    order = make_orders(1, random.Random(2))[0]
    repo.create_order(order)
    doc = screening.screen(repo.get_order(order["id"]), repo)
    assert doc["lagMs"] is not None and doc["lagMs"] < 5000
