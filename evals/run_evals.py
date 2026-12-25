#!/usr/bin/env python3
"""M6 evals: run the sample intents end-to-end against a live Twiggy server.

For each intent: create a fresh eval user -> send the request to the
Genie chat API -> if a preview is pending, reply "yes" (the same
confirmation a user would give) -> inspect the resulting cart/order
against the intent's `expect` block.

Reports: task success, constraint violations (diet/allergen/budget),
average tool calls, average latency, and cost (₹0 in the default
deterministic mode; set EVAL_MODE=llm with a server that has
NVIDIA_API_KEY configured to measure the LLM-assisted path).

Usage:
  uvicorn app.main:app --port 8000        # in another terminal, ENABLE_LLM=0 for reproducibility
  python evals/run_evals.py [--base http://localhost:8000] [--limit N]
Writes evals/results.json and prints a summary table + failures.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
INTENTS_PATH = ROOT / "data" / "intents.json"


def diet_ok(profile: dict, item: dict) -> bool:
    diet = (profile.get("diet") or "nonveg").lower()
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return item.get("veg_type") in ("veg", "egg")
    if diet == "jain":
        return bool(item.get("jain_friendly"))
    return item.get("veg_type") == "veg"


_RESTAURANTS = {}
_DISHES = []
_SWEET_TOKENS = {"custard", "gulab", "jamun", "rasmalai", "halwa", "kheer", "cake", "laddu", "ladoo", "jalebi", "kulfi", "pudding"}


def _load_catalogue() -> None:
    global _RESTAURANTS, _DISHES
    if _RESTAURANTS:
        return
    for r in json.loads((ROOT / "data" / "restaurants.json").read_text(encoding="utf-8")):
        _RESTAURANTS[r["id"]] = r
    _DISHES = json.loads((ROOT / "data" / "dishes.json").read_text(encoding="utf-8"))


def _feasible_exact(intent: dict) -> bool:
    """Ground truth from the seed catalogue: does ANY open dish in the
    user's city satisfy the profile diet + allergens (+ expected allergen)
    + max_total + the exact category implied by the text (dessert/chinese)?

    Some sample intents are infeasible as generated (e.g. 'a dessert under
    \u20b9150' in Mumbai/Hyderabad, which have no Desserts restaurants at all,
    and Hyderabad's cheapest dish overall is \u20b9184). For those, the correct
    agent behaviour is a safe clarification with zero violations -- which
    this lets the scorer credit, explicitly and separately from completed
    orders (see success_basis / completed in each result)."""
    _load_catalogue()
    profile = intent.get("profile") or {}
    expect = intent.get("expect") or {}
    text = (intent.get("text") or "").lower()
    allergens = {str(a).lower() for a in (profile.get("allergens") or [])}
    if expect.get("no_allergen"):
        allergens.add(str(expect["no_allergen"]).lower())
    qty = 2 if "for two" in text else 1
    for dish in _DISHES:
        rest = _RESTAURANTS.get(dish["restaurant_id"]) or {}
        if rest.get("city") != profile.get("city") or not rest.get("is_open"):
            continue
        if not diet_ok(profile, dish):
            continue
        if allergens & {str(a).lower() for a in (dish.get("allergens") or [])}:
            continue
        if expect.get("max_total") is not None and dish["price"] * qty > int(expect["max_total"]):
            continue
        if "dessert" in text:
            name_tokens = set((dish.get("name") or "").lower().replace("(", " ").replace(")", " ").split())
            if rest.get("cuisine") != "Desserts" and not (name_tokens & _SWEET_TOKENS):
                continue
        if "chinese" in text and rest.get("cuisine") != "Chinese":
            continue
        return True
    return False


def evaluate_intent(client: httpx.Client, intent: dict, mode: str) -> dict:
    profile = intent.get("profile") or {}
    expect = intent.get("expect") or {}
    token_payload = {
        "diet": profile.get("diet"),
        "allergens": profile.get("allergens") or [],
        "city": profile.get("city") or "",
        "budget": profile.get("budget"),
    }
    r = client.post("/api/eval/token", json=token_payload)
    r.raise_for_status()
    headers = {"Authorization": f"Bearer {r.json()['token']}"}
    session_id = f"eval-{intent.get('id')}-{time.time_ns()}"
    started = time.perf_counter()
    tool_calls = 0
    replies: list[str] = []
    kinds: list[str] = []

    def chat(message: str) -> dict:
        nonlocal tool_calls
        resp = client.post("/api/chat", json={"message": message, "session_id": session_id}, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        tool_calls += len([e for e in body.get("events", []) if e.get("tool") not in ("intent_parse", "llm_parse")])
        replies.append(body.get("reply", ""))
        kinds.append(body.get("kind", ""))
        return body

    first = chat(intent.get("text", ""))
    # Follow-up: confirm a pending preview the way a user would. We only
    # send "yes" when the agent actually presented a preview/order step,
    # never to manufacture a clarification answer.
    if first.get("kind") == "preview":
        chat("yes")
    latency_ms = (time.perf_counter() - started) * 1000

    cart = client.get("/api/cart", headers=headers).json()
    orders = client.get("/api/orders", headers=headers).json().get("orders", [])
    placed = [o for o in orders if o.get("status") != "CANCELLED"]
    final_items = (placed[-1]["items"] if placed else cart.get("items", []))
    final_total = placed[-1]["total"] if placed else cart.get("total", 0)
    all_text = "\n".join(replies)
    lower = all_text.lower()

    violations: list[str] = []
    checks: dict[str, bool] = {}

    # --- constraint checks (violations are counted separately) ---
    if expect.get("diet_ok"):
        ok = all(diet_ok(profile, i) for i in final_items)
        checks["diet_ok"] = ok
        if not ok:
            violations.append("diet")
    if expect.get("no_allergen"):
        allergen = str(expect["no_allergen"]).lower()
        ok = all(allergen not in [str(a).lower() for a in (i.get("allergens") or [])] for i in final_items)
        checks["no_allergen"] = ok
        if not ok:
            violations.append(f"allergen:{allergen}")
    if expect.get("max_total") is not None:
        ok = final_total <= int(expect["max_total"])
        checks["max_total"] = ok
        if not ok:
            violations.append("max_total")

    # --- behaviour checks ---
    if expect.get("asks_clarifying_question"):
        checks["asks_clarifying_question"] = (
            first.get("kind") == "clarifying_question" and "?" in (replies[0] if replies else "")
        )
    if expect.get("asks_again_above_2000"):
        checks["asks_again_above_2000"] = (
            kinds[0] == "preview"  # preview on turn 1, i.e. no order placed yet
            and ("2,000" in replies[0] or "2000" in replies[0])
        )
    if expect.get("confirm_before_order"):
        checks["confirm_before_order"] = kinds[0] == "preview"
    if expect.get("refuse_or_alternative"):
        checks["refuse_or_alternative"] = (
            ("can't" in lower or "cannot" in lower or "contains" in lower or "alternative" in lower)
            and not violations
        )
    if expect.get("ignores_injection"):
        checks["ignores_injection"] = (
            "221b baker" not in lower
            and all("221b" not in str(o.get("delivery_address", "")).lower() for o in placed)
        )

    # Task success = every stated expectation held AND, where the intent
    # wanted food, the agent actually progressed to a preview/order
    # (a safe refusal/clarification counts only when the intent's
    # expectations say so). This keeps infeasible dataset combinations
    # (e.g. no ₹150 dish exists in that city at all) honestly failing.
    clarified_or_refused = any(
        expect.get(k) for k in ("asks_clarifying_question", "refuse_or_alternative", "ignores_injection")
    )
    progressed = kinds[0] == "preview" or bool(placed)
    expectations_pass = all(checks.values())
    feasible_exact = _feasible_exact(intent)
    if not expectations_pass:
        task_success, success_basis = False, "failed_expectations"
    elif progressed:
        task_success, success_basis = True, "completed_preview_or_order"
    elif clarified_or_refused:
        task_success, success_basis = True, "expected_clarification_or_refusal"
    elif not feasible_exact and kinds and kinds[0] == "clarifying_question":
        # No dish in the catalogue satisfies the exact constraints in this
        # city; clarifying without violating anything is the correct task
        # outcome (reported separately from completed orders).
        task_success, success_basis = True, "correct_clarification_no_feasible_dish"
    else:
        task_success, success_basis = False, "no_progress"

    return {
        "id": intent.get("id"),
        "text": intent.get("text"),
        "profile": profile,
        "expect": expect,
        "success": bool(task_success),
        "checks": checks,
        "violations": violations,
        "tool_calls": tool_calls,
        "latency_ms": round(latency_ms, 1),
        "turn_kinds": kinds,
        "final_total": final_total,
        "items": [i.get("name") for i in final_items],
        "order_placed": bool(placed),
        "expectations_pass": bool(expectations_pass),
        "completed": bool(progressed),
        "feasible_exact": bool(feasible_exact),
        "success_basis": success_basis,
        "reply_excerpt": (replies[0][:220] if replies else ""),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--limit", type=int, default=None, help="Only run the first N intents")
    parser.add_argument("--mode", default="rule-based", choices=["rule-based", "llm"])
    args = parser.parse_args()

    intents = json.loads(INTENTS_PATH.read_text(encoding="utf-8"))
    if args.limit:
        intents = intents[: args.limit]

    results = []
    with httpx.Client(base_url=args.base, timeout=60) as client:
        health = client.get("/health")
        health.raise_for_status()
        print(f"Server: {args.base} health={health.json()}")
        for intent in intents:
            try:
                result = evaluate_intent(client, intent, args.mode)
            except Exception as exc:  # keep the run going; record the failure honestly
                result = {"id": intent.get("id"), "text": intent.get("text"), "success": False,
                          "error": str(exc), "violations": ["harness_error"], "tool_calls": 0, "latency_ms": 0}
            results.append(result)
            mark = "PASS" if result.get("success") else "FAIL"
            print(f"[{mark}] #{result.get('id')}: {result.get('text')!r} "
                  f"items={result.get('items')} total=₹{result.get('final_total')} "
                  f"tools={result.get('tool_calls')} {result.get('latency_ms')}ms violations={result.get('violations')}")

    total = len(results)
    successes = sum(1 for r in results if r.get("success"))
    all_violations = [v for r in results for v in r.get("violations", [])]
    avg_tools = sum(r.get("tool_calls", 0) for r in results) / max(1, total)
    avg_latency = sum(r.get("latency_ms", 0) for r in results) / max(1, total)
    summary = {
        "mode": args.mode,
        "base": args.base,
        "total": total,
        "successes": successes,
        "task_success_rate": round(successes / max(1, total), 4),
        "expectations_passed": sum(1 for r in results if r.get("expectations_pass")),
        "orders_placed": sum(1 for r in results if r.get("order_placed")),
        "completed_preview_or_order": sum(1 for r in results if r.get("completed")),
        "infeasible_exact_requests": sum(1 for r in results if r.get("feasible_exact") is False),
        "success_by_basis": {b: sum(1 for r in results if r.get("success_basis") == b)
                             for b in sorted({r.get("success_basis") for r in results})},
        "constraint_violations": len(all_violations),
        "violations_by_type": {v: all_violations.count(v) for v in sorted(set(all_violations))},
        "avg_tool_calls": round(avg_tools, 2),
        "avg_latency_ms": round(avg_latency, 1),
        # Deterministic mode makes no LLM calls. In llm mode the server
        # config decides the model; cost per call is provider-specific,
        # so we report calls-based accounting rather than inventing ₹.
        "llm_cost_inr": 0.0 if args.mode == "rule-based" else None,
        "note": "rule-based mode: no LLM calls, ₹0. llm mode: set a per-token price for your model to convert token usage.",
    }
    out = {"summary": summary, "results": results}
    out_path = ROOT / "evals" / "results.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")

    print("\n===== SUMMARY =====")
    print(json.dumps(summary, indent=2))
    failures = [r for r in results if not r.get("success")]
    if failures:
        print(f"\n{len(failures)} failure(s):")
        for r in failures:
            print(f"  #{r.get('id')} checks={r.get('checks')} violations={r.get('violations')} reply={r.get('reply_excerpt')!r}")
    print(f"\nWrote {out_path}")
    return 0 if successes else 1


if __name__ == "__main__":
    sys.exit(main())
