import os

# Business rules live in code, not in the prompt, so the model cannot talk its way past them.
# Values match the deployed policy document (Contoso Customer Order Policy v1.0).
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "2"))        # Section 2.2
APPROVAL_TTL_MINUTES = int(os.environ.get("APPROVAL_TTL_MINUTES", "30"))
MAX_QUESTION_CHARS = 1000
SESSION_TURNS = 6            # conversation memory window: last N turns only, to cap tokens
RISK_HIGH = 60               # risk score at or above this blocks automatic retries
RISK_MEDIUM = 30

# Approximate list price per 1M tokens for gpt-4.1-mini. Check your own rate card.
PRICE_INPUT_PER_M = float(os.environ.get("PRICE_INPUT_PER_M", "0.40"))
PRICE_OUTPUT_PER_M = float(os.environ.get("PRICE_OUTPUT_PER_M", "1.60"))


def estimate_cost(input_tokens: int, output_tokens: int) -> float:
    return round(
        input_tokens / 1_000_000 * PRICE_INPUT_PER_M
        + output_tokens / 1_000_000 * PRICE_OUTPUT_PER_M,
        6,
    )

# Recorded with every decision, so an auditor can tell which rules produced it.
# Bump this whenever risk.py, identity.py or the action rules in guardrails.py change.
RULES_VERSION = "rules-2026-12-02.2"
SCREENING_OUTCOMES = {"low": "pass", "medium": "review", "high": "hold"}
