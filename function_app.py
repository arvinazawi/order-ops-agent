"""HTTP endpoints for the Order Ops multi-agent orchestrator.

POST /api/chat     {"question": "..."}
    Runs the LangGraph supervisor and its agents. Returns the answer plus the
    route, any pending action, a per-step trace, token usage and cost.

POST /api/approve  {"actionId": "...", "orderId": "...", "decision": "approve"|"reject", "approver": "..."}
    The human-in-the-loop step. Nothing changes in the database until this runs.
"""

import json
import logging
import os

import azure.functions as func
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.search.documents import SearchClient
from openai import OpenAI

from orderops import guardrails
from orderops.agents import decide_action
from orderops.graph import build_graph, run
from orderops.llm import AzureOpenAILLM
from orderops.repository import ConflictError, CosmosOrderRepository
from orderops.retrieval import AzureSearchRetriever

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Locally this is your az login; in Azure it is the Function's managed identity.
# No keys: OpenAI, Search and Cosmos DB all use Entra ID roles.
credential = DefaultAzureCredential()

token_provider = get_bearer_token_provider(credential, "https://cognitiveservices.azure.com/.default")
openai_client = OpenAI(
    base_url=os.environ["OPENAI_ENDPOINT"].rstrip("/") + "/openai/v1/",
    api_key=token_provider,
)
search_client = SearchClient(
    endpoint=os.environ["SEARCH_ENDPOINT"],
    index_name=os.environ["SEARCH_INDEX"],
    credential=credential,
)
repo = CosmosOrderRepository(
    endpoint=os.environ["COSMOS_ENDPOINT"],
    credential=credential,
    database=os.environ.get("COSMOS_DATABASE", "orderops"),
)

# Built once per worker and reused for every request.
graph = build_graph(
    llm=AzureOpenAILLM(openai_client, os.environ["CHAT_DEPLOYMENT"]),
    retriever=AzureSearchRetriever(search_client),
    repo=repo,
)


def _json(body: dict, status: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body, default=str), status_code=status, mimetype="application/json")


def _body(req: func.HttpRequest) -> dict | None:
    try:
        body = req.get_json()
        return body if isinstance(body, dict) else None
    except ValueError:
        return None


@app.route(route="chat", methods=["POST"])
def chat(req: func.HttpRequest) -> func.HttpResponse:
    body = _body(req)
    if body is None:
        return _json({"error": 'Send JSON like {"question": "..."}'}, 400)
    question = str(body.get("question", "")).strip()
    problem = guardrails.check_question(question)
    if problem:
        return _json({"error": problem}, 400)

    try:
        result = run(graph, question)
    except Exception:
        logging.exception("orchestrator failed")
        return _json({"error": "The agent hit an error. Try again, or escalate."}, 500)

    # One structured log line per request: searchable in Application Insights.
    logging.info("orchestrator_run %s", json.dumps({
        "route": result["route"],
        "latency_ms": result["latency_ms"],
        "usage": result["usage"],
        "steps": [(s["step"], s["ms"]) for s in result["trace"]],
        "pending_action": (result["pending_action"] or {}).get("id"),
    }))
    return _json(result)


@app.route(route="approve", methods=["POST"])
def approve(req: func.HttpRequest) -> func.HttpResponse:
    body = _body(req)
    if body is None:
        return _json({"error": "Send JSON with actionId, orderId, decision, approver."}, 400)
    action_id = str(body.get("actionId", "")).strip()
    order_id = str(body.get("orderId", "")).strip().upper()
    decision = str(body.get("decision", "")).strip().lower()
    approver = str(body.get("approver", "")).strip()[:100] or "demo-approver"
    if not action_id or not guardrails.find_order_ids(order_id) or decision not in {"approve", "reject"}:
        return _json({"error": "actionId, a valid orderId and decision (approve or reject) are required."}, 400)

    try:
        result = decide_action(repo, action_id, order_id, decision, approver)
    except ConflictError:
        return _json({"status": "conflict", "message": "Someone else decided this action at the same moment."}, 409)

    logging.info("action_decision %s", json.dumps({"actionId": action_id, "orderId": order_id, **result}))
    status = {"not_found": 404, "already_decided": 409, "expired": 410}.get(result["status"], 200)
    return _json(result, status)
