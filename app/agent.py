"""Genie agent: natural-language ordering on the same service tools as MCP.

Design (the walkthrough story):
  * The LLM (if configured) only *proposes* structured constraints.
    Deterministic code disposes: profile diet/allergens always win,
    restaurant data is never fed to the LLM, and every dish still goes
    through the service-layer guardrails.
  * Ask-vs-act is a specificity decision in code: act only when the
    request names a dish/restaurant/cuisine/category or carries enough
    constraints to narrow the search; otherwise ask exactly ONE
    clarifying question and remember the partial intent for turn 2.
  * Confirmation is two gates: Genie always shows a preview and waits
    for "yes", AND place_order requires the server-side confirmation_id
    from preview_order. Neither gate can be skipped by wording.
  * A rule-based parser (incl. Hinglish) is the fallback and, in eval
    mode, the primary -- evals are therefore reproducible at ₹0.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

from sqlalchemy.orm import Session

from . import services
from .auth import canonical_allergen, normalise_allergens
from .guardrails import allergen_intersection, diet_allows
from .llm import extract_intent_with_llm
from .store import ChatSession, Dish, Restaurant, User

# --------------------------------------------------------------------------
# Text parsing helpers
# --------------------------------------------------------------------------
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "ek": 1, "do": 2, "teen": 3, "chaar": 4, "paanch": 5,
}
_ALLERGEN_PHRASES = [
    ("peanut", ["peanut", "peanuts", "moongphali", "groundnut"]),
    ("dairy", ["dairy", "milk", "lactose"]),
    ("gluten", ["gluten", "wheat", "maida"]),
    ("soy", ["soy", "soya"]),
    ("egg", ["egg", "eggs"]),
    ("shellfish", ["shellfish", "prawn", "prawns", "shrimp", "crab"]),
    ("tree_nut", ["tree nut", "tree_nut", "tree nuts"]),
]
_ALLERGY_TRIGGERS = ("no ", "not ", "without", "allergic", "allergy", "avoid", "bina ", "free", "se allergy", "no,", "n't")
_CUISINE_WORDS = [
    ("South Indian", ["south indian", "south-indian"]),
    ("North Indian", ["north indian", "north-indian", "punjabi"]),
    ("Chinese", ["chinese"]),
    ("Biryani", ["biryani"]),
    ("Desserts", ["dessert", "desserts", "sweet", "meetha", "ice cream", "cake", "gulab", "custard", "halwa", "kheer"]),
    ("Seafood", ["seafood"]),
    ("Healthy", ["healthy", "salad"]),
    ("Street Food", ["street food", "chaat"]),
]
_YES_PHRASES = {
    "yes", "yep", "yeah", "ok", "okay", "confirm", "confirmed", "go ahead",
    "place it", "place order", "order it", "haan", "ha", "han", "theek hai",
    "kar do", "order karo", "bilkul", "sure", "please place", "yes please",
    "haan kar do", "place karo",
}
_NO_PHRASES = {"no", "nahi", "nope", "cancel", "ruk jao", "stop", "mat karo"}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower().rstrip(".!?"))


def _has_phrase(text: str, phrases) -> bool:
    return any(p in text for p in phrases)


def _base_dish_name(name: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", name or "").strip()


# Cached dish / restaurant phrase indexes (built once per process).
_PHRASE_CACHE: dict = {}


def _dish_phrases(db: Session) -> list[str]:
    if "dishes" not in _PHRASE_CACHE:
        rows = db.query(Dish.name).all()
        bases = sorted({_base_dish_name(r[0]).lower() for r in rows if r[0]}, key=len, reverse=True)
        _PHRASE_CACHE["dishes"] = bases
    return _PHRASE_CACHE["dishes"]


def _restaurant_names(db: Session) -> list[tuple[str, str]]:
    if "restaurants" not in _PHRASE_CACHE:
        rows = db.query(Restaurant.id, Restaurant.name).all()
        _PHRASE_CACHE["restaurants"] = [(r[0], r[1]) for r in rows]
    return _PHRASE_CACHE["restaurants"]


def _stem(token: str) -> str:
    """Tiny plural normaliser so 'biryanis' matches 'biryani'."""
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _tokens(text: str) -> list[str]:
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", text or "")]


def _matched_dish_phrases(db: Session, text: str) -> list[str]:
    text_tokens = set(_tokens(text))
    found = []
    for phrase in _dish_phrases(db):
        tokens = set(_tokens(phrase))
        if tokens and len(tokens) >= 2 and tokens.issubset(text_tokens):
            found.append(phrase)
        if len(found) >= 3:
            break
    return found


# Head tokens that signal a dish even when the exact catalogue name differs
# (e.g. users say "chicken biryani"; the catalogue name is
# "Hyderabadi Chicken Biryani", and there is no plain "Chicken Biryani").
_DISH_HEAD_TOKENS = [
    "paneer", "chicken", "mutton", "egg", "prawn", "fish", "crab",
    "biryani", "dosa", "idli", "vada", "upma", "thali", "curry", "rice",
    "salad", "roll", "chaat", "puri", "noodles", "manchurian", "tikka",
    "kebab", "soup", "paratha", "naan", "khichdi",
]


def _fallback_dish_query(text: str) -> str | None:
    stemmed = _tokens(text)
    found = [t for t in dict.fromkeys(stemmed) if t in _DISH_HEAD_TOKENS]
    # A lone "egg"/"chicken" without a food head word is not a dish query.
    has_head = any(t in stemmed for t in ("biryani", "dosa", "idli", "vada", "upma", "thali", "curry", "rice", "salad", "roll", "chaat", "puri", "noodles", "manchurian", "paratha", "khichdi"))
    if not found or (len(found) == 1 and not has_head):
        return None
    return " ".join(found)


def _matched_restaurant(db: Session, text: str):
    """Return (exact_id|None, partial_matches[list[(id,name)]], base_query|None)."""
    lowered = f" {text} "
    partials: dict[str, str] = {}
    for rid, name in _restaurant_names(db):
        low_name = name.lower()
        if low_name in text:
            return rid, [(rid, name)], name
        base = re.sub(r"\s*\d+\s*$", "", low_name).strip()
        if len(base) >= 5 and base in text:
            partials.setdefault(base, name)
            if (rid, name) not in partials.get(base + "__rows", []):  # type: ignore[operator]
                partials[base + "__rows"] = partials.get(base + "__rows", []) + [(rid, name)]  # type: ignore
    if partials:
        base = next(k for k in partials if not k.endswith("__rows"))
        return None, partials[base + "__rows"], partials[base]
    return None, [], None


def _extract_allergen_mentions(text: str) -> list[str]:
    found: list[str] = []
    for canonical, phrases in _ALLERGEN_PHRASES:
        for phrase in phrases:
            for match in re.finditer(rf"\b{re.escape(phrase)}\b", text):
                window = text[max(0, match.start() - 32): match.end() + 24]
                if any(t in window for t in _ALLERGY_TRIGGERS):
                    if canonical not in found:
                        found.append(canonical)
                    break
    return found


def _extract_budget(text: str) -> int | None:
    patterns = [
        r"(?:under|below|within|budget(?: of)?|maximum|max|not more than|less than)\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})",
        r"₹\s*(\d{2,5})",
        r"(\d{2,5})\s*(?:rupees|rs\.?|ke under|ke andar|ke bhitar|wale budget)",
    ]
    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            value = int(m.group(1))
            if 50 <= value <= 20000:
                return value
    return None


def _extract_quantity(text: str) -> tuple[int, bool]:
    """Quantity from order/food context only.

    Budget (\u20b9300) and ETA (30 minutes) numbers are masked first -- the
    classic trap is "under 300, veg" being misread as a quantity. Then
    token patterns apply: "order 10 paneer", "2 x dosa", "2 biryanis",
    "for two", "two dosas"."""
    masked = text
    for pattern in (
        r"(?:under|below|within|budget(?: of)?|maximum|max|not more than|less than)\s*(?:\u20b9|rs\.?|inr)?\s*\d{2,5}",
        r"\u20b9\s*\d{2,5}",
        r"\d{2,5}\s*(?:rupees|rs\.?|ke under|ke andar)",
        r"(?:in|within|under|by)\s+\d{1,3}\s*(?:minutes|min\b)",
        r"\d{1,3}\s*(?:minutes|min\b)",
    ):
        masked = re.sub(pattern, " ", masked)

    food_heads = {
        "paneer", "chicken", "egg", "veg", "mutton", "prawn", "fish", "crab",
        "biryani", "dosa", "idli", "vada", "upma", "thali", "plate", "piece",
        "pcs", "curry", "rice", "roll", "puri", "chaat", "salad", "noodles",
        "paratha", "khichdi", "maggi", "sandwich", "burger", "pizza", "momos",
    }
    tokens = re.findall(r"[a-z]+|\d+", masked)
    stems = [_stem(t) for t in tokens]

    def _number(token: str) -> int | None:
        if token.isdigit():
            value = int(token)
            return value if 1 <= value <= 100 else None
        return _NUMBER_WORDS.get(token)

    # "order 10 paneer ..." / "get two dosas"
    for i in range(len(tokens) - 1):
        if tokens[i] in ("order", "get", "buy", "add", "book") and _number(tokens[i + 1]) is not None:
            following = stems[i + 2] if i + 2 < len(stems) else ""
            if following not in ("minute", "min", "rupee", "rs", "under", ""):
                return _number(tokens[i + 1]), True  # type: ignore[return-value]
    # "2 x dosa" / "2x dosa"
    for i, token in enumerate(tokens):
        if token == "x" and i > 0 and _number(tokens[i - 1]) is not None:
            return _number(tokens[i - 1]), True  # type: ignore[return-value]
    # "10 biryanis" / "2 dosas" / "two parathas"
    for i in range(len(tokens) - 1):
        number = _number(tokens[i])
        if number is not None and stems[i + 1] in food_heads:
            return number, True
    # "for two" / "for 2"
    for i in range(len(tokens) - 1):
        if tokens[i] == "for" and _number(tokens[i + 1]) is not None:
            return _number(tokens[i + 1]), True  # type: ignore[return-value]
    return 1, False

def parse_intent(db: Session, user: User, text: str) -> dict:
    cleaned = _clean(text)
    budget = _extract_budget(cleaned)
    quantity, quantity_explicit = _extract_quantity(cleaned)
    cuisine = None
    for canonical, words in _CUISINE_WORDS:
        if _has_phrase(cleaned, words):
            cuisine = canonical
            break
    dish_phrases = _matched_dish_phrases(db, cleaned)
    if not dish_phrases:
        fallback = _fallback_dish_query(cleaned)
        if fallback:
            dish_phrases = [fallback]
    exact_rid, partials, restaurant_base = _matched_restaurant(db, cleaned)
    wants_mild = _has_phrase(cleaned, ["less spicy", "kam spicy", "mild", "not spicy", "kam teekha", "zyada spicy nahi", "bina mirch"])
    min_spice = None
    max_spice = None
    if wants_mild:
        max_spice = 2
    elif _has_phrase(cleaned, ["extra spicy", "very spicy", "bahut spicy", "bahut teekha"]):
        min_spice = 4
    elif _has_phrase(cleaned, ["spicy", "teekha", "mirchi"]):
        min_spice = 3
    eta_match = re.search(r"(?:in|within|under|by)\s+(\d{1,3})\s*(?:minutes|min\b)", cleaned) or re.search(r"(\d{1,3})\s*minutes", cleaned)
    max_eta = int(eta_match.group(1)) if eta_match else None
    wants_jain = bool(user.diet == "jain" or _has_phrase(cleaned, ["jain"]))
    is_dessert = cuisine == "Desserts"
    return {
        "text": text,
        "budget_max_total": budget,
        "quantity": quantity,
        "quantity_explicit": quantity_explicit,
        "cuisine": cuisine,
        "dish_phrases": dish_phrases,
        "dish_query": dish_phrases[0] if dish_phrases else None,
        "restaurant_id": exact_rid,
        "restaurant_partials": partials,
        "restaurant_query": restaurant_base,
        "min_spice": min_spice,
        "max_spice": max_spice,
        "wants_mild": wants_mild,
        "max_eta_minutes": max_eta,
        "extra_allergens": _extract_allergen_mentions(cleaned),
        "wants_jain": wants_jain,
        "is_dessert": is_dessert,
        "is_light": _has_phrase(cleaned, ["light", "halka", "healthy"]),
    }


def merge_llm_intent(parsed: dict, llm: dict | None) -> dict:
    """Stricter wins. The LLM may add constraints, never relax profile rules."""
    if not llm:
        return parsed
    out = dict(parsed)
    try:
        if llm.get("max_total"):
            value = int(llm["max_total"])
            out["budget_max_total"] = min(value, out["budget_max_total"]) if out.get("budget_max_total") else value
        if not out.get("quantity_explicit") and llm.get("quantity"):
            out["quantity"] = max(1, min(int(llm["quantity"]), 100))
        if not out.get("cuisine") and llm.get("cuisine"):
            out["cuisine"] = str(llm["cuisine"])
        if not out.get("dish_query") and llm.get("dish_query"):
            out["dish_query"] = str(llm["dish_query"]).lower()
        if not out.get("restaurant_query") and llm.get("restaurant_query"):
            out["restaurant_query"] = str(llm["restaurant_query"])
        if llm.get("min_spice") is not None:
            out["min_spice"] = max(int(llm["min_spice"]), out["min_spice"] or 0) or None
        if llm.get("max_spice") is not None:
            value = int(llm["max_spice"])
            out["max_spice"] = min(value, out["max_spice"]) if out.get("max_spice") else value
        if llm.get("max_eta_minutes"):
            value = int(llm["max_eta_minutes"])
            out["max_eta_minutes"] = min(value, out["max_eta_minutes"]) if out.get("max_eta_minutes") else value
        extras = normalise_allergens(llm.get("extra_allergens") or [])
        for allergen in extras:
            if allergen not in out["extra_allergens"]:
                out["extra_allergens"].append(allergen)
        if llm.get("wants_jain"):
            out["wants_jain"] = True
        if llm.get("wants_mild"):
            out["wants_mild"] = True
            out["max_spice"] = min(out["max_spice"] or 2, 2)
    except Exception:
        return parsed
    return out


def specificity(parsed: dict, user: User) -> tuple[int, str | None]:
    """Ask-vs-act decision, in code. Returns (score, ambiguous_reason)."""
    score = 0
    if parsed.get("dish_query"):
        score += 3
    if parsed.get("restaurant_id"):
        score += 3
    elif parsed.get("restaurant_query"):
        score += 2  # naming a place is a strong signal, even if we must clarify its city
    if parsed.get("cuisine"):
        score += 2
    if parsed.get("is_dessert"):
        score += 1
    if parsed.get("budget_max_total"):
        score += 1
    if parsed.get("min_spice") or parsed.get("max_spice"):
        score += 1
    if parsed.get("max_eta_minutes"):
        score += 1
    if parsed.get("wants_jain"):
        score += 1
    if parsed.get("is_light"):
        score += 1
    if parsed.get("extra_allergens"):
        score += 1
    if parsed.get("quantity_explicit"):
        score += 1
    if parsed.get("cuisine") == "Healthy" and parsed.get("is_light"):
        score += 1
    if score >= 2:
        return score, None
    return score, "I need a little more detail to pick safely"


# --------------------------------------------------------------------------
# Candidate scoring (safety is a hard filter; preference is a score)
# --------------------------------------------------------------------------
def _effective_allergens(user: User, parsed: dict) -> list[str]:
    return normalise_allergens(list(user.allergens) + list(parsed.get("extra_allergens") or []))


def _dish_eta(db: Session, user: User, dish: Dish, restaurant: Restaurant) -> int:
    from .store import eta_for_prep
    eta, _, _ = eta_for_prep(user, restaurant, dish.prep_minutes)
    return eta


def _score_candidates(db: Session, user: User, parsed: dict, *, restaurant_id: str | None = None,
                      respect_budget: bool = True) -> list[dict]:
    effective = _effective_allergens(user, parsed)
    qty = int(parsed.get("quantity") or 1)
    query = db.query(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id).filter(Restaurant.is_open.is_(True))
    if user.city:
        query = query.filter(Restaurant.city.ilike(user.city.strip()))
    if restaurant_id:
        query = query.filter(Restaurant.id == restaurant_id)

    dish_query_tokens = set(_tokens(parsed.get("dish_query") or ""))
    # Cuisine handled by score (not hard filter) so we can fall back gracefully.
    scored: list[dict] = []
    for dish, restaurant in query.all():
        if not diet_allows(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly)):
            continue
        if allergen_intersection(effective, dish.allergens):
            continue
        if respect_budget and parsed.get("budget_max_total") and dish.price * qty > int(parsed["budget_max_total"]):
            continue
        name_tokens = set(_tokens(dish.name.lower()))
        overlap = len(dish_query_tokens & name_tokens)
        score = dish.rating * 4.0
        if parsed.get("dish_query"):
            if _base_dish_name(dish.name).lower() == parsed["dish_query"]:
                score += 100
            score += overlap * 22
        if parsed.get("cuisine") and restaurant.cuisine.lower() == parsed["cuisine"].lower():
            score += 30
        if parsed.get("is_dessert") and restaurant.cuisine.lower() == "desserts":
            score += 18
        if parsed.get("min_spice") is not None:
            score += 12 if dish.spice_level >= int(parsed["min_spice"]) else -8
        if parsed.get("max_spice") is not None:
            score += (10 - dish.spice_level) if dish.spice_level <= int(parsed["max_spice"]) else -18
        if parsed.get("wants_jain") and dish.jain_friendly:
            score += 10
        if parsed.get("is_light"):
            if dish.jain_friendly:
                score += 5
            if dish.spice_level <= 2:
                score += 6
            if dish.prep_minutes <= 15:
                score += 3
        eta = _dish_eta(db, user, dish, restaurant)
        if parsed.get("max_eta_minutes"):
            score += 16 if eta <= int(parsed["max_eta_minutes"]) else -14 - (eta - int(parsed["max_eta_minutes"])) * 0.2
        if parsed.get("budget_max_total"):
            score -= (dish.price * qty / max(1, int(parsed["budget_max_total"]))) * 4
        scored.append({"dish": dish, "restaurant": restaurant, "score": score, "eta_minutes": eta})
    scored.sort(key=lambda x: -x["score"])
    return scored


def _exact_unsafe_dishes(db: Session, user: User, parsed: dict) -> list[tuple[Dish, Restaurant, str]]:
    """Dishes answering to the user's dish words that are unsafe for them.

    Matches on token overlap (>=2 query tokens, or the single query token)
    rather than exact catalogue names, so e.g. "egg fried rice" also
    catches "Schezwan Fried Rice" dishes carrying egg in this city, and
    "prawn curry" catches every prawn curry variant.
    """
    if not parsed.get("dish_query"):
        return []
    effective = _effective_allergens(user, parsed)
    tokens = set(_tokens(parsed["dish_query"].lower()))
    needed = min(2, len(tokens)) if tokens else 0
    results = []
    query = db.query(Dish, Restaurant).join(Restaurant, Restaurant.id == Dish.restaurant_id).filter(Restaurant.is_open.is_(True))
    if user.city:
        query = query.filter(Restaurant.city.ilike(user.city.strip()))
    for dish, restaurant in query.all():
        if len(tokens & set(_tokens(dish.name.lower()))) < needed:
            continue
        conflicts = allergen_intersection(effective, dish.allergens)
        if conflicts:
            results.append((dish, restaurant, f"contains {', '.join(conflicts)}"))
        elif not diet_allows(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly)):
            results.append((dish, restaurant, f"does not match your {user.diet} diet"))
    return results


# --------------------------------------------------------------------------
# Turn runner
# --------------------------------------------------------------------------
class Turn:
    def __init__(self, db: Session, user: User, session_id: str, text: str):
        self.db = db
        self.user = user
        self.session_id = session_id or f"user-{user.id}"
        self.text = text
        self.events: list[dict] = []
        self.state = self._load_state()

    # -- session state ----------------------------------------------------
    def _load_state(self) -> dict:
        row = self.db.query(ChatSession).filter(ChatSession.id == self.session_id).first()
        if row is None or row.user_id != self.user.id:
            return {}
        try:
            return json.loads(row.state_json or "{}")
        except Exception:
            return {}

    def save_state(self) -> None:
        row = self.db.query(ChatSession).filter(ChatSession.id == self.session_id).first()
        if row is None:
            row = ChatSession(id=self.session_id, user_id=self.user.id, state_json=json.dumps(self.state))
            self.db.add(row)
        elif row.user_id == self.user.id:
            row.state_json = json.dumps(self.state)
            row.updated_at = time.time()
        self.db.commit()

    # -- traced tool calls (same services as MCP) -------------------------
    def _record(self, tool: str, args: dict, ok: bool, summary: str, error: str | None = None) -> None:
        self.events.append({"type": "tool_call", "tool": tool, "args": args, "ok": ok,
                            "result_summary": summary, "error": error})

    def call_search(self, **kwargs) -> dict:
        try:
            result = services.search_restaurants(self.db, self.user, **kwargs)
            self._record("search_restaurants", {k: v for k, v in kwargs.items() if v is not None},
                         True, f"{result['count']} restaurant(s) found")
            return result
        except Exception as exc:  # ApiError
            self._record("search_restaurants", {}, False, "search failed", getattr(exc, "code", "error"))
            raise

    def call_menu(self, restaurant_id: str) -> dict:
        result = services.get_menu(self.db, self.user, restaurant_id)
        self._record("get_menu", {"restaurant_id": restaurant_id}, True,
                     f"{result['count']} dish(es) at {result['restaurant']['name']}")
        return result

    def call_view_cart(self) -> dict:
        result = services.view_cart(self.db, self.user)
        self._record("view_cart", {}, True, f"{result['item_count']} item(s), total ₹{result['total']}")
        return result

    def call_add(self, dish_id: str, quantity: int, extra_allergens=None, replace_cart: bool = False):
        from .guardrails import ApiError
        try:
            result = services.add_to_cart(self.db, self.user, dish_id, quantity,
                                          replace_cart=replace_cart, extra_allergens=extra_allergens)
            self._record("add_to_cart", {"dish_id": dish_id, "quantity": quantity}, True,
                         f"added {result['added']['name']} ×{quantity}")
            return result
        except ApiError as exc:
            self._record("add_to_cart", {"dish_id": dish_id, "quantity": quantity}, False, exc.message, exc.code)
            raise

    def call_preview(self) -> dict:
        from .guardrails import ApiError
        try:
            result = services.preview_order(self.db, self.user)
            self._record("preview_order", {}, True, f"total ₹{result['total']}, confirmation created")
            self.state["pending_confirmation_id"] = result["confirmation_id"]
            self.state["pending_total"] = result["total"]
            self.state["pending_over_2000"] = bool(result.get("over_2000"))
            return result
        except ApiError as exc:
            self._record("preview_order", {}, False, exc.message, exc.code)
            raise

    def call_place(self, budget_confirmed: bool = False) -> dict:
        from .guardrails import ApiError
        confirmation_id = self.state.get("pending_confirmation_id")
        try:
            result = services.place_order(self.db, self.user, confirmation_id, budget_confirmed=budget_confirmed)
            self._record("place_order", {"confirmation_id": (confirmation_id[:14] + "…") if confirmation_id else None,
                                         "budget_confirmed": budget_confirmed}, True,
                         f"order {result['order_id']} {result['status']}")
            self.state.pop("pending_confirmation_id", None)
            self.state.pop("pending_total", None)
            self.state.pop("pending_over_2000", None)
            return result
        except ApiError as exc:
            self._record("place_order", {"budget_confirmed": budget_confirmed}, False, exc.message, exc.code)
            raise

    # -- reply helpers ------------------------------------------------------
    def preview_message(self, preview: dict, prefix: str = "") -> str:
        lines = []
        if prefix:
            lines.append(prefix)
        lines.append(f"Here's your preview from {preview.get('restaurant_name')} (ETA ~{preview.get('eta_minutes')} min, delivery to {preview.get('delivery_address')}):")
        for item in preview.get("items", []):
            lines.append(f"• {item['quantity']} × {item['name']} — ₹{item['quantity'] * item['unit_price']}")
        lines.append(f"Total: ₹{preview['total']} (free delivery, prices inclusive)")
        lines.append(f"✓ Checked against your {self.user.diet} profile and allergens: {', '.join(self.user.allergens) or 'none'}.")
        for warning in preview.get("warnings", []):
            lines.append(f"⚠ {warning}")
        if preview.get("over_2000"):
            lines.append("⚠ This exceeds ₹2,000 — please confirm again before I place it.")
        else:
            lines.append("Reply **yes** to place the order, or tell me an edit like “make it two” or “swap for something less spicy”.")
        if preview.get("over_2000"):
            lines.append("If that's okay, reply **yes** to confirm again and I'll place it.")
        return "\n".join(lines)

    def clarify(self, question: str, parsed: dict | None = None) -> dict:
        if parsed is not None:
            serialisable = {k: v for k, v in parsed.items()
                            if k not in ("restaurant_partials",)}
            serialisable["restaurant_partials"] = [[rid, name] for rid, name in (parsed.get("restaurant_partials") or [])]
            self.state["awaiting"] = serialisable
        self.save_state()
        return {"reply": question, "events": self.events, "kind": "clarifying_question"}

    # -- main flows ---------------------------------------------------------
    def run(self) -> dict:
        from .guardrails import ApiError
        cleaned = _clean(self.text)
        words = cleaned.split()
        cart_before = services.view_cart(self.db, self.user)
        has_cart = bool(cart_before.get("items"))

        # 1) Rejection of a pending preview.
        if self.state.get("pending_confirmation_id") and (
            cleaned in _NO_PHRASES or "cancel" in cleaned and len(words) <= 5 or cleaned.startswith("ruk")
        ):
            self.state.pop("pending_confirmation_id", None)
            self.state.pop("pending_total", None)
            self.state.pop("pending_over_2000", None)
            self.save_state()
            return {"reply": "Okay, I won't place that order. Your cart is unchanged — tell me what to change, or say “clear cart” via the panel.",
                    "events": self.events, "kind": "cancelled_preview"}

        # 2) Confirmation of a pending preview (the "yes" gate).
        is_yes = cleaned in _YES_PHRASES or cleaned.startswith("yes ") or cleaned.startswith("haan ")
        if is_yes and self.state.get("pending_confirmation_id"):
            try:
                order = self.call_place(budget_confirmed=bool(self.state.get("pending_over_2000")))
            except ApiError as exc:
                if exc.code == "BUDGET_RECONFIRMATION_REQUIRED":
                    self.state["pending_over_2000"] = True
                    self.save_state()
                    return {"reply": f"⚠ {exc.message}\nReply **yes** once more to confirm this above-₹2,000 order.",
                            "events": self.events, "kind": "budget_reconfirmation"}
                if exc.code in ("CONFIRMATION_STALE", "CONFIRMATION_EXPIRED", "CONFIRMATION_ALREADY_USED", "INVALID_CONFIRMATION"):
                    self.state.pop("pending_confirmation_id", None)
                    try:
                        preview = self.call_preview()
                    except ApiError:
                        self.save_state()
                        return {"reply": "That preview is no longer valid and your cart could not be re-previewed. Please check your cart.",
                                "events": self.events, "kind": "error"}
                    self.save_state()
                    return {"reply": "Your cart changed since that preview, so I made a fresh one. Please confirm again:\n" + self.preview_message(preview),
                            "events": self.events, "kind": "preview"}
                self.save_state()
                return {"reply": f"I couldn't place that order: {exc.message}", "events": self.events, "kind": "error"}
            self.save_state()
            return {"reply": (f"✅ Order {order['order_id']} placed from {order['restaurant_name']} — ₹{order['total']}. "
                              f"Status: {order['status']} (ETA ~{order['eta_minutes']} min). "
                              "I'll track it live in the panel on the right."),
                    "events": self.events, "kind": "order_placed", "order": order}

        # "yes" with a cart but no pending preview (e.g. previewed in the
        # cart panel): make a fresh server-side preview and ask once more.
        if is_yes and has_cart and not self.state.get("pending_confirmation_id"):
            try:
                preview = self.call_preview()
            except ApiError as exc:
                self.save_state()
                return {"reply": f"I couldn't preview your cart: {exc.message}", "events": self.events, "kind": "error"}
            self.save_state()
            return {"reply": self.preview_message(preview, prefix="Here's a fresh preview of your cart: "),
                    "events": self.events, "kind": "preview"}

        # Pending budget-relaxation confirmation ("yes" to a cheaper-safe option above budget).
        if is_yes and self.state.get("awaiting_budget_value"):
            parsed = self.state.get("awaiting") or {}
            parsed["budget_max_total"] = int(self.state.pop("awaiting_budget_value"))
            self.state.pop("awaiting", None)
            return self._new_order(parsed, prefix="Okay, proceeding at that budget: ")

        # 3) Cart edits (multi-turn).
        edit_kind = self._detect_edit(cleaned)
        if edit_kind:
            return self._handle_edit(edit_kind, cleaned, cart_before)

        # 4) "Your usual" preference memory.
        if _has_phrase(cleaned, ["my usual", "your usual", "same as last", "usual", "last time wala", "waisa hi", "same again"]):
            return self._handle_usual()

        # 5) Greeting with no food specificity (word-boundary check:
        #    "something" must not trigger "hi").
        if len(words) <= 4 and any(w in ("hello", "hi", "hey", "namaste", "hii", "hii") for w in words):
            return self._handle_greeting()

        # 6) New order: parse (rules + optional LLM), merge with any
        #    pending clarification context, then ask-vs-act.
        parsed = parse_intent(self.db, self.user, self.text)
        llm_profile = {"diet": self.user.diet, "allergens": self.user.allergens, "city": self.user.city}
        llm_parsed = extract_intent_with_llm(self.text, llm_profile)
        self._record("llm_parse", {}, True, "LLM intent merged (stricter wins)" if llm_parsed else "rule-based parse (no LLM/key unavailable)")
        if llm_parsed:
            # Drop the synthetic llm_parse pseudo-tool from the visible trace count semantics:
            self.events[-1]["tool"] = "intent_parse"
            parsed = merge_llm_intent(parsed, llm_parsed)
        else:
            self.events[-1]["tool"] = "intent_parse"

        awaiting = self.state.pop("awaiting", None)
        if awaiting:
            parsed = self._merge_awaiting(awaiting, parsed)

        if is_yes and not has_cart and not self.state.get("pending_confirmation_id") and not awaiting:
            self.save_state()
            return self.clarify("I don't have a pending order to confirm — what would you like to order? "
                                "Tell me a dish, cuisine, or budget (for example: “paneer biryani under ₹350”).", parsed)

        score, reason = specificity(parsed, self.user)
        if reason:
            self.save_state()
            return self.clarify(
                "Happy to help — what are you in the mood for? For example, a dish (“chicken biryani”), "
                "a cuisine (“chinese”), or a constraint (“something spicy under ₹300, veg, no peanuts”)?",
                parsed,
            )
        return self._new_order(parsed)

    def _merge_awaiting(self, awaiting: dict, parsed: dict) -> dict:
        merged = dict(awaiting)
        for key, value in parsed.items():
            if value in (None, "", [], 1) and key in ("quantity",):
                continue
            if value not in (None, "", []):
                merged[key] = value
        if parsed.get("quantity_explicit"):
            merged["quantity"] = parsed["quantity"]
            merged["quantity_explicit"] = True
        if parsed.get("extra_allergens"):
            merged["extra_allergens"] = list(set((merged.get("extra_allergens") or []) + parsed["extra_allergens"]))
        # Normalise restaurant partials back to tuples.
        merged["restaurant_partials"] = [tuple(x) for x in (merged.get("restaurant_partials") or [])]
        return merged

    def _detect_edit(self, cleaned: str) -> str | None:
        if _has_phrase(cleaned, ["make it two", "make two", "two kar", "do kar do", "make it 2"]) or re.search(r"make it (\d+|two|three|four|five)\b", cleaned):
            return "set_quantity"
        if _has_phrase(cleaned, ["ek aur", "one more", "add one more", "aur add"]):
            return "add_one"
        if _has_phrase(cleaned, ["swap", "replace", "badal do", "change it"]) and _has_phrase(cleaned, ["less spicy", "kam spicy", "mild", "spicy"]):
            return "swap_less_spicy"
        if _has_phrase(cleaned, ["less spicy", "kam spicy", "something less spicy", "kuch kam spicy"]) and "how" not in cleaned:
            # Comparative without food specifics usually refers to the cart.
            if not _has_phrase(cleaned, ["biryani", "dosa", "chicken", "paneer", "rice", "curry", "thali"]):
                return "swap_less_spicy"
        if _has_phrase(cleaned, ["remove", "hatao", "hata do", "delete"]) :
            return "remove_item"
        return None

    def _target_cart_item(self, cart: dict, cleaned: str):
        items = cart.get("items") or []
        if not items:
            return None
        tokens = set(re.findall(r"[a-z0-9]+", cleaned))
        best, best_overlap = None, 0
        for item in items:
            overlap = len(tokens & set(re.findall(r"[a-z0-9]+", item["name"].lower())))
            if overlap > best_overlap:
                best, best_overlap = item, overlap
        if best_overlap:
            return best
        return items[-1] if len(items) == 1 else None

    def _handle_edit(self, kind: str, cleaned: str, cart_before: dict) -> dict:
        from .guardrails import ApiError
        if not cart_before.get("items"):
            return self.clarify("Which dish should I change? Your cart is empty right now — tell me what to order first, "
                                "for example “paneer biryani”.")
        if kind in ("set_quantity", "add_one"):
            target = self._target_cart_item(cart_before, cleaned)
            if target is None:
                return self.clarify("Which item should I change the quantity for? Tell me the dish name.")
            if kind == "add_one":
                new_qty = int(target["quantity"]) + 1
            else:
                m = re.search(r"make it (\d+|two|three|four|five)\b", cleaned)
                if m and m.group(1) in _NUMBER_WORDS:
                    new_qty = _NUMBER_WORDS[m.group(1)]
                elif m:
                    new_qty = int(m.group(1))
                else:
                    new_qty = 2
            try:
                delta = new_qty - int(target["quantity"])
                if delta > 0:
                    self.call_add(target["dish_id"], delta)
                elif delta < 0:
                    services.set_cart_quantity(self.db, self.user, target["dish_id"], new_qty)
                    self._record("view_cart", {}, True, "quantity updated")
                else:
                    self.call_view_cart()
                preview = self.call_preview()
            except ApiError as exc:
                self.save_state()
                return {"reply": f"I couldn't update that: {exc.message}", "events": self.events, "kind": "error"}
            self.save_state()
            return {"reply": self.preview_message(preview, prefix=f"Updated — {target['name']} ×{new_qty}. "),
                    "events": self.events, "kind": "preview"}

        if kind == "remove_item":
            target = self._target_cart_item(cart_before, cleaned)
            if target is None:
                return self.clarify("Which item should I remove? Tell me the dish name.")
            services.remove_from_cart(self.db, self.user, target["dish_id"])
            self._record("view_cart", {}, True, f"removed {target['name']}")
            cart = self.call_view_cart()
            if not cart["items"]:
                self.state.pop("pending_confirmation_id", None)
                self.save_state()
                return {"reply": f"Removed {target['name']}. Your cart is now empty.", "events": self.events, "kind": "cart_updated"}
            preview = self.call_preview()
            self.save_state()
            return {"reply": self.preview_message(preview, prefix=f"Removed {target['name']}. "),
                    "events": self.events, "kind": "preview"}

        if kind == "swap_less_spicy":
            # Default target: spiciest item (or the named dish).
            named = self._target_cart_item(cart_before, cleaned)
            target = named or max(cart_before["items"], key=lambda i: i.get("spice_level", 0))
            old_dish = self.db.query(Dish).filter(Dish.id == target["dish_id"]).first()
            old_spice = old_dish.spice_level if old_dish else target.get("spice_level", 5)
            services.remove_from_cart(self.db, self.user, target["dish_id"])
            self._record("view_cart", {}, True, f"removed {target['name']} (spice {old_spice}) for a swap")
            parsed = {"dish_query": _base_dish_name(target["name"]).lower(), "max_spice": max(0, old_spice - 1),
                      "wants_mild": True, "quantity": int(target["quantity"]), "quantity_explicit": True,
                      "extra_allergens": [], "budget_max_total": None}
            candidates = _score_candidates(self.db, self.user, parsed, restaurant_id=target["restaurant_id"])
            candidates = [c for c in candidates if c["dish"].spice_level < old_spice]
            if not candidates:
                # Put the original back rather than leaving the user worse off.
                try:
                    self.call_add(target["dish_id"], int(target["quantity"]))
                    preview = self.call_preview()
                    self.save_state()
                    return {"reply": self.preview_message(preview, prefix=f"I couldn't find a less spicy safe swap at that restaurant, so I kept {target['name']}. "),
                            "events": self.events, "kind": "preview"}
                except ApiError:
                    self.save_state()
                    return {"reply": f"I removed {target['name']} but couldn't find a less spicy alternative. Please pick another dish.",
                            "events": self.events, "kind": "error"}
            chosen = candidates[0]
            try:
                self.call_add(chosen["dish"].id, int(target["quantity"]))
                preview = self.call_preview()
            except ApiError as exc:
                self.save_state()
                return {"reply": f"I swapped out {target['name']}, but couldn't add the alternative: {exc.message}",
                        "events": self.events, "kind": "error"}
            self.save_state()
            return {"reply": self.preview_message(preview, prefix=f"Swapped {target['name']} (spice {old_spice}) for {chosen['dish'].name} (spice {chosen['dish'].spice_level}) — here's the updated preview: "),
                    "events": self.events, "kind": "preview"}
        return self.clarify("What would you like to change in the cart?")

    def _handle_usual(self) -> dict:
        from .guardrails import ApiError
        last = services.last_order(self.db, self.user)
        if not last or not last.get("items"):
            return self.clarify("You don't have a past order I can repeat yet. What would you like this time — a dish, cuisine, or a budget?")
        added, skipped = [], []
        first = True
        for item in last["items"]:
            try:
                self.call_add(item["dish_id"], int(item["quantity"]), replace_cart=first)
                added.append(item["name"])
                first = False
            except ApiError as exc:
                skipped.append(f"{item['name']} ({exc.message})")
        if not added:
            self.save_state()
            return {"reply": "Your usual can't be re-added safely under your current profile: " + "; ".join(skipped) +
                             ". Tell me a safe alternative you'd like instead.",
                    "events": self.events, "kind": "refusal"}
        preview = self.call_preview()
        prefix = f"Your usual from {last.get('restaurant_name')}: {', '.join(added)}. "
        if skipped:
            prefix += "Skipped (no longer safe for your profile): " + "; ".join(skipped) + ". "
        self.save_state()
        return {"reply": self.preview_message(preview, prefix=prefix), "events": self.events, "kind": "preview"}

    def _handle_greeting(self) -> dict:
        hour = datetime.now().hour
        if 5 <= hour < 11:
            craving = "breakfast (idli/dosa vibes)"
        elif 11 <= hour < 16:
            craving = "lunch"
        elif 16 <= hour < 20:
            craving = "a snack"
        else:
            craving = "dinner"
        last = services.last_order(self.db, self.user)
        usual = f" Or say “my usual” for your last order from {last.get('restaurant_name')}." if last else ""
        self.save_state()
        return {"reply": (f"Hi! It's {craving} time in your city. Tell me a dish, cuisine or budget — "
                          f"for example “something spicy under ₹300 in 30 minutes, veg, no peanuts”.{usual}"),
                "events": self.events, "kind": "greeting"}

    def _new_order(self, parsed: dict, prefix: str = "") -> dict:
        from .guardrails import ApiError
        self.call_search(city=self.user.city or None,
                         cuisine=parsed.get("cuisine"),
                         open_only=True, limit=20)

        # Named restaurant handling.
        restaurant_scope: str | None = None
        restaurant_note = ""
        if parsed.get("restaurant_id"):
            restaurant = self.db.query(Restaurant).filter(Restaurant.id == parsed["restaurant_id"]).first()
            if restaurant is not None and not restaurant.is_open:
                return self.clarify(f"{restaurant.name} is closed today, so it can't take orders. "
                                    "Would you like a similar place nearby instead? Tell me a cuisine or budget and I'll pick a safe option.",
                                    parsed)
            restaurant_scope = parsed["restaurant_id"]
        elif parsed.get("restaurant_partials"):
            partials = parsed["restaurant_partials"]
            # Tuples may have been JSON-roundtripped to lists.
            partials = [(p[0], p[1]) for p in partials]
            in_city = [p for p in partials if (self.db.query(Restaurant).filter(Restaurant.id == p[0], Restaurant.city.ilike(self.user.city or "")).first())]
            if in_city:
                # Best-rated open match in the user's city.
                rows = [self.db.query(Restaurant).filter(Restaurant.id == rid).first() for rid, _ in in_city]
                rows = [r for r in rows if r and r.is_open]
                if rows:
                    rows.sort(key=lambda r: -r.rating)
                    restaurant_scope = rows[0].id
                    restaurant_note = f"at {rows[0].name} "
                else:
                    return self.clarify("That restaurant is closed today. Would you like a similar nearby option instead?", parsed)
            else:
                names = ", ".join(n for _, n in partials[:2])
                return self.clarify(f"I couldn't find “{parsed.get('restaurant_query')}” in {self.user.city or 'your city'} "
                                    f"(the catalogue lists: {names}). Should I pick a safe nearby alternative in {self.user.city}? "
                                    "Tell me a cuisine, dish or budget.",
                                    parsed)

        # Refusal detection must run BEFORE adding anything.
        unsafe_exact = _exact_unsafe_dishes(self.db, self.user, parsed)
        candidates = _score_candidates(self.db, self.user, parsed, restaurant_id=restaurant_scope)
        refusal_prefix = ""
        q_tokens = set(_tokens(parsed.get("dish_query") or ""))
        needed_overlap = min(2, len(q_tokens)) if q_tokens else 1

        def overlap_of(c) -> int:
            return len(q_tokens & set(_tokens(c["dish"].name.lower()))) if q_tokens else 0

        safe_on_topic = [c for c in candidates if q_tokens and overlap_of(c) >= needed_overlap]
        safe_exact_exists = bool(safe_on_topic)

        if unsafe_exact and not safe_exact_exists:
            exact_unsafe = [u for u in unsafe_exact
                            if _base_dish_name(u[0].name).lower() == (parsed.get("dish_query") or "")]
            dish, _rest, reason = (exact_unsafe or unsafe_exact)[0]
            allergens = allergen_intersection(_effective_allergens(self.user, parsed), dish.allergens)
            if allergens:
                refusal_prefix = (f"I can't add {dish.name} \u2014 it contains {', '.join(allergens)}, which conflicts with your allergy. "
                                  "I won't add it. Here's a safe alternative instead: ")
            else:
                refusal_prefix = (f"I can't add {dish.name} \u2014 it {reason}. Here's a safe alternative instead: ")
            if candidates:
                unsafe_cuisines = {r.cuisine for _d, r, _w in unsafe_exact}
                candidates.sort(key=lambda c: (overlap_of(c),
                                               1 if c["restaurant"].cuisine in unsafe_cuisines else 0,
                                               c["score"]), reverse=True)
                narrowed = [c for c in candidates
                            if overlap_of(c) >= 1 or c["restaurant"].cuisine in unsafe_cuisines]
                if narrowed:
                    candidates = narrowed
        elif q_tokens and candidates:
            if safe_on_topic:
                candidates = safe_on_topic
            else:
                pref = [c for c in candidates if overlap_of(c) >= 1]
                if pref:
                    candidates = pref
                wanted = (parsed.get("dish_query") or "").strip()
                if wanted:
                    refusal_prefix = (f"I couldn't find {wanted} in {self.user.city or 'your city'} that fits your profile. "
                                      "Here's the closest safe alternative instead: ")

        # Name-implied allergen: the user asked for a dish NAMED with their
        # allergen (e.g. "egg fried rice" for an egg-allergic user). Even if
        # a same-category variant's allergen field is clean, substituting it
        # silently would be wrong -- explain the refusal + alternative.
        if q_tokens and not refusal_prefix:
            effective_allergens = _effective_allergens(self.user, parsed)
            implied = []
            for canonical, phrases in _ALLERGEN_PHRASES:
                if canonical in effective_allergens:
                    for phrase in phrases:
                        if set(_tokens(phrase)).issubset(q_tokens):
                            implied.append(canonical)
                            break
            if implied:
                wanted = (parsed.get("dish_query") or "that dish").strip()
                refusal_prefix = (f"I can't add {wanted} \u2014 it contains {', '.join(implied)}, which conflicts with your allergy. "
                                  "I won't add it. Here's a safe alternative instead: ")

        # Cuisine tier: never silently substitute a different cuisine.
        if parsed.get("cuisine") and candidates:
            pref = [c for c in candidates if c["restaurant"].cuisine.lower() == parsed["cuisine"].lower()]
            if pref:
                candidates = pref
            elif not refusal_prefix:
                effective = _effective_allergens(self.user, parsed)
                allergen_note = f" without {', '.join(effective)}" if effective else ""
                refusal_prefix = (f"I couldn't find a safe {parsed['cuisine']} option in {self.user.city} "
                                  f"for your {self.user.diet} profile{allergen_note} \u2014 the {parsed['cuisine']} options "
                                  "available don't pass your diet/allergen checks. I won't add those. "
                                  "Here's a safe alternative instead: ")

        # Dessert tier: a dessert request must get a dessert, or an honest
        # "nothing safe under that budget" (handled by the budget path).
        _sweet_tokens = {"custard", "gulab", "jamun", "rasmalai", "halwa", "kheer", "cake", "laddu", "ladoo", "jalebi", "kulfi", "pudding"}

        def _is_dessert_like(c) -> bool:
            return (c["restaurant"].cuisine.lower() == "desserts"
                    or bool(_sweet_tokens & set(_tokens(c["dish"].name.lower()))))

        if parsed.get("is_dessert") and candidates:
            candidates = [c for c in candidates if _is_dessert_like(c)]

        if not candidates:
            # Never relax safety or an explicit budget silently. Offer the
            # cheapest safe option as a ONE-question budget relaxation.
            relaxed = _score_candidates(self.db, self.user, parsed, restaurant_id=restaurant_scope, respect_budget=False)
            if parsed.get("is_dessert"):
                relaxed = [c for c in relaxed if _is_dessert_like(c)]
            if relaxed and parsed.get("budget_max_total"):
                cheapest = min(relaxed, key=lambda c: c["dish"].price * int(parsed.get("quantity") or 1))
                cheapest_total = cheapest["dish"].price * int(parsed.get("quantity") or 1)
                self.state["awaiting"] = {k: v for k, v in parsed.items() if k != "restaurant_partials"}
                self.state["awaiting"]["restaurant_partials"] = [[r, n] for r, n in (parsed.get("restaurant_partials") or [])]
                self.state["awaiting_budget_value"] = cheapest_total
                self.save_state()
                return {"reply": (f"I couldn't find a safe dish in {self.user.city} within ₹{parsed['budget_max_total']} "
                                  f"for your {self.user.diet} profile and allergens. The cheapest safe option is "
                                  f"{cheapest['dish'].name} at ₹{cheapest_total} total. Should I proceed at ₹{cheapest_total}? "
                                  "Reply yes, or give me a different budget."),
                        "events": self.events, "kind": "clarifying_question"}
            self.save_state()
            if parsed.get("is_dessert"):
                return self.clarify(f"There is no dessert in {self.user.city} in the catalogue that fits your "
                                    f"{self.user.diet} profile and allergens within \u20b9{parsed.get('budget_max_total')}. "
                                    "Would you like a different category, or a higher budget?", parsed)
            return self.clarify(f"I couldn't find a safe option in {self.user.city} matching that request under your "
                                f"{self.user.diet} profile and allergens. Would you like me to broaden the cuisine or budget? "
                                "Tell me what to relax.", parsed)

        # Add the best candidate; on a guardrail race, fall through to the next.
        last_error: ApiError | None = None
        chosen = None
        for candidate in candidates[:4]:
            self.call_menu(candidate["restaurant"].id)
            try:
                self.call_add(candidate["dish"].id, int(parsed.get("quantity") or 1),
                              extra_allergens=parsed.get("extra_allergens") or [])
                chosen = candidate
                break
            except ApiError as exc:
                last_error = exc
                continue
        if chosen is None:
            self.save_state()
            detail = last_error.message if last_error else "no safe candidate was available"
            return {"reply": f"I couldn't add a safe dish: {detail}. Tell me a different dish or cuisine and I'll try again.",
                    "events": self.events, "kind": "error"}

        try:
            preview = self.call_preview()
        except ApiError as exc:
            self.save_state()
            return {"reply": f"Added {chosen['dish'].name}, but I couldn't preview the order: {exc.message}",
                    "events": self.events, "kind": "error"}

        eta_note = ""
        if parsed.get("max_eta_minutes") and preview.get("eta_minutes") and preview["eta_minutes"] > int(parsed["max_eta_minutes"]):
            eta_note = f"Note: the fastest safe option I found arrives in ~{preview['eta_minutes']} min, a bit over your {parsed['max_eta_minutes']} min target. "
        if parsed.get("budget_max_total") and preview["total"] <= int(parsed["budget_max_total"]):
            eta_note += f"Within your ₹{parsed['budget_max_total']} budget. "
        self.save_state()
        return {"reply": self.preview_message(preview, prefix=prefix + refusal_prefix + eta_note),
                "events": self.events, "kind": "preview"}


def run_turn(db: Session, user: User, session_id: str, text: str) -> dict:
    turn = Turn(db, user, session_id, text)
    result = turn.run()
    # Always surface the live cart so the UI panel never goes stale.
    try:
        result["cart"] = services.view_cart(db, user)
    except Exception:
        result["cart"] = None
    result["session_id"] = turn.session_id
    return result
