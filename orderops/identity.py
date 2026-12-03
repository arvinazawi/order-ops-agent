"""Identity check: do the identity details on the order hang together?

Deterministic consistency checks on SYNTHETIC fields. This is a demo of where an
identity-verification step sits in the agent design, not an identity product:
a real system would call a verification service here and keep the same shape
(named checks, pass/fail, a verdict the risk step can use).
"""

DISPOSABLE_DOMAINS = {"mailinator.test", "tempmail.test", "throwaway.test"}

CHECKS = [
    ("email_age", "Email address has been in use for at least 90 days",
     lambda o: o.get("emailAgeDays", 999) >= 90),
    ("email_domain", "Email is not from a disposable-mail domain",
     lambda o: (o.get("email") or "").split("@")[-1].lower() not in DISPOSABLE_DOMAINS),
    ("phone_billing", "Phone number matches the billing record",
     lambda o: o.get("phoneMatchesBilling", True)),
    ("ip_country", "Order placed from the billing country",
     lambda o: not o.get("ipCountry") or o.get("ipCountry") == o.get("billingCountry")),
    ("address_history", "Billing address on file for at least 6 months",
     lambda o: o.get("addressMonths", 99) >= 6),
]


def check(order: dict) -> dict:
    results = [{"check": key, "description": text, "passed": bool(fn(order))} for key, text, fn in CHECKS]
    failed = sum(not r["passed"] for r in results)
    verdict = "verified" if failed == 0 else "partial" if failed <= 2 else "unverified"
    return {"order_id": order.get("id"), "verdict": verdict, "failed": failed, "checks": results}
