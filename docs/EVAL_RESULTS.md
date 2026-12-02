# Eval results log

Live API, 20 cases (`evals/cases.jsonl`), gpt-4.1-mini, Azure Functions Flex Consumption.

| Run | Date | Passed | Routing | Answer | Action | p50 | p95 | Avg model calls | Avg tokens | Cost (20 calls) |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2026-12-02 | 15/20 | 100% | 75% | 100% | 2.6 s | 4.0 s | 2.15 | 781 | $0.0089 |
| 2 | 2026-12-02 | 16/20 | 100% | 80% | 100% | 2.5 s | 5.3 s | 2.15 | 795 | $0.0088 |

## What run 1 found
- **Made-up citation.** On "Please retry ORD-1003" (no policy agent in the route) the composer still cited "Section 3.4". Fix: composer may cite only sections present in the policy answer, and the eval now fails any answer that cites a section when the policy agent did not run.
- **Eval wording too strict** on "order not found" ("no such order exists" was not in the accepted phrases). Fixed in the eval, not the agent.
- **The deployed index is not the lab document.** The live policy says cancellation is free until *Shipped* (Section 4.1); the eval expected the lab's *picking*. Expectation now accepts both.

## Still failing (retrieval, not routing)
`pol-refund-time`, `pol-damaged`, `pol-return-window` (flaky), `mix-return-old`. The trace shows the policy agent receives **1 chunk** for these questions and answers "the policy does not specify". Routing and actions are 100%, so the gap is retrieval quality. Next step: section-based chunking in the index and checking top-k, then re-run and compare against run 2.
