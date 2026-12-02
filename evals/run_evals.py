"""Evaluation runner: measures routing accuracy, answer checks, latency and cost.

Against the live API (through API Management):
    export AGENT_URL=https://<apim>.azure-api.net/agent/chat
    export AGENT_KEY=<subscription key>
    python evals/run_evals.py

Results print as a table and are saved to evals/results/<timestamp>.json, so you
can compare runs before and after a prompt or model change.
"""

import json
import os
import statistics
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent


def call_api(question: str, session_id: str | None = None) -> dict:
    req = urllib.request.Request(
        os.environ["AGENT_URL"],
        data=json.dumps({"question": question, "sessionId": session_id}).encode(),
        headers={"Content-Type": "application/json",
                 "Ocp-Apim-Subscription-Key": os.environ.get("AGENT_KEY", "")},
        method="POST",
    )
    started = time.perf_counter()
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read())
    data["client_ms"] = round((time.perf_counter() - started) * 1000)
    return data


def score(case: dict, result: dict) -> dict:
    route = result.get("route", {})
    routing_ok = (
        sorted(route.get("intents", [])) == sorted(case["intents"])
        and route.get("order_id") == case["order_id"]
        and route.get("action", "none") == case["action"]
    )
    answer = result.get("answer", "").lower()
    expect = case.get("expect_any", [])
    answer_ok = not expect or any(e.lower() in answer for e in expect)
    if case.get("expect_cite") and case["expect_cite"] not in answer:
        answer_ok = False  # right answer must also cite the right section
    # A citation must come from the agents: the policy answer (when the policy agent ran)
    # or the rule check of an action. Anything else is made up.
    import re
    cited = set(re.findall(r"section\s+(\d+\.\d+)", answer))
    if "policy" not in route.get("intents", []):
        allowed = set(re.findall(r"section\s+(\d+\.\d+)", str(result.get("action_result") or "").lower()))
        if cited - allowed:
            answer_ok = False
    pending_ok = True
    if "expect_pending" in case:
        pending_ok = bool(result.get("pending_action")) == case["expect_pending"]
    return {"routing_ok": routing_ok, "answer_ok": answer_ok, "pending_ok": pending_ok,
            "pass": routing_ok and answer_ok and pending_ok}


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def main():
    cases = [json.loads(line) for line in (HERE / "cases.jsonl").read_text().splitlines() if line.strip()]
    only = sys.argv[1:]
    if only:
        cases = [c for c in cases if c["id"] in only]

    rows = []
    for case in cases:
        try:
            session_id = None
            if case.get("setup"):  # multi-turn: earlier questions in the same conversation
                session_id = f"eval-{case['id']}-{int(time.time())}"
                for q in case["setup"]:
                    call_api(q, session_id)
                    time.sleep(3.5)
            result = call_api(case["question"], session_id)
            s = score(case, result)
        except Exception as exc:  # keep going; a failed call is a failed case
            result, s = {"error": str(exc)}, {"routing_ok": False, "answer_ok": False,
                                              "pending_ok": False, "pass": False}
        rows.append({"id": case["id"], **s,
                     "got_route": result.get("route"),
                     "latency_ms": result.get("latency_ms"),
                     "client_ms": result.get("client_ms"),
                     "usage": result.get("usage"),
                     "answer": result.get("answer", result.get("error", ""))})
        mark = "PASS" if s["pass"] else "FAIL"
        print(f"{mark}  {case['id']:<24} route={'ok' if s['routing_ok'] else 'X'} "
              f"answer={'ok' if s['answer_ok'] else 'X'} action={'ok' if s['pending_ok'] else 'X'} "
              f"{result.get('latency_ms', '-')} ms")
        time.sleep(3.5)  # stay under the API Management demo rate limit (20 per minute)

    ok = [r for r in rows if r["usage"]]
    lat = [r["latency_ms"] for r in ok]
    summary = {
        "cases": len(rows),
        "passed": sum(r["pass"] for r in rows),
        "routing_accuracy": round(sum(r["routing_ok"] for r in rows) / len(rows), 3),
        "answer_accuracy": round(sum(r["answer_ok"] for r in rows) / len(rows), 3),
        "action_accuracy": round(sum(r["pending_ok"] for r in rows) / len(rows), 3),
        "latency_p50_ms": pct(lat, 50) if lat else None,
        "latency_p95_ms": pct(lat, 95) if lat else None,
        "avg_llm_calls": round(statistics.mean(r["usage"]["llm_calls"] for r in ok), 2) if ok else None,
        "avg_tokens": round(statistics.mean(r["usage"]["input_tokens"] + r["usage"]["output_tokens"]
                                            for r in ok)) if ok else None,
        "total_cost_usd": round(sum(r["usage"]["est_cost_usd"] for r in ok), 5) if ok else None,
    }
    print("\n" + json.dumps(summary, indent=2))
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    path = out / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2))
    print(f"Saved {path}")


if __name__ == "__main__":
    main()
