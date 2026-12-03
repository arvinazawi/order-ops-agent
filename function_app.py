"""HTTP endpoints for the Order Ops multi-agent orchestrator.

POST /api/chat          {"question": "...", "sessionId": "..."}  -> full JSON result
POST /api/chat/stream   same body -> NDJSON: one line per agent step as it finishes, then the final result
POST /api/approve       {"actionId", "orderId", "decision": "approve"|"reject", "approver"}
GET  /api/actions/pending                                     -> the approvals queue
POST /api/simulate      {"count": 1-5}                         -> creates synthetic orders
GET  /api/screening/recent                                     -> latest real-time screening decisions
GET  /api/audit/{orderId}                                      -> the decision audit trail for one order

Change feed trigger on the "orders" container: every new or changed order is screened
in milliseconds (fast path), then the model writes an analyst explanation (slow path).

Uses the Functions HTTP streaming extension (FastAPI request/response types), so the
console can show each agent working while the request is still running.
"""

import asyncio
import json
import logging
import os

import azure.functions as func
from azure.identity import DefaultAzureCredential, get_bearer_token_provider
from azure.search.documents import SearchClient
from azurefunctions.extensions.http.fastapi import JSONResponse, Request, StreamingResponse
from openai import OpenAI

from orderops import guardrails, screening
from orderops.agents import decide_action
from orderops.simulate import make_orders
from orderops.graph import build_graph
from orderops.llm import AzureOpenAILLM
from orderops.repository import ConflictError, CosmosOrderRepository
from orderops.retrieval import AzureSearchRetriever
from orderops.service import ask, ask_stream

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

llm = AzureOpenAILLM(openai_client, os.environ["CHAT_DEPLOYMENT"])

# Built once per worker and reused for every request.
graph = build_graph(
    llm=llm,
    retriever=AzureSearchRetriever(search_client),
    repo=repo,
)


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _read_question(req: Request):
    try:
        body = await req.json()
    except Exception:
        return None, None, _error('Send JSON like {"question": "...", "sessionId": "..."}', 400)
    if not isinstance(body, dict):
        return None, None, _error("Body must be a JSON object.", 400)
    question = str(body.get("question", "")).strip()
    problem = guardrails.check_question(question)
    if problem:
        return None, None, _error(problem, 400)
    session_id = str(body.get("sessionId") or "").strip() or None
    return question, session_id, None


def _log_run(result: dict):
    # One structured log line per request: searchable in Application Insights.
    logging.info("orchestrator_run %s", json.dumps({
        "route": result.get("route"),
        "latency_ms": result.get("latency_ms"),
        "usage": result.get("usage"),
        "steps": [(s["step"], s["ms"]) for s in result.get("trace", [])],
        "pending_action": (result.get("pending_action") or {}).get("id"),
    }, default=str))


@app.route(route="chat", methods=["POST"])
async def chat(req: Request) -> JSONResponse:
    question, session_id, err = await _read_question(req)
    if err:
        return err
    try:
        result = await asyncio.to_thread(ask, graph, repo, question, session_id)
    except Exception:
        logging.exception("orchestrator failed")
        return _error("The agent hit an error. Try again, or escalate.", 500)
    _log_run(result)
    return JSONResponse(json.loads(json.dumps(result, default=str)))


@app.route(route="chat/stream", methods=["POST"])
async def chat_stream(req: Request) -> StreamingResponse:
    question, session_id, err = await _read_question(req)
    if err:
        return err

    def events():
        try:
            for event in ask_stream(graph, repo, question, session_id):
                if event["type"] == "final":
                    _log_run(event)
                yield json.dumps(event, default=str) + "\n"
        except Exception:
            logging.exception("orchestrator stream failed")
            yield json.dumps({"type": "error", "error": "The agent hit an error. Try again, or escalate."}) + "\n"

    return StreamingResponse(events(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route(route="approve", methods=["POST"])
async def approve(req: Request) -> JSONResponse:
    try:
        body = await req.json()
        assert isinstance(body, dict)
    except Exception:
        return _error("Send JSON with actionId, orderId, decision, approver.", 400)
    action_id = str(body.get("actionId", "")).strip()
    order_id = str(body.get("orderId", "")).strip().upper()
    decision = str(body.get("decision", "")).strip().lower()
    approver = str(body.get("approver", "")).strip()[:100] or "demo-approver"
    if not action_id or not guardrails.find_order_ids(order_id) or decision not in {"approve", "reject"}:
        return _error("actionId, a valid orderId and decision (approve or reject) are required.", 400)

    try:
        result = await asyncio.to_thread(decide_action, repo, action_id, order_id, decision, approver)
    except ConflictError:
        return JSONResponse({"status": "conflict", "message": "Someone else decided this action at the same moment."},
                            status_code=409)

    logging.info("action_decision %s", json.dumps({"actionId": action_id, "orderId": order_id,
                                                   "status": result["status"]}))
    status = {"not_found": 404, "already_decided": 409, "expired": 410}.get(result["status"], 200)
    return JSONResponse(json.loads(json.dumps(result, default=str)), status_code=status)


@app.route(route="actions/pending", methods=["GET"])
async def pending_actions(req: Request) -> JSONResponse:
    rows = await asyncio.to_thread(repo.list_pending_actions, 20)
    return JSONResponse({"pending": json.loads(json.dumps(rows, default=str))})


@app.route(route="simulate", methods=["POST"])
async def simulate(req: Request) -> JSONResponse:
    try:
        body = await req.json()
    except Exception:
        body = {}
    count = max(1, min(int((body or {}).get("count", 3) or 3), 5))  # small batches: this is a public demo
    created = []
    for order in make_orders(count):
        await asyncio.to_thread(repo.create_order, order)
        created.append({"id": order["id"], "profile": order["profile"], "createdAt": order["createdAt"]})
    logging.info("simulate %s", json.dumps({"count": count}))
    return JSONResponse({"created": created})


@app.route(route="screening/recent", methods=["GET"])
async def screening_recent(req: Request) -> JSONResponse:
    rows = await asyncio.to_thread(repo.recent_decisions, "screening", 15)
    return JSONResponse({"decisions": json.loads(json.dumps(rows, default=str))})


@app.route(route="audit/{order_id}", methods=["GET"])
async def audit_trail(req: Request) -> JSONResponse:
    order_id = str(req.path_params.get("order_id", "")).upper()
    if not guardrails.find_order_ids(order_id):
        return _error("Give an order ID like ORD-1003.", 400)
    rows = await asyncio.to_thread(repo.list_decisions, order_id, 50)
    return JSONResponse({"orderId": order_id, "entries": json.loads(json.dumps(rows, default=str))})


@app.cosmos_db_trigger(arg_name="docs", connection="CosmosDB", database_name="orderops",
                       container_name="orders", lease_container_name="leases",
                       create_lease_container_if_not_exists=False, feed_poll_delay=1000)
def screen_orders(docs: func.DocumentList) -> None:
    """Fast path first for the whole batch, then explanations for the orders an analyst will look at."""
    decisions = []
    for d in docs:
        order = json.loads(d.to_json())
        doc = screening.screen(order, repo)
        decisions.append(doc)
        logging.info("screening %s", json.dumps({k: doc[k] for k in ("orderId", "outcome", "score",
                                                                     "fastPathMs", "lagMs")}))
    for doc in decisions:
        if doc["outcome"] in ("review", "hold"):  # don't spend tokens explaining a pass
            try:
                screening.explain(doc, llm, repo)
            except Exception:
                logging.exception("explanation failed for %s; the decision stands", doc["orderId"])
