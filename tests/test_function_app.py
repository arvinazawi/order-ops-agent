"""Smoke test of the HTTP layer with Azure clients swapped for fakes."""

import importlib
import json
import sys

import azure.functions as func
import pytest

from tests.fakes import FakeLLM, FakeRetriever, seeded_repo


@pytest.fixture(scope="module")
def fa():
    import orderops.repository as repository

    env = {
        "OPENAI_ENDPOINT": "https://example.test", "SEARCH_ENDPOINT": "https://example.test",
        "SEARCH_INDEX": "x", "CHAT_DEPLOYMENT": "chat", "COSMOS_ENDPOINT": "https://example.test",
    }
    mp = pytest.MonkeyPatch()
    for k, v in env.items():
        mp.setenv(k, v)
    repo = seeded_repo()
    mp.setattr(repository, "CosmosOrderRepository", lambda **_: repo)
    sys.modules.pop("function_app", None)
    module = importlib.import_module("function_app")
    from orderops.graph import build_graph

    module.repo = repo
    module.graph = build_graph(FakeLLM(), FakeRetriever(), repo)
    yield module
    mp.undo()


def call(handler, body):
    fn = handler.build().get_user_function() if hasattr(handler, "build") else handler
    req = func.HttpRequest(method="POST", url="/api/x", body=json.dumps(body).encode())
    resp = fn(req)
    return resp.status_code, json.loads(resp.get_body())


def test_chat_and_approve_round_trip(fa):
    status, data = call(fa.chat, {"question": "Please retry ORD-1003"})
    assert status == 200 and data["pending_action"]["type"] == "retry_order"
    act = data["pending_action"]
    status, res = call(fa.approve, {"actionId": act["id"], "orderId": act["orderId"],
                                    "decision": "approve", "approver": "lead"})
    assert status == 200 and res["status"] == "executed"
    status, res = call(fa.approve, {"actionId": act["id"], "orderId": act["orderId"],
                                    "decision": "approve", "approver": "lead"})
    assert status == 409


def test_bad_requests(fa):
    assert call(fa.chat, {"question": ""})[0] == 400
    assert call(fa.chat, {"question": "x" * 2000})[0] == 400
    assert call(fa.approve, {"actionId": "A", "orderId": "nope", "decision": "approve"})[0] == 400
