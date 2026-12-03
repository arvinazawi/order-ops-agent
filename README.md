# order-ops-agent

A multi-agent assistant for order support staff, running on Azure, with an ops console that shows every agent working live. A supervisor agent reads each question (and the conversation so far) and sends it to the right specialists, in parallel when a question needs more than one:

| Agent | What it does | Model call? |
|---|---|---|
| **Supervisor** | Turns the question into a JSON plan (intents, order ID, action). Code checks the plan before anything runs. | Yes, small |
| **Policy agent** | RAG: hybrid search in Azure AI Search, then answers only from the policy text, with section citations. | Yes |
| **Orders agent** | Reads the order from Cosmos DB (a point read, about 1 RU). | No |
| **Risk agent** | Scores the order with explainable rules (payment attempts, account age, address changes). High risk blocks retries. | No |
| **Actions agent** | Checks the policy's rules in code, then saves a *pending* action. Nothing changes until a person approves. | No |
| **Composer** | Merges the results into one reply, then a citation guard checks every "Section x.y" against the facts. Skipped when the policy answer is already the full answer. | Sometimes |

**Real-time screening:** every new or changed order is screened automatically through the Cosmos DB change feed. Code decides pass / review / hold in well under a millisecond; for review and hold, the model then writes a note for the analyst. Measured live: rules about 0.05 ms, order to saved decision about 0.6 s.

**Identity agent:** five consistency checks on the order's (synthetic) identity details, fed into the risk score as a named signal.

**Decision audit trail:** every screening, AI answer, action proposal or refusal, and human approval is recorded per order with its inputs, the rules version, and for AI steps the model and prompt version. `GET /api/audit/{orderId}`; the console shows it as "Decision history".

**Memory:** each browser tab has a session. The last 6 turns and the order in focus are kept in Cosmos DB (expire after 24 hours), and the supervisor rewrites follow-ups like "retry it" into a standalone question.

**Live view:** `POST /api/chat/stream` sends one line per agent as it finishes (Azure Functions HTTP streaming, passed through API Management unbuffered), so the console lights up each agent in real time.

Live demo: the Static Web App page in this repo (`web/index.html`) calls the API through API Management.

## Architecture

```
Browser ─► API Management (key, rate limits, CORS) ─► Azure Function (Python, Flex Consumption)
                                                           │  LangGraph orchestrator
                                                           ├─► Azure AI Search   (policy RAG)
                                                           ├─► Azure AI Foundry  (gpt-4.1-mini)
                                                           └─► Cosmos DB         (orders, pending actions)
All three calls use the Function's managed identity. There are no keys in code or settings.
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design decisions and trade-offs, and [docs/EVAL_RESULTS.md](docs/EVAL_RESULTS.md) for live eval runs (routing 100%, actions 100%, answers 80%; the gap is retrieval, tracked there).

## Endpoints

`POST /api/chat` with `{"question": "ORD-1002 is late. Is the customer owed a shipping refund?"}` returns:

```json
{
  "answer": "...",
  "route": {"intents": ["policy", "order"], "order_id": "ORD-1002", "action": "none"},
  "pending_action": null,
  "trace": [{"step": "supervisor", "ms": 610, "input_tokens": 260, "output_tokens": 40}, "..."],
  "usage": {"input_tokens": 1450, "output_tokens": 210, "llm_calls": 3, "est_cost_usd": 0.0009},
  "latency_ms": 2900
}
```

`POST /api/chat/stream` takes the same body plus `sessionId` and returns NDJSON: one `step` line per agent, then a `final` line.

`POST /api/approve` with `{"actionId": "ACT-…", "orderId": "ORD-1003", "decision": "approve", "approver": "…"}` runs a pending action after checking the rules again.

`GET /api/actions/pending` lists the approvals queue.

`POST /api/simulate` with `{"count": 1-5}` creates synthetic orders (they expire after 24 hours); `GET /api/screening/recent` returns the latest screening decisions.

## Use it from Claude Code or Claude Desktop (MCP)

`mcp_server/server.py` exposes the live agent as MCP tools: `ask_order_ops` and `list_pending_approvals`.

```bash
pip install "mcp>=1.2" httpx
export ORDER_OPS_URL=https://apim-orderagent-dev-ar.azure-api.net/agent
export ORDER_OPS_KEY=<subscription key>
claude mcp add order-ops -- python mcp_server/server.py
```

There is deliberately no approve tool: an AI client can ask for a retry, but only a person in the console can approve it.

## Safety built into the code, not the prompt

- The order ID the model extracts must appear in the user's text, or it is dropped.
- Actions run only if code rules allow them, matching the policy document: only failed orders can be retried, at most 2 retries (Section 2.2), never after a refund (2.4), a Priority 2 integration ticket once retries are used up (2.3), no retry on high-risk orders, one open ticket per order.
- The order ID must be in the question or be the order already in focus in the conversation.
- Citation guard: a reply may only cite policy sections that appear in what the agents returned; otherwise the composer retries once, then the citation is removed in code.
- The rules are checked again at approval time, because the order may have changed.
- Approval writes use Cosmos DB ETags, so two people clicking Approve at once cannot run an action twice.
- Pending actions expire after 30 minutes.
- Questions are limited to 1,000 characters; the API Management key has per-minute and per-day caps.

## Run the tests (no Azure needed)

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

The tests use a fake model, a fake search and an in-memory database, so they are fast, free and run in GitHub Actions on every push.

## Evaluate the live agent

```bash
export AGENT_URL=https://<apim-name>.azure-api.net/agent/chat
export AGENT_KEY=<subscription key>
python evals/run_evals.py
```

26 cases in `evals/cases.jsonl` cover policy (with the exact section that must be cited), order lookups, mixed questions, risk, actions that should and should not be allowed, multi-turn follow-ups, and a prompt-injection attempt. The runner reports routing accuracy, answer accuracy, action accuracy, p50 and p95 latency, model calls, tokens and cost, and saves each run to `evals/results/` so runs can be compared.

## Set up Cosmos DB

In Azure Cloud Shell (Bash): `FUNC_APP=<function app name> bash scripts/setup-cosmos.sh`, then `bash scripts/setup-apim.sh` for the API Management operations, then `python3 scripts/seed_cosmos.py` to load the eleven sample orders in `data/orders.json`. Running the seed again resets the orders after a demo.

## Layout

```
function_app.py        HTTP endpoints
orderops/graph.py      LangGraph wiring: supervisor, parallel fan-out, deferred composer
orderops/agents.py     the agents, prompts, and the approval step
orderops/guardrails.py plan validation, business rules, citation guard
orderops/risk.py       explainable risk score
orderops/service.py    conversation memory around the graph
orderops/repository.py Cosmos DB access (and an in-memory version for tests)
evals/                 evaluation cases and runner
mcp_server/            MCP server for Claude Code / Claude Desktop
web/index.html         the ops console
tests/                 unit tests with fakes
labs/01-rag-local/     the local RAG lab this project started from
```

All data is synthetic. Built by Arvin Azawi with AI assistance (Claude Code); every part was reviewed and is explained in the architecture notes.
