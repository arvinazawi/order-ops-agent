"""Risk review: deterministic signals on the (synthetic) order data.

This is NOT a fraud model. It is a transparent rules score, the kind of first-pass
screen a support team uses to decide "look closer before acting". Every point in
the score has a named reason, so the composer can explain it and an auditor can
reproduce it (the rules version is recorded with every decision). A real system
would call a trained model or a fraud service here; the agent design stays the same.
"""

from . import config, identity

# (field check, points, explanation)
SIGNALS = [
    (lambda o: o.get("paymentAttempts", 1) >= 3, 30, "{paymentAttempts} payment attempts on one order"),
    (lambda o: o.get("accountAgeDays", 999) < 7, 20, "customer account is {accountAgeDays} days old"),
    (lambda o: o.get("billingShippingMismatch", False), 20, "billing and shipping countries differ"),
    (lambda o: o.get("addressChangedAfterOrder", False), 20, "shipping address changed after the order was placed"),
    (lambda o: (o.get("total") or 0) > 500, 10, "order total {total} is over 500"),
    (lambda o: o.get("shippingMethod") == "express" and o.get("accountAgeDays", 999) < 7, 10,
     "express shipping on a new account"),
]
IDENTITY_POINTS = {"verified": 0, "partial": 10, "unverified": 25}


def assess(order: dict) -> dict:
    score, reasons = 0, []
    for check, points, text in SIGNALS:
        if check(order):
            score += points
            reasons.append({"points": points, "reason": text.format(**{k: order.get(k) for k in
                            ("paymentAttempts", "accountAgeDays", "total")})})
    idv = identity.check(order)
    if IDENTITY_POINTS[idv["verdict"]]:
        points = IDENTITY_POINTS[idv["verdict"]]
        score += points
        reasons.append({"points": points, "reason": f"identity {idv['verdict']} ({idv['failed']} of "
                                                    f"{len(idv['checks'])} checks failed)"})
    score = min(score, 100)
    level = "high" if score >= config.RISK_HIGH else "medium" if score >= config.RISK_MEDIUM else "low"
    return {"order_id": order.get("id"), "score": score, "level": level, "signals": reasons,
            "identity": idv["verdict"], "rules_version": config.RULES_VERSION}
