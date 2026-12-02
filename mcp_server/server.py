"""MCP server for the Order Ops agent.

Lets Claude Code, Claude Desktop or any MCP client use the live agent as tools.
It calls the same API Management endpoint the web console uses, so the same
rate limits, guardrails and logging apply.

Deliberately NOT exposed: approving actions. An AI client can ask for a retry or a
ticket, which creates a *pending* action, but only a person in the console can
approve it. Human-in-the-loop stays human.

Setup:
    pip install "mcp>=1.2" httpx
    export ORDER_OPS_URL=https://apim-orderagent-dev-ar.azure-api.net/agent
    export ORDER_OPS_KEY=<subscription key>
    claude mcp add order-ops -- python mcp_server/server.py      # Claude Code
"""

import os
import uuid

import httpx

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as Server

BASE_URL = os.environ.get("ORDER_OPS_URL", "https://apim-orderagent-dev-ar.azure-api.net/agent").rstrip("/")
KEY = os.environ.get("ORDER_OPS_KEY", "")
SESSION_ID = f"mcp-{uuid.uuid4().hex[:12]}"  # one conversation per MCP server process, so follow-ups work

mcp = Server(
    "order-ops",
    instructions=(
        "Tools for Contoso order support. ask_order_ops answers policy, order status and risk questions "
        "and can PROPOSE retry_order or create_ticket. Proposals need a person to approve them in the "
        "Order Ops console; you cannot approve them."
    ),
)


def _headers():
    return {"Ocp-Apim-Subscription-Key": KEY, "Content-Type": "application/json"}


@mcp.tool()
def ask_order_ops(question: str) -> dict:
    """Ask the Order Ops multi-agent system a question, for example
    'What is the status of ORD-1002?', 'Is ORD-1009 suspicious?' or 'Please retry ORD-1003'.
    Follow-up questions in the same session remember the last order discussed.
    Returns the answer, which agents ran, any pending action, and cost."""
    r = httpx.post(f"{BASE_URL}/chat", json={"question": question, "sessionId": SESSION_ID},
                   headers=_headers(), timeout=90)
    r.raise_for_status()
    data = r.json()
    return {
        "answer": data.get("answer"),
        "agents": (data.get("route") or {}).get("intents"),
        "order_id": (data.get("route") or {}).get("order_id"),
        "risk": data.get("risk"),
        "pending_action": data.get("pending_action"),
        "note": "Pending actions must be approved by a person in the Order Ops console."
        if data.get("pending_action") else None,
        "latency_ms": data.get("latency_ms"),
        "cost_usd": (data.get("usage") or {}).get("est_cost_usd"),
    }


@mcp.tool()
def list_pending_approvals() -> list:
    """List actions waiting for a person to approve them (newest first)."""
    r = httpx.get(f"{BASE_URL}/actions/pending", headers=_headers(), timeout=30)
    r.raise_for_status()
    return r.json().get("pending", [])


if __name__ == "__main__":
    mcp.run()
