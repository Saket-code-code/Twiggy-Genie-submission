"""Optional LLM intent extraction (NVIDIA NIM / any OpenAI-compatible API).

Safety design: the LLM sees ONLY the user's message, their profile
constraints and a short chat history. It never sees restaurant/menu
data, so menu prompt-injections cannot reach it. It returns a proposed
structured intent; deterministic code merges it (stricter wins), checks
specificity, enforces every guardrail and executes the service tools.
If the LLM is unset, slow, or returns junk, the rule-based parser in
agent.py is used unchanged -- the live demo never depends on a quota.
"""
from __future__ import annotations

import json
import re

import httpx

from .config import ENABLE_LLM, LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_TIMEOUT_SECONDS

_SYSTEM = """You extract food-ordering constraints from a user message.
Return ONLY a JSON object with these keys (null when unknown):
{"cuisine": str|null, "dish_query": str|null, "restaurant_query": str|null,
 "max_total": int|null, "quantity": int, "min_spice": int|null,
 "max_spice": int|null, "max_eta_minutes": int|null,
 "extra_allergens": [str], "wants_jain": bool, "wants_mild": bool}
Canonical cuisines: South Indian, North Indian, Chinese, Biryani, Desserts, Seafood, Healthy, Street Food.
Allergens are from: peanut, dairy, gluten, soy, egg, shellfish, tree_nut.
Understand Hinglish (e.g. "kuch spicy lao", "bina peanut", "do kar do").
Never invent a dish the user did not ask for. Output JSON only."""


def extract_intent_with_llm(text: str, profile: dict, history: list[str] | None = None) -> dict | None:
    if not ENABLE_LLM:
        return None
    context = {
        "user_profile_for_context_only": profile,
        "recent_messages": (history or [])[-6:],
        "user_message": text,
    }
    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": json.dumps(context)},
        ],
        "temperature": 0,
        "max_tokens": 300,
    }
    try:
        response = httpx.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json=payload,
            timeout=LLM_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        match = re.search(r"\{.*\}", content, flags=re.S)
        if not match:
            return None
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None
