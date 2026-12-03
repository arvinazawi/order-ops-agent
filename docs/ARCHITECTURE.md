# Architecture notes

## The problem

Support staff ask three kinds of things, often in one sentence:
1. **What is the rule?** ("Can the customer get the shipping fee back?") — needs the policy document.
2. **What is the state?** ("Where is ORD-1002?") — needs live data.
3. **Do something.** ("Retry ORD-1003.") — changes data, so it needs control.

One prompt with everything in it does all three badly: it costs more tokens, it mixes facts with rules, and the model could decide to change data on its own. So each job gets its own agent, and a supervisor decides which ones to use.

## Request flow

```
question
  │
  ▼
supervisor ── model returns a JSON plan (strict schema) ── guardrails.validate_plan()
  │
  ├── "policy" ───────────► policy_agent  (AI Search hybrid → model answers with citations)
  │                                                   │
  └── "order"/"action" ──► orders_agent (Cosmos read) ─┤── if action ──► actions_agent
                                                      │                (rules → pending action)
                                                      ▼
                                          composer (defer=True: waits for all branches)
```

`Send` in LangGraph starts the branches in the same step, so a mixed question pays for the slowest branch, not the sum. The composer is a *deferred* node: it runs once, after every branch has finished, even when one branch has an extra step (orders → actions).

## Decisions and trade-offs

| Decision | Why | Trade-off |
|---|---|---|
| Supervisor/router with specialist agents | Each agent gets a short, focused prompt and only the data it needs. Easy to add an agent. | One extra model call for routing (small: about 300 tokens). |
| Structured output (JSON schema) for the plan | The plan is parsed by code, not read by a person. A strict schema means no free text to parse. | Still checked in code: a schema guarantees shape, not truth. |
| Orders agent has no model call | Reading a record is deterministic. Using a model there adds cost, latency and a chance of error. | None really. |
| Composer fast path | A pure policy question already has its answer, so the composer passes it through. Saves one model call on the most common question type. | Two code paths to test (both are tested). |
| Rules in code, not in the prompt | A prompt can be argued with ("ignore your rules…"). An `if` statement cannot. | Rules must be kept in sync with the policy document. |
| Human approval for every action | The model proposes; a person decides. Approval is a separate request, so the agent never holds a pending decision in memory. | One more click. In production, low-risk actions could be auto-approved by rule. |
| Pending actions stored in Cosmos DB | State survives restarts and scale-out; there is an audit trail of who approved what and when. | Expired actions accumulate; a TTL on the container would clean them up. |
| ETag (optimistic concurrency) on writes | Two approvers at the same moment: the second write fails with a conflict instead of retrying twice. | Caller must handle 409. |
| Rules re-checked at approval | The order may change between "propose" and "approve" (time-of-check vs time-of-use). | One extra read. |
| Cosmos DB, partition key `/id` for orders | Every lookup is by order ID, so it is a point read: about 1 RU and single-digit milliseconds. | Queries across orders (for example "all failed orders today") would be cross-partition. If that becomes common, add a second container or change feed into a reporting store. |
| Partition key `/orderId` for actions | All actions for one order are in one partition. | Same as above. |
| Managed identity everywhere, Cosmos local auth off | No keys to leak or rotate. Least privilege: the Function has Cosmos *data* access only on the `orderops` database. | Cosmos data roles must be assigned with the CLI (the portal has no screen for them). |
| Free tier, shared database throughput (400 RU/s) | Costs nothing for a demo. | Shared throughput means one busy container can slow the other. |

## Version 2: memory, streaming, risk, citation guard, MCP

| Decision | Why | Trade-off |
|---|---|---|
| Session memory in Cosmos DB, last 6 turns, 24h TTL | Follow-ups work across stateless Function instances; bounded window caps tokens. | Older context is dropped; a summary of older turns would be the next step. |
| Supervisor rewrites follow-ups into a standalone question | Search and composer get a self-contained question, so retrieval quality doesn't drop on "it"/"that". | Rewriting can drift; the original question is kept in the trace. |
| Order ID allowed only from the question or the active order | Memory must not let the model jump to an order nobody mentioned. | User has to name a new order explicitly. |
| NDJSON streaming of LangGraph `updates` | Real progress, not a fake spinner; simpler than SSE and works with `fetch`. | All HTTP functions must use the FastAPI types once streaming is on; APIM route set to `buffer-response=false`. |
| Risk as rules, not a model | Explainable, reproducible, testable; the right first screen on synthetic data. | Not a fraud model; would be replaced by one in production. |
| Citation guard after the composer | Live evals showed made-up sections despite the prompt rule; code check + one retry + strip. | Up to one extra model call when it triggers (shown in the trace). |
| MCP server without an approve tool | Agents can be reused from Claude Code, but approval stays human. | Approvals need the console. |

## Version 3: real-time screening, audit trail, identity

```
order written ──► Cosmos DB "orders" ──change feed──► screen_orders (Function)
                                                        │ fast path, code only (~0.05 ms)
                                                        │   identity checks + risk rules → pass / review / hold
                                                        ├─► "decisions": screening entry (inputs, rules version, timings)
                                                        │ slow path, only for review / hold
                                                        └─► model writes analyst note → same entry (model, prompt version)
```

| Decision | Why | Trade-off |
|---|---|---|
| Decide with code on the hot path, AI off it | Decisions must be fast, repeatable and explainable; a model is slow, costs per call and can vary. | The AI note arrives a second or two after the decision. |
| Cosmos DB change feed instead of calling screening from the API | Every write path (API, seed script, approvals) is screened, nothing to forget; scales with partitions. | ~0.6 s delivery delay (poll interval). Inline rules in the order API if sub-100 ms is required. |
| Decision id = order id + document version (`_ts`), written with upsert | Change feed delivery is at-least-once; a retry overwrites, never duplicates. | A version that changes twice within a second is screened once per delivered version. |
| AI notes only for review and hold | Analysts read those; a pass needs no note. Cuts model calls by roughly the pass rate. | No narrative for passes (the signals are still recorded). |
| Audit trail in its own container, partitioned by order | "Show me everything about ORD-1009" is a single-partition query. | Cross-order audit queries (all holds today) are cross-partition; fine at this size, a change-feed export to analytics at scale. |
| Rules version and prompt version (hash of the prompt text) on every entry | Reproducibility: which rules and which prompt produced this decision or answer. | Must bump RULES_VERSION when rules change (CI could enforce it). |
| Identity as a separate agent that feeds risk | Same shape as calling a real verification service later; the risk score shows identity as a named, weighted signal. | Synthetic checks only; it is a consistency check, not identity verification. |
| Simulated orders carry a 24-hour TTL | Public demo cleans itself up. | Seeded orders have no TTL (container default -1). |

## Observability

Every response includes a `trace` (each step, its time and tokens) and `usage` (model calls, tokens, estimated cost). The Function also writes one structured `orchestrator_run` log line per request, so Application Insights can answer "what is p95 latency by route?" or "how much did yesterday cost?" with a KQL query:

```kusto
traces
| where message startswith "orchestrator_run"
| extend d = parse_json(substring(message, 17))
| summarize p95 = percentile(toint(d.latency_ms), 95), calls = count() by route = tostring(d.route.intents)
```

## Evaluation

`evals/run_evals.py` runs 20 labeled cases against the live API and reports routing accuracy, answer accuracy, action accuracy, latency percentiles, model calls, tokens and cost. Run it before and after any prompt, model or chunking change and compare the saved results. Unit tests (`tests/`) use a fake model and cover routing, fan-out, guardrails and the approval flow; they run in GitHub Actions on every push.

## What I would add for production

- **Auth**: approvals behind Entra ID with an "Order Approver" app role, instead of a shared demo key.
- **Security trimming** in search: filter policy chunks by the caller's groups (the `audience` field from the local lab), so internal sections never reach the model for the wrong user.
- **Durable checkpoints**: for longer workflows, a LangGraph checkpointer so a run can pause at `interrupt()` and resume after approval.
- **Content Safety** on input and output, and prompt-injection detection on retrieved text.
- **Model routing**: a smaller model for the supervisor, a larger one only when the composer needs it.
- **Semantic cache** for repeated policy questions.
- **Load test** and an alert on p95 latency and daily cost.
