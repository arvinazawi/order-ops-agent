"""Smoke test of the HTTP layer with Azure clients swapped for fakes."""

import asyncio
import importlib
import json
import sys

import pytest
from starlette.requests import Request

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
    module.llm = FakeLLM()
    module.graph = build_graph(module.llm, FakeRetriever(), repo)
    yield module
    mp.undo()


def make_request(body, method="POST"):
    raw = json.dumps(body).encode() if body is not None else b""

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({"type": "http", "method": method, "path": "/", "headers": [], "query_string": b""}, receive)


def call(handler, body=None, method="POST"):
    fn = handler.build().get_user_function() if hasattr(handler, "build") else handler
    resp = asyncio.run(fn(make_request(body, method)))
    return resp


def as_json(resp):
    return resp.status_code, json.loads(resp.body)


def test_chat_and_approve_round_trip(fa):
    status, data = as_json(call(fa.chat, {"question": "Please retry ORD-1003", "sessionId": "abcdef12"}))
    assert status == 200 and data["pending_action"]["type"] == "retry_order"
    act = data["pending_action"]
    status, q = as_json(call(fa.pending_actions, method="GET"))
    assert any(a["id"] == act["id"] for a in q["pending"])
    body = {"actionId": act["id"], "orderId": act["orderId"], "decision": "approve", "approver": "lead"}
    status, res = as_json(call(fa.approve, body))
    assert status == 200 and res["status"] == "executed"
    assert as_json(call(fa.approve, body))[0] == 409


def test_stream_returns_ndjson_lines(fa):
    resp = call(fa.chat_stream, {"question": "Is ORD-1009 suspicious?"})

    async def collect():
        return [chunk async for chunk in resp.body_iterator]

    lines = [json.loads(x) for x in "".join(
        c if isinstance(c, str) else c.decode() for c in asyncio.run(collect())).splitlines()]
    assert [l["type"] for l in lines][-1] == "final"
    assert any(l.get("node") == "risk_agent" for l in lines)


def test_bad_requests(fa):
    assert call(fa.chat, {"question": ""}).status_code == 400
    assert call(fa.chat, {"question": "x" * 2000}).status_code == 400
    assert call(fa.approve, {"actionId": "A", "orderId": "nope", "decision": "approve"}).status_code == 400


def test_simulate_trigger_and_audit_endpoints(fa):
    import azure.functions as func

    status, data = as_json(call(fa.simulate, {"count": 9}))
    assert status == 200 and len(data["created"]) == 5  # capped
    ids = [c["id"] for c in data["created"]]

    # What the change feed would deliver for those new orders, plus a known high-risk one.
    docs = func.DocumentList([func.Document.from_dict(fa.repo.get_order(i)) for i in ids + ["ORD-1009"]])
    trigger = fa.screen_orders.build().get_user_function()
    trigger(docs)

    status, recent = as_json(call(fa.screening_recent, method="GET"))
    assert {d["orderId"] for d in recent["decisions"]} >= set(ids) | {"ORD-1009"}
    held = next(d for d in recent["decisions"] if d["orderId"] == "ORD-1009")
    assert held["outcome"] == "hold" and held["explanation"]  # slow path ran

    req = make_request(None, "GET")
    req.scope["path_params"] = {"order_id": "ord-1009"}
    fn = fa.audit_trail.build().get_user_function()
    body = json.loads(asyncio.run(fn(req)).body)
    assert body["orderId"] == "ORD-1009" and body["entries"][0]["kind"] == "screening"
