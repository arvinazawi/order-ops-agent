"""The MCP server exposes exactly the safe tools, and maps the API response."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("httpx")

PATH = Path(__file__).resolve().parent.parent / "mcp_server" / "server.py"


@pytest.fixture()
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("order_ops_mcp", PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_safe_tools_are_exposed(server):
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert names == {"ask_order_ops", "list_pending_approvals"}  # no approve tool on purpose


def test_ask_maps_response(server, monkeypatch):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"answer": "Pending approval.", "route": {"intents": ["order", "action"], "order_id": "ORD-1003"},
                    "pending_action": {"id": "ACT-1"}, "usage": {"est_cost_usd": 0.0004}, "latency_ms": 2100}

    seen = {}

    def fake_post(url, json, headers, timeout):
        seen.update(url=url, body=json)
        return Resp()

    monkeypatch.setattr(server.httpx, "post", fake_post)
    out = server.ask_order_ops("Please retry ORD-1003")
    assert seen["url"].endswith("/chat") and seen["body"]["sessionId"].startswith("mcp-")
    assert out["pending_action"]["id"] == "ACT-1" and "approved by a person" in out["note"]
