"""The LangGraph wiring.

                    ┌──────────────┐   reads the last turns + active order,
question ─────────► │  supervisor  │   returns a JSON plan and a standalone question
                    └──────┬───────┘
                 fan-out   │  (Send: branches run in parallel)
         ┌─────────────────┴───────────────┐
         ▼                                 ▼
  ┌──────────────┐          ┌──────────────┐ if asked ┌──────────┐ if asked ┌──────┐ if asked ┌───────────────┐
  │ policy_agent │          │ orders_agent │────────► │ identity │────────► │ risk │────────► │ actions_agent │
  │ (RAG)        │          │ (Cosmos DB)  │          │ (checks) │          │(rules)│         │ (propose only)│
  └──────┬───────┘          └──────┬───────┘          └────┬─────┘          └──┬───┘          └──────┬────────┘
         └──────────────────────────► ┌──────────┐ ◄─────────────────┴──────────────────────────┘
                                      │ composer │  defer=True: runs once, after every branch
                                      └──────────┘
"""

import operator
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from . import config
from .agents import make_agents
from .llm import LLM
from .repository import OrderRepository
from .retrieval import Retriever


def merge_dicts(left: dict, right: dict) -> dict:
    return {**(left or {}), **(right or {})}


class AgentState(TypedDict, total=False):
    question: str
    history: list          # last few turns of this conversation (memory)
    active_order: str | None
    plan: dict
    notes: list
    order_record: dict | None
    # Parallel branches write here at the same time, so these need reducers.
    outputs: Annotated[dict, merge_dicts]
    trace: Annotated[list, operator.add]
    pending_action: dict | None
    answer: str


def route_from_supervisor(state: AgentState):
    intents = state["plan"]["intents"]
    sends = []
    if "policy" in intents:
        sends.append(Send("policy_agent", state))
    if {"order", "identity", "risk", "action"} & set(intents):
        sends.append(Send("orders_agent", state))
    return sends or [Send("policy_agent", state)]


def route_after_orders(state: AgentState):
    intents = state["plan"]["intents"]
    if "identity" in intents or "risk" in intents:
        return "identity_agent"  # risk uses the identity result, so identity runs first
    return "actions_agent" if "action" in intents else "composer"


def route_after_identity(state: AgentState):
    intents = state["plan"]["intents"]
    if "risk" in intents:
        return "risk_agent"
    return "actions_agent" if "action" in intents else "composer"


def route_after_risk(state: AgentState):
    return "actions_agent" if "action" in state["plan"]["intents"] else "composer"


def build_graph(llm: LLM, retriever: Retriever, repo: OrderRepository):
    agents = make_agents(llm, retriever, repo)
    g = StateGraph(AgentState)
    for name in ("supervisor", "policy_agent", "orders_agent", "identity_agent", "risk_agent", "actions_agent"):
        g.add_node(name, agents[name])
    g.add_node("composer", agents["composer"], defer=True)

    g.add_edge(START, "supervisor")
    g.add_conditional_edges("supervisor", route_from_supervisor, ["policy_agent", "orders_agent"])
    g.add_edge("policy_agent", "composer")
    g.add_conditional_edges("orders_agent", route_after_orders, ["identity_agent", "actions_agent", "composer"])
    g.add_conditional_edges("identity_agent", route_after_identity, ["risk_agent", "actions_agent", "composer"])
    g.add_conditional_edges("risk_agent", route_after_risk, ["actions_agent", "composer"])
    g.add_edge("actions_agent", "composer")
    g.add_edge("composer", END)
    return g.compile()


def _initial_state(question: str, session: dict | None) -> dict:
    session = session or {}
    return {
        "question": question,
        "history": session.get("turns", [])[-config.SESSION_TURNS:],
        "active_order": session.get("activeOrderId"),
        "trace": [],
        "outputs": {},
    }


def _result(state: dict, started: float) -> dict:
    trace = state.get("trace", [])
    tokens_in = sum(s.get("input_tokens", 0) for s in trace)
    tokens_out = sum(s.get("output_tokens", 0) for s in trace)
    outputs = state.get("outputs", {})
    return {
        "answer": state.get("answer", ""),
        "route": state.get("plan", {}),
        "pending_action": state.get("pending_action"),
        "order": (outputs.get("orders") or {}).get("order"),
        "identity": outputs.get("identity"),
        "risk": outputs.get("risk"),
        "action_result": outputs.get("action"),
        "trace": trace,
        "usage": {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "llm_calls": sum(1 for s in trace if s.get("input_tokens")),
            "est_cost_usd": config.estimate_cost(tokens_in, tokens_out),
        },
        "latency_ms": round((time.perf_counter() - started) * 1000),
    }


def run(graph, question: str, session: dict | None = None) -> dict:
    """Run one question and return the API response shape."""
    started = time.perf_counter()
    state = graph.invoke(_initial_state(question, session))
    return _result(state, started)


def stream(graph, question: str, session: dict | None = None):
    """Yield one event per agent as it finishes, then a final event with the full result."""
    started = time.perf_counter()
    state = _initial_state(question, session)
    for update in graph.stream(state, stream_mode="updates"):
        for node, delta in update.items():
            if not delta:
                continue
            for key, value in delta.items():
                if key in ("trace",):
                    state["trace"] = state.get("trace", []) + value
                elif key == "outputs":
                    state["outputs"] = {**state.get("outputs", {}), **value}
                else:
                    state[key] = value
            for step in delta.get("trace", []):
                yield {"type": "step", "node": node, **step}
    yield {"type": "final", **_result(state, started)}
