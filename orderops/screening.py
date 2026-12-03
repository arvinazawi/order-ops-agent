"""Real-time screening: fast path and slow path.

Fast path (milliseconds, no AI): when an order is created or changes, the Cosmos DB
change feed triggers a Function that runs the identity checks and the risk rules,
and writes the decision (pass / review / hold) to the audit trail. A "hold" opens a
case for an analyst. Nothing here waits on a model.

Slow path (seconds, AI): after the decision is saved, the model writes a short
explanation for the analyst. If the model is slow or down, the decision still stands;
only the explanation is missing.

This is the same split used in real-time fraud decisioning: decide with fast,
deterministic logic on the hot path; use heavier analysis off it.
"""

import json
import time
from datetime import datetime, timezone

from . import audit, config, identity, risk

EXPLAIN_PROMPT = """You explain an automated order-screening decision to a fraud analyst at Contoso.
Use ONLY the decision JSON given. In 2 or 3 short sentences: state the outcome, the main reasons
(using the signals and identity checks), and what the analyst should check first.
This is a rules screen on synthetic demo data: do not call it fraud and do not invent facts."""

SCREEN_FIELDS = ("status", "total", "paymentAttempts", "accountAgeDays", "billingShippingMismatch",
                 "addressChangedAfterOrder", "shippingMethod", "emailAgeDays", "phoneMatchesBilling",
                 "ipCountry", "billingCountry", "addressMonths")


def _lag_ms(created_at: str | None) -> int | None:
    if not created_at:
        return None
    try:
        created = datetime.fromisoformat(created_at)
        return max(0, round((datetime.now(timezone.utc) - created).total_seconds() * 1000))
    except ValueError:
        return None


def screen(order: dict, repo) -> dict:
    """Fast path. Deterministic, no network calls except the one audit write."""
    started = time.perf_counter()
    idv = identity.check(order)
    r = risk.assess(order)
    outcome = config.SCREENING_OUTCOMES[r["level"]]
    fast_ms = round((time.perf_counter() - started) * 1000, 2)
    version = order.get("_ts") or order.get("_etag") or "v0"
    doc = audit.record(
        repo, order["id"], kind="screening", actor="system", agent="screening (change feed)",
        outcome=outcome,
        id=f"SCR-{order['id']}-{version}",  # one decision per order version: retries overwrite
        score=r["score"], level=r["level"], signals=r["signals"],
        identity={"verdict": idv["verdict"], "failed": [c["description"] for c in idv["checks"] if not c["passed"]]},
        inputs={k: order.get(k) for k in SCREEN_FIELDS},
        caseOpened=outcome == "hold",
        fastPathMs=fast_ms,
        orderCreatedAt=order.get("createdAt"),
        lagMs=_lag_ms(order.get("createdAt")),
        simulated=bool(order.get("simulated")),
    )
    return doc


def explain(doc: dict, llm, repo) -> dict:
    """Slow path. Adds the analyst explanation to the saved decision."""
    started = time.perf_counter()
    facts = {k: doc.get(k) for k in ("orderId", "outcome", "score", "level", "signals", "identity", "caseOpened")}
    result = llm.complete(EXPLAIN_PROMPT, json.dumps(facts, default=str), max_output_tokens=160)
    doc.update(
        explanation=result.text,
        explanationMs=round((time.perf_counter() - started) * 1000),
        model=audit.model_name(),
        promptVersion=audit.prompt_version(EXPLAIN_PROMPT),
        tokens=result.input_tokens + result.output_tokens,
    )
    try:
        repo.add_decision(doc)
    except Exception:
        pass
    return doc
