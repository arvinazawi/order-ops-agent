"""Synthetic order generator for the live screening demo.

Every order is fake (names, emails on .test / example.com domains) and expires from
Cosmos DB after 24 hours (per-item TTL), so the demo cleans up after itself.
"""

import random
from datetime import datetime, timezone

FIRST = ["Alex", "Sam", "Jordan", "Taylor", "Riley", "Casey", "Morgan", "Jamie", "Avery", "Quinn"]
LAST = ["Lee", "Patel", "Garcia", "Nguyen", "Smith", "Okafor", "Rossi", "Kim", "Silva", "Novak"]

PROFILES = {  # name: (weight, field overrides)
    "clean": (0.6, dict(paymentAttempts=1, accountAgeDays=(200, 3000), emailAgeDays=(400, 4000),
                        phoneMatchesBilling=True, ipCountry="US", addressMonths=(12, 120),
                        billingShippingMismatch=False, addressChangedAfterOrder=False, total=(15, 250))),
    "new_customer": (0.25, dict(paymentAttempts=(1, 2), accountAgeDays=(1, 6), emailAgeDays=(10, 80),
                                phoneMatchesBilling=True, ipCountry="US", addressMonths=(1, 5),
                                billingShippingMismatch=False, addressChangedAfterOrder=False, total=(80, 700))),
    "suspicious": (0.15, dict(paymentAttempts=(3, 6), accountAgeDays=(0, 3), emailAgeDays=(0, 5),
                              phoneMatchesBilling=False, ipCountry="RO", addressMonths=0,
                              billingShippingMismatch=True, addressChangedAfterOrder=True, total=(400, 1500))),
}


def _pick(rng, v):
    return rng.randint(*v) if isinstance(v, tuple) else v


def make_orders(count: int, rng: random.Random | None = None) -> list[dict]:
    rng = rng or random.Random()
    names, weights = zip(*[(k, w) for k, (w, _) in PROFILES.items()])
    orders = []
    for _ in range(count):
        profile = rng.choices(names, weights=weights)[0]
        fields = {k: _pick(rng, v) for k, v in PROFILES[profile][1].items()}
        first, last = rng.choice(FIRST), rng.choice(LAST)
        domain = "tempmail.test" if profile == "suspicious" else "example.com"
        now = datetime.now(timezone.utc)
        orders.append({
            "id": f"ORD-{rng.randint(200000, 999999)}",
            "customerName": f"{first} {last}",
            "email": f"{first.lower()}.{last.lower()}{rng.randint(1, 99)}@{domain}",
            "status": "placed",
            "placedAt": now.date().isoformat(),
            "createdAt": now.isoformat(timespec="milliseconds"),
            "shippingMethod": "express" if profile != "clean" and rng.random() < 0.6 else "standard",
            "billingCountry": "US",
            "retryCount": 0,
            "openTicketId": None,
            "paymentRefunded": False,
            "events": [{"at": now.isoformat(timespec="seconds"), "type": "placed (simulated)"}],
            "simulated": True,
            "profile": profile,
            "ttl": 86400,
            **fields,
        })
        orders[-1]["total"] = float(orders[-1]["total"]) + rng.choice([0.0, 0.49, 0.99])
    return orders
