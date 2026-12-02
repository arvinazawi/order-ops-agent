# order-ops-agent

A multi-agent assistant for order support staff, running on Azure. A supervisor agent reads each question and sends it to the right specialists, in parallel when a question needs more than one:

| Agent | What it does | Model call? |
|---|---|---|
| **Supervisor** | Turns the question into a JSON plan (intents, order ID, action). Code checks the plan before anything runs. | Yes, small |
| **Policy agent** | RAG: hybrid search in Azure AI Search, then answers only from the policy text, with section citations. | Yes |
| **Orders agent** | Reads the order from Cosmos DB (a point read, about 1 RU). | No |
| **Actions agent** | Checks business rules in code, then saves a *pending* action. Nothing changes until a person approves. | No |
| **Composer** | Merges the results into one reply. Skipped when the policy answer is already the full answer. | Sometimes |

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

`POST /api/approve` with `{"actionId": "ACT-…", "orderId": "ORD-1003", "decision": "approve", "approver": "…"}` runs a pending action after checking the rules again.

## Safety built into the code, not the prompt

- The order ID the model extracts must appear in the user's text, or it is dropped.
- Actions run only if code rules allow them (only failed orders can be retried, at most 3 retries, one open ticket per order).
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

Twenty cases in `evals/cases.jsonl` cover policy, order lookups, mixed questions, actions that should and should not be allowed, and two prompt-injection attempts. The runner reports routing accuracy, answer accuracy, action accuracy, p50 and p95 latency, model calls, tokens and cost, and saves each run to `evals/results/` so runs can be compared.

## Set up Cosmos DB

In Azure Cloud Shell (Bash): `FUNC_APP=<function app name> bash scripts/setup-cosmos.sh`, then `python3 scripts/seed_cosmos.py` to load the eight sample orders in `data/orders.json`. Running the seed again resets the orders after a demo.

## Layout

```
function_app.py        HTTP endpoints
orderops/graph.py      LangGraph wiring: supervisor, parallel fan-out, deferred composer
orderops/agents.py     the agents, prompts, and the approval step
orderops/guardrails.py plan validation and business rules
orderops/repository.py Cosmos DB access (and an in-memory version for tests)
evals/                 evaluation cases and runner
tests/                 unit tests with fakes
labs/01-rag-local/     the local RAG lab this project started from
```

All data is synthetic. Built by Arvin Azawi with AI assistance (Claude Code); every part was reviewed and is explained in the architecture notes.
