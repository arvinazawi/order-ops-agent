"""The LangGraph wiring.

            ┌──────────────┐
question ──►│  supervisor  │  (LLM, structured JSON plan, checked by guardrails)
            └──────┬───────┘
         fan-out   │   (Send: the branches run in parallel)
        ┌──────────┴───────────┐
        ▼                      ▼
  ┌─────────────┐       ┌──────────────┐  if an action was asked  ┌───────────────┐
  │ policy_agent│       │ orders_agent │ ───────────────────────► │ actions_agent │
  │ (RAG)       │       │ (Cosmos DB)  │                          │ (rules+propose│
  └──────┬──────┘       └──────┬───────┘                          └──────┬────────┘
         └──────────────►┌──────────┐◄──────────────────────────────────┘
                         │ composer │  (defer=True: waits for every branch)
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
    plan: dict
    notes: list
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
    if "order" in intents or "action" in intents:
        sends.append(Send("orders_agent", state))
    return sends or [Send("policy_agent", state)]


def route_after_orders(state: AgentState):
    return "actions_agent" if "action" in state["plan"]["intents"] else "composer"


def build_graph(llm: LLM, retriever: Retriever, repo: OrderRepository):
    agents = make_agents(llm, retriever, repo)
    g = StateGraph(AgentState)
    g.add_node("supervisor", agents["supervisor"])
    g.add_node("policy_agent", agents["policy_agent"])
    g.add_node("orders_agent", agents["orders_agent"])
    g.add_node("actions_agent", agents["actions_agent"])
    g.add_node("composer", agents["composer"], defer=True)

    g.add_edge(START, "supervisor")
    g.add_conditional_edges("supervisor", route_from_supervisor, ["policy_agent", "orders_agent"])
    g.add_edge("policy_agent", "composer")
    g.add_conditional_edges("orders_agent", route_after_orders, ["actions_agent", "composer"])
    g.add_edge("actions_agent", "composer")
    g.add_edge("composer", END)
    return g.compile()


def run(graph, question: str) -> dict:
    """Run one question and return the API response shape."""
    started = time.perf_counter()
    state = graph.invoke({"question": question, "trace": [], "outputs": {}})
    trace = state.get("trace", [])
    tokens_in = sum(s.get("input_tokens", 0) for s in trace)
    tokens_out = sum(s.get("output_tokens", 0) for s in trace)
    return {
        "answer": state.get("answer", ""),
        "route": state.get("plan", {}),
        "pending_action": state.get("pending_action"),
        "trace": trace,
        "usage": {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "llm_calls": sum(1 for s in trace if s.get("input_tokens")),
            "est_cost_usd": config.estimate_cost(tokens_in, tokens_out),
        },
        "latency_ms": round((time.perf_counter() - started) * 1000),
    }
