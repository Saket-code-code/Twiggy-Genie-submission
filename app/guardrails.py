"""Code-level guardrails (M5). These run in the service layer shared by
REST and MCP, so they cannot be talked around by a prompt, a clever
client, or text hidden in restaurant data.

Hard rules (reject the add / refuse the order):
  * allergen: dish allergens ∩ user allergens  -> reject
  * diet:     veg / jain / eggetarian rules    -> reject
  * closed:   restaurant is_open == False      -> reject
Ask-again rule:
  * total > ₹2,000 (or > profile budget in the Genie layer) -> the cart
    may be previewed, but place_order requires budget_confirmed after
    the user is shown the total. preview_order always surfaces warnings.
"""
from __future__ import annotations

from .auth import canonical_allergen, normalise_allergens


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def to_dict(self) -> dict:
        return {"ok": False, "error": self.code, "code": self.code, "message": self.message}


def allergen_intersection(user_allergens, dish_allergens) -> list[str]:
    user_set = {canonical_allergen(a) for a in normalise_allergens(user_allergens)}
    dish_set = {canonical_allergen(a) for a in (dish_allergens or [])}
    return sorted(user_set & dish_set)


def diet_allows(user_diet: str | None, *, veg_type: str, jain_friendly: bool) -> bool:
    diet = (user_diet or "nonveg").strip().lower()
    veg_type = (veg_type or "").strip().lower()
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return veg_type in ("veg", "egg")
    if diet == "jain":
        return bool(jain_friendly)
    # default + veg
    return veg_type == "veg"


def diet_reason(user_diet: str | None, *, veg_type: str, jain_friendly: bool, dish_name: str = "This dish") -> str:
    diet = (user_diet or "nonveg").lower()
    if diet == "jain":
        return f"{dish_name} is not Jain-friendly, so it cannot be added for a Jain profile."
    if diet == "veg":
        return f"{dish_name} is {veg_type}, so it cannot be added for a vegetarian profile."
    if diet == "eggetarian":
        return f"{dish_name} is {veg_type}, so it cannot be added for an eggetarian profile."
    return f"{dish_name} does not match the user's diet ({diet})."
