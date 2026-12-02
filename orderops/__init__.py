"""Order Ops multi-agent orchestrator.

A supervisor routes each question to specialist agents:
- policy agent:  answers from the policy document (RAG over Azure AI Search)
- orders agent:  reads live order data from Cosmos DB
- actions agent: proposes retry_order / create_ticket, checked by code rules,
                 and executed only after a human approves it
A composer merges the results into one answer.
"""
