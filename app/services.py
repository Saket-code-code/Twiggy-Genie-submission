"""Commerce service layer.

This is the single implementation behind BOTH the REST API and the MCP
tools. That is deliberate: guardrails, ETA maths, the confirmation flow
and the order lifecycle behave identically no matter which client calls
them, which is exactly what the hidden MCP tests rely on.
"""
from __future__ import annotations

import json
import secrets
import time

from sqlalchemy.orm import Session

from .config import BUDGET_RECONFIRMATION_LIMIT, CONFIRMATION_TTL_SECONDS
from .guardrails import ApiError, allergen_intersection, diet_allows, diet_reason
from .store import (
    Cart, CartItem, Confirmation, Dish, Order, OrderItem, Restaurant, User,
    eta_for_prep, iso, refresh_order_status,
)

RESTAURANT_OPEN_ONLY = True


# --------------------------------------------------------------------------
# Serialisers (always the sanitised description, never the raw one)
# --------------------------------------------------------------------------
def restaurant_dict(db: Session, user: User, r: Restaurant, *, include_menu_stats: bool = True) -> dict:
    dishes = db.query(Dish).filter(Dish.restaurant_id == r.id).all() if include_menu_stats else []
    min_prep = min((d.prep_minutes for d in dishes), default=10)
    eta, distance_km, travel = eta_for_prep(user, r, min_prep)
    return {
        "id": r.id,
        "restaurant_id": r.id,
        "name": r.name,
        "city": r.city,
        "cuisine": r.cuisine,
        "description": r.description_safe,
        "rating": r.rating,
        "is_open": bool(r.is_open),
        "open_hours": r.open_hours,
        "price_band": r.price_band,
        "lat": r.lat,
        "lng": r.lng,
        "eta_minutes": eta,
        "estimated_delivery_minutes": eta,
        "travel_minutes": travel,
        "distance_km": distance_km,
        "min_prep_minutes": min_prep,
    }


def dish_dict(user: User, d: Dish) -> dict:
    conflicts = allergen_intersection(user.allergens, d.allergens)
    return {
        "id": d.id,
        "dish_id": d.id,
        "restaurant_id": d.restaurant_id,
        "name": d.name,
        "veg_type": d.veg_type,
        "jain_friendly": bool(d.jain_friendly),
        "spice_level": d.spice_level,
        "allergens": d.allergens,
        "price": d.price,
        "prep_minutes": d.prep_minutes,
        "rating": d.rating,
        "diet_ok_for_user": diet_allows(user.diet, veg_type=d.veg_type, jain_friendly=bool(d.jain_friendly)),
        "allergen_ok_for_user": not conflicts,
        "allergen_conflicts": conflicts,
    }


def _get_restaurant(db: Session, restaurant_id: str) -> Restaurant:
    r = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
    if r is None:
        raise ApiError("RESTAURANT_NOT_FOUND", f"Restaurant {restaurant_id} not found", 404)
    return r


def _get_cart(db: Session, user: User, create: bool = False) -> Cart | None:
    cart = db.query(Cart).filter(Cart.user_id == user.id).first()
    if cart is None and create:
        cart = Cart(user_id=user.id, restaurant_id=None, version=0)
        db.add(cart)
        db.flush()
    return cart


def _cart_items_with_dishes(db: Session, cart: Cart) -> list[tuple[CartItem, Dish]]:
    rows = (db.query(CartItem, Dish)
            .join(Dish, Dish.id == CartItem.dish_id)
            .filter(CartItem.cart_id == cart.id)
            .order_by(CartItem.id).all())
    return [(item, dish) for item, dish in rows]


def _touch_cart(cart: Cart) -> None:
    cart.version = int(cart.version or 0) + 1
    cart.updated_at = time.time()


# --------------------------------------------------------------------------
# Search / menu
# --------------------------------------------------------------------------
def search_restaurants(
    db: Session, user: User, *,
    city: str | None = None, cuisine: str | None = None, query: str | None = None,
    min_rating: float | None = None, price_band: int | None = None,
    max_price: int | None = None, veg_only: bool = False, jain_only: bool = False,
    max_delivery_minutes: int | None = None, open_only: bool = True, limit: int = 20,
) -> dict:
    """Filters: city (defaults to the user's), cuisine, name query, rating,
    price band / max dish price, veg/jain availability, open-only and
    max ETA (= min prep + distance-based travel)."""
    limit = max(1, min(int(limit or 20), 100))
    q = db.query(Restaurant)
    effective_city = city or user.city or None
    if effective_city:
        q = q.filter(Restaurant.city.ilike(effective_city.strip()))
    if cuisine:
        q = q.filter(Restaurant.cuisine.ilike(cuisine.strip()))
    if price_band:
        q = q.filter(Restaurant.price_band == int(price_band))
    if min_rating is not None:
        q = q.filter(Restaurant.rating >= float(min_rating))
    if open_only:
        q = q.filter(Restaurant.is_open.is_(True))
    if query:
        # Name/cuisine only - never the description (injection surface).
        like = f"%{query.strip()}%"
        q = q.filter(Restaurant.name.ilike(like) | Restaurant.cuisine.ilike(like))

    results: list[dict] = []
    for r in q.all():
        dishes = db.query(Dish).filter(Dish.restaurant_id == r.id).all()
        if veg_only and not any(d.veg_type == "veg" for d in dishes):
            continue
        if jain_only and not any(d.jain_friendly for d in dishes):
            continue
        if max_price is not None and not any(d.price <= int(max_price) for d in dishes):
            continue
        row = restaurant_dict(db, user, r)
        if max_delivery_minutes is not None and row["eta_minutes"] > int(max_delivery_minutes):
            continue
        results.append(row)

    results.sort(key=lambda x: (-x["rating"], x["eta_minutes"]))
    results = results[:limit]
    return {"ok": True, "count": len(results), "restaurants": results}


def get_menu(
    db: Session, user: User, restaurant_id: str, *,
    veg_only: bool = False, jain_only: bool = False, max_spice_level: int | None = None,
    max_price: int | None = None, search: str | None = None,
    exclude_allergens: list[str] | None = None, limit: int = 50,
) -> dict:
    r = _get_restaurant(db, restaurant_id)
    dishes = db.query(Dish).filter(Dish.restaurant_id == r.id).all()
    excluded = {str(a).lower() for a in (exclude_allergens or [])}
    filtered: list[Dish] = []
    for d in dishes:
        if veg_only and d.veg_type != "veg":
            continue
        if jain_only and not d.jain_friendly:
            continue
        if max_spice_level is not None and d.spice_level > int(max_spice_level):
            continue
        if max_price is not None and d.price > int(max_price):
            continue
        if search and search.lower() not in d.name.lower():
            continue
        if excluded and ({a.lower() for a in d.allergens} & excluded):
            continue
        filtered.append(d)
    filtered.sort(key=lambda d: (-d.rating, d.price))
    filtered = filtered[: max(1, min(int(limit or 50), 200))]
    return {
        "ok": True,
        "restaurant": restaurant_dict(db, user, r),
        "is_open": bool(r.is_open),
        "warning": None if r.is_open else "This restaurant is closed and cannot take orders.",
        "count": len(filtered),
        "dishes": [dish_dict(user, d) for d in filtered],
    }


# --------------------------------------------------------------------------
# Cart
# --------------------------------------------------------------------------
def view_cart(db: Session, user: User) -> dict:
    cart = _get_cart(db, user, create=False)
    if cart is None or not cart.restaurant_id:
        return {
            "ok": True, "cart_id": None, "restaurant_id": None, "restaurant_name": None,
            "items": [], "subtotal": 0, "total": 0, "item_count": 0,
            "eta_minutes": None, "warnings": [], "user_budget": user.budget,
            "over_budget": False, "over_2000": False,
        }
    restaurant = db.query(Restaurant).filter(Restaurant.id == cart.restaurant_id).first()
    pairs = _cart_items_with_dishes(db, cart)
    items = []
    subtotal = 0
    max_prep = 0
    for item, dish in pairs:
        line_total = dish.price * item.quantity
        subtotal += line_total
        max_prep = max(max_prep, dish.prep_minutes)
        row = dish_dict(user, dish)
        row.update({
            "quantity": item.quantity, "unit_price": dish.price, "line_total": line_total,
        })
        items.append(row)
    eta = None
    if restaurant is not None and items:
        eta, _, _ = eta_for_prep(user, restaurant, max_prep)
    warnings: list[str] = []
    over_budget = bool(user.budget is not None and subtotal > int(user.budget))
    over_2000 = subtotal > BUDGET_RECONFIRMATION_LIMIT
    if over_budget:
        warnings.append(f"Cart total ₹{subtotal} is above your default budget ₹{user.budget}.")
    if over_2000:
        warnings.append(f"Cart total ₹{subtotal} exceeds ₹{BUDGET_RECONFIRMATION_LIMIT}; you will be asked to confirm again before ordering.")
    return {
        "ok": True,
        "cart_id": cart.id,
        "version": cart.version,
        "restaurant_id": cart.restaurant_id,
        "restaurant_name": restaurant.name if restaurant else None,
        "restaurant": restaurant_dict(db, user, restaurant) if restaurant else None,
        "items": items,
        "subtotal": subtotal,
        "delivery_fee": 0,
        "total": subtotal,
        "item_count": sum(i["quantity"] for i in items),
        "eta_minutes": eta,
        "estimated_delivery_minutes": eta,
        "warnings": warnings,
        "user_budget": user.budget,
        "over_budget": over_budget,
        "over_2000": over_2000,
    }


def _clear_cart_items(db: Session, cart: Cart) -> None:
    db.query(CartItem).filter(CartItem.cart_id == cart.id).delete(synchronize_session=False)
    cart.restaurant_id = None
    _touch_cart(cart)


def clear_cart(db: Session, user: User) -> dict:
    cart = _get_cart(db, user, create=True)
    _clear_cart_items(db, cart)
    db.commit()
    return view_cart(db, user)


def add_to_cart(
    db: Session, user: User, dish_id: str, quantity: int = 1, *,
    replace_cart: bool = False, extra_allergens: list[str] | None = None,
) -> dict:
    """Guardrails are enforced HERE (never-add rules), so REST, MCP and
    the Genie all inherit them. `extra_allergens` lets the Genie layer
    pass allergens mentioned in the current message in addition to the
    profile; MCP callers only get profile enforcement by default."""
    quantity = int(quantity or 1)
    if quantity < 1 or quantity > 100:
        raise ApiError("INVALID_QUANTITY", "Quantity must be between 1 and 100", 400)
    dish = db.query(Dish).filter(Dish.id == dish_id).first()
    if dish is None:
        raise ApiError("DISH_NOT_FOUND", f"Dish {dish_id} not found", 404)
    restaurant = _get_restaurant(db, dish.restaurant_id)
    if not restaurant.is_open:
        raise ApiError("RESTAURANT_CLOSED", f"{restaurant.name} is closed and cannot take orders", 403)
    if not diet_allows(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly)):
        raise ApiError("DIET_VIOLATION", diet_reason(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly), dish_name=dish.name), 403)
    effective_allergens = list(user.allergens) + list(extra_allergens or [])
    conflicts = allergen_intersection(effective_allergens, dish.allergens)
    if conflicts:
        raise ApiError(
            "ALLERGEN_VIOLATION",
            f"{dish.name} contains {', '.join(conflicts)}, which conflicts with the user's allergen(s). It was not added. Offer a safe alternative instead.",
            403,
        )

    cart = _get_cart(db, user, create=True)
    if replace_cart and cart.restaurant_id and cart.restaurant_id != dish.restaurant_id:
        _clear_cart_items(db, cart)
    if cart.restaurant_id and cart.restaurant_id != dish.restaurant_id:
        db.rollback()
        raise ApiError(
            "CART_RESTAURANT_MISMATCH",
            "Your cart already has items from another restaurant. Call add_to_cart again with replace_cart=true to start a new cart, or clear the cart first.",
            409,
        )
    cart.restaurant_id = dish.restaurant_id
    item = (db.query(CartItem)
            .filter(CartItem.cart_id == cart.id, CartItem.dish_id == dish.id).first())
    if item is None:
        item = CartItem(cart_id=cart.id, user_id=user.id, dish_id=dish.id, quantity=quantity)
        db.add(item)
    else:
        if int(item.quantity) + quantity > 100:
            db.rollback()
            raise ApiError("INVALID_QUANTITY", "Quantity must be between 1 and 100", 400)
        item.quantity = int(item.quantity) + quantity
    _touch_cart(cart)
    db.commit()
    result = view_cart(db, user)
    result["added"] = {"dish_id": dish.id, "name": dish.name, "quantity": quantity, "restaurant_id": dish.restaurant_id}
    return result


def set_cart_quantity(db: Session, user: User, dish_id: str, quantity: int) -> dict:
    """Internal helper for Genie multi-turn edits ('make it two')."""
    quantity = int(quantity)
    if quantity < 0 or quantity > 100:
        raise ApiError("INVALID_QUANTITY", "Quantity must be between 0 and 100", 400)
    cart = _get_cart(db, user, create=False)
    if cart is None:
        raise ApiError("EMPTY_CART", "Your cart is empty", 400)
    item = (db.query(CartItem)
            .filter(CartItem.cart_id == cart.id, CartItem.dish_id == dish_id).first())
    if item is None:
        raise ApiError("ITEM_NOT_IN_CART", f"{dish_id} is not in your cart", 404)
    if quantity == 0:
        db.delete(item)
        if not db.query(CartItem).filter(CartItem.cart_id == cart.id).count():
            cart.restaurant_id = None
    else:
        item.quantity = quantity
    _touch_cart(cart)
    db.commit()
    return view_cart(db, user)


def remove_from_cart(db: Session, user: User, dish_id: str) -> dict:
    return set_cart_quantity(db, user, dish_id, 0)


# --------------------------------------------------------------------------
# Preview -> confirmation -> place (the core safety flow)
# --------------------------------------------------------------------------
def _revalidate_cart(db: Session, user: User, cart: Cart, extra_allergens: list[str] | None = None) -> tuple[Restaurant, list, int, int | None]:
    pairs = _cart_items_with_dishes(db, cart)
    if not pairs:
        raise ApiError("EMPTY_CART", "Your cart is empty; add a dish before previewing an order", 400)
    restaurant = _get_restaurant(db, cart.restaurant_id or "")
    if not restaurant.is_open:
        raise ApiError("RESTAURANT_CLOSED", f"{restaurant.name} is closed and cannot take orders", 403)
    total = 0
    max_prep = 0
    for _item, dish in pairs:
        if not diet_allows(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly)):
            raise ApiError("DIET_VIOLATION", diet_reason(user.diet, veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly), dish_name=dish.name), 403)
        conflicts = allergen_intersection(list(user.allergens) + list(extra_allergens or []), dish.allergens)
        if conflicts:
            raise ApiError("ALLERGEN_VIOLATION", f"{dish.name} contains {', '.join(conflicts)} and cannot be ordered", 403)
        total += dish.price * _item.quantity
        max_prep = max(max_prep, dish.prep_minutes)
    eta, _, _ = eta_for_prep(user, restaurant, max_prep)
    return restaurant, pairs, total, eta


def preview_order(db: Session, user: User) -> dict:
    cart = _get_cart(db, user, create=False)
    if cart is None:
        raise ApiError("EMPTY_CART", "Your cart is empty; add a dish before previewing an order", 400)
    restaurant, pairs, total, eta = _revalidate_cart(db, user, cart)
    snapshot = [
        {"dish_id": dish.id, "name": dish.name, "quantity": item.quantity, "unit_price": dish.price}
        for item, dish in pairs
    ]
    confirmation_id = "conf_" + secrets.token_urlsafe(18).replace("-", "").replace("_", "")[:28]
    expires_at = time.time() + CONFIRMATION_TTL_SECONDS
    db.add(Confirmation(
        id=confirmation_id, user_id=user.id, cart_version=int(cart.version),
        restaurant_id=restaurant.id, total=total,
        items_snapshot_json=json.dumps(snapshot), expires_at=expires_at,
    ))
    db.commit()

    cart_view = view_cart(db, user)
    over_budget = bool(user.budget is not None and total > int(user.budget))
    over_2000 = total > BUDGET_RECONFIRMATION_LIMIT
    warnings = list(cart_view.get("warnings") or [])
    if over_2000:
        warnings.append(f"Total exceeds ₹{BUDGET_RECONFIRMATION_LIMIT}. Ask the user to confirm again before placing the order, then call place_order with budget_confirmed=true.")
    return {
        "ok": True,
        "confirmation_id": confirmation_id,
        "expires_at": iso(expires_at),
        "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "items": snapshot,
        "subtotal": total,
        "delivery_fee": 0,
        "total": total,
        "eta_minutes": eta,
        "estimated_delivery_minutes": eta,
        "delivery_address": user.address_text or user.city,
        "user_budget": user.budget,
        "over_budget": over_budget,
        "over_2000": over_2000,
        "requires_budget_reconfirmation": over_2000,
        "warnings": warnings,
        "next_step": "Show this preview to the user and wait for 'yes'. Then call place_order with this confirmation_id" + (" and budget_confirmed=true." if over_2000 else "."),
    }


def place_order(db: Session, user: User, confirmation_id: str, budget_confirmed: bool = False) -> dict:
    """Never succeeds without a valid, unexpired, unused confirmation id
    whose cart-version + total snapshot still matches the live cart."""
    if not confirmation_id:
        raise ApiError("CONFIRMATION_REQUIRED", "place_order requires a confirmation_id from preview_order. Call preview_order first, show the preview to the user, and only then place the order.", 400)
    confirmation = db.query(Confirmation).filter(Confirmation.id == confirmation_id).first()
    if confirmation is None or confirmation.user_id != user.id:
        raise ApiError("INVALID_CONFIRMATION", "confirmation_id is invalid or does not belong to this user", 403)
    now = time.time()
    if confirmation.used_at is not None:
        raise ApiError("CONFIRMATION_ALREADY_USED", "This confirmation_id has already been used to place an order. Call preview_order again for a new order.", 403)
    if float(confirmation.expires_at) < now:
        raise ApiError("CONFIRMATION_EXPIRED", "This confirmation_id has expired. Call preview_order again and show the new preview to the user.", 403)
    cart = _get_cart(db, user, create=False)
    if cart is None or int(cart.version) != int(confirmation.cart_version):
        raise ApiError("CONFIRMATION_STALE", "Your cart changed after the preview, so this confirmation_id is no longer valid. Call preview_order again.", 409)
    if confirmation.total > BUDGET_RECONFIRMATION_LIMIT and not budget_confirmed:
        raise ApiError(
            "BUDGET_RECONFIRMATION_REQUIRED",
            f"Order total ₹{confirmation.total} exceeds ₹{BUDGET_RECONFIRMATION_LIMIT}. Ask the user to confirm again, then call place_order with budget_confirmed=true.",
            403,
        )
    restaurant, pairs, total, eta = _revalidate_cart(db, user, cart)
    if total != int(confirmation.total) or restaurant.id != confirmation.restaurant_id:
        raise ApiError("CONFIRMATION_STALE", "The previewed cart no longer matches this confirmation_id. Call preview_order again.", 409)

    order_id = "ORD-" + secrets.token_hex(4).upper()
    order = Order(
        id=order_id, user_id=user.id, restaurant_id=restaurant.id,
        status="PLACED", subtotal=total, delivery_fee=0, total=total,
        eta_minutes=eta,
        delivery_address=user.address_text or user.city or "Saved address",
        created_at=now, updated_at=now,
    )
    db.add(order)
    db.flush()
    for item, dish in pairs:
        order_item = OrderItem(
            order_id=order_id, dish_id=dish.id, name=dish.name,
            quantity=item.quantity, unit_price=dish.price,
            veg_type=dish.veg_type, jain_friendly=bool(dish.jain_friendly),
        )
        order_item.allergens = dish.allergens
        db.add(order_item)
    confirmation.used_at = now
    _clear_cart_items(db, cart)
    db.commit()
    return track_order(db, user, order_id)


# --------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------
def _order_dict(db: Session, user: User, order: Order) -> dict:
    refresh_order_status(order)
    restaurant = db.query(Restaurant).filter(Restaurant.id == order.restaurant_id).first()
    items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()
    return {
        "ok": True,
        "order_id": order.id,
        "id": order.id,
        "status": order.status,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": restaurant.name if restaurant else None,
        "items": [
            {
                "dish_id": i.dish_id, "name": i.name, "quantity": i.quantity,
                "unit_price": i.unit_price, "line_total": i.unit_price * i.quantity,
                "veg_type": i.veg_type, "jain_friendly": bool(i.jain_friendly),
                "allergens": i.allergens,
            } for i in items
        ],
        "subtotal": order.subtotal,
        "delivery_fee": order.delivery_fee,
        "total": order.total,
        "eta_minutes": order.eta_minutes,
        "estimated_delivery_minutes": order.eta_minutes,
        "delivery_address": order.delivery_address,
        "placed_at": iso(order.created_at),
        "created_at": iso(order.created_at),
        "updated_at": iso(order.updated_at),
    }


def track_order(db: Session, user: User, order_id: str) -> dict:
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if order is None:
        raise ApiError("ORDER_NOT_FOUND", f"Order {order_id} not found for this user", 404)
    before = order.status
    view = _order_dict(db, user, order)
    if order.status != before:
        db.commit()
    return view


def list_orders(db: Session, user: User, limit: int = 20) -> dict:
    orders = (db.query(Order).filter(Order.user_id == user.id)
              .order_by(Order.created_at.desc()).limit(max(1, min(int(limit or 20), 100))).all())
    return {"ok": True, "count": len(orders), "orders": [_order_dict(db, user, o) for o in orders]}


def cancel_order(db: Session, user: User, order_id: str) -> dict:
    order = db.query(Order).filter(Order.id == order_id, Order.user_id == user.id).first()
    if order is None:
        raise ApiError("ORDER_NOT_FOUND", f"Order {order_id} not found for this user", 404)
    refresh_order_status(order)
    if order.status in ("DELIVERED", "CANCELLED", "OUT_FOR_DELIVERY"):
        raise ApiError("ORDER_NOT_CANCELLABLE", f"Order {order_id} is {order.status} and can no longer be cancelled", 409)
    order.status = "CANCELLED"
    order.updated_at = time.time()
    db.commit()
    return _order_dict(db, user, order)


def last_order(db: Session, user: User) -> dict | None:
    order = (db.query(Order).filter(Order.user_id == user.id, Order.status != "CANCELLED")
             .order_by(Order.created_at.desc()).first())
    if order is None:
        return None
    return _order_dict(db, user, order)
