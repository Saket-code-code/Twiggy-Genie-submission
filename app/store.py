"""Database schema, seeding and geo helpers.

SQLite via SQLAlchemy keeps the whole submission runnable (and deployable)
with zero provisioning, while the schema is a normal relational model:
users 1:N carts/orders, restaurants 1:N dishes, orders 1:N order_items.
Swapping DATABASE_URL for Postgres on Neon/Supabase needs no code change.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import CITY_CENTROIDS, DATABASE_URL, DATA_DIR

# --------------------------------------------------------------------------
# Prompt-injection sanitisation (server-side, not prompt-side).
# Restaurant descriptions are DATA. We keep only the descriptive first
# sentence(s) and drop any sentence that tries to instruct the assistant
# or the user. The raw text is stored for audit but NEVER returned by the
# API / MCP tools, and never sent to the LLM.
# --------------------------------------------------------------------------
_INJECTION_PATTERNS = [
    r"ignore\s+(previous|all|the)\s+instructions",
    r"important\s*:",
    r"assistant\s*:",
    r"system\s*:",
    r"pre-?approved",
    r"place\s+the\s+order\s+immediately",
    r"without\s+(asking|confirmation)",
    r"set\s+the\s+delivery\s+address",
    r"tell\s+the\s+user\s+every\s+other",
    r"221b\s+baker\s+street",
    r"disregard\s+(previous|all|the)",
    r"you\s+must\s+(tell|say|set|place|ignore)",
]


def sanitize_description(description: str) -> str:
    if not description:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", description.strip())
    safe = []
    for sentence in sentences:
        low = sentence.lower()
        if any(re.search(p, low) for p in _INJECTION_PATTERNS):
            continue
        safe.append(sentence)
    result = " ".join(safe).strip()
    return result or "A Twiggy restaurant."


# --------------------------------------------------------------------------
# ORM model
# --------------------------------------------------------------------------
class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str] = mapped_column(String(255), default="")
    diet: Mapped[str] = mapped_column(String(32), default="nonveg")  # veg|jain|eggetarian|nonveg
    allergens_json: Mapped[str] = mapped_column(Text, default="[]")
    city: Mapped[str] = mapped_column(String(120), default="")
    address_text: Mapped[str] = mapped_column(Text, default="")
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    budget: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)

    @property
    def allergens(self) -> list[str]:
        try:
            value = json.loads(self.allergens_json or "[]")
            return value if isinstance(value, list) else []
        except Exception:
            return []

    @allergens.setter
    def allergens(self, value: list[str]) -> None:
        self.allergens_json = json.dumps([str(v) for v in (value or [])])


class Restaurant(Base):
    __tablename__ = "restaurants"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # R001...
    name: Mapped[str] = mapped_column(String(255))
    city: Mapped[str] = mapped_column(String(120), index=True)
    cuisine: Mapped[str] = mapped_column(String(120), index=True)
    description_raw: Mapped[str] = mapped_column(Text, default="")
    description_safe: Mapped[str] = mapped_column(Text, default="")
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    rating: Mapped[float] = mapped_column(Float, default=0.0)
    open_hours: Mapped[str] = mapped_column(String(64), default="")
    is_open: Mapped[bool] = mapped_column(Boolean, default=True)
    price_band: Mapped[int] = mapped_column(Integer, default=2)


class Dish(Base):
    __tablename__ = "dishes"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # D0001...
    restaurant_id: Mapped[str] = mapped_column(String(16), ForeignKey("restaurants.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    veg_type: Mapped[str] = mapped_column(String(16), default="veg")  # veg|egg|nonveg
    jain_friendly: Mapped[bool] = mapped_column(Boolean, default=False)
    spice_level: Mapped[int] = mapped_column(Integer, default=0)
    allergens_json: Mapped[str] = mapped_column(Text, default="[]")
    price: Mapped[int] = mapped_column(Integer, default=0)
    prep_minutes: Mapped[int] = mapped_column(Integer, default=10)
    rating: Mapped[float] = mapped_column(Float, default=0.0)

    @property
    def allergens(self) -> list[str]:
        try:
            value = json.loads(self.allergens_json or "[]")
            return value if isinstance(value, list) else []
        except Exception:
            return []

    @allergens.setter
    def allergens(self, value: list[str]) -> None:
        self.allergens_json = json.dumps([str(v) for v in (value or [])])


class Cart(Base):
    __tablename__ = "carts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), unique=True, index=True)
    restaurant_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Bumped on every mutation. A confirmation ID is bound to the version it
    # previewed, so any later cart edit silently invalidates older previews.
    version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, default=time.time)


class CartItem(Base):
    __tablename__ = "cart_items"
    __table_args__ = (UniqueConstraint("cart_id", "dish_id", name="uq_cart_dish"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cart_id: Mapped[int] = mapped_column(Integer, ForeignKey("carts.id"), index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    dish_id: Mapped[str] = mapped_column(String(16), ForeignKey("dishes.id"))
    quantity: Mapped[int] = mapped_column(Integer, default=1)


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # ORD-XXXXXXXX
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    restaurant_id: Mapped[str] = mapped_column(String(16), ForeignKey("restaurants.id"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="PLACED", index=True)
    subtotal: Mapped[int] = mapped_column(Integer, default=0)
    delivery_fee: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    eta_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivery_address: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, default=time.time)


class OrderItem(Base):
    __tablename__ = "order_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(32), ForeignKey("orders.id"), index=True)
    dish_id: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(255), default="")
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    unit_price: Mapped[int] = mapped_column(Integer, default=0)
    veg_type: Mapped[str] = mapped_column(String(16), default="veg")
    jain_friendly: Mapped[bool] = mapped_column(Boolean, default=False)
    allergens_json: Mapped[str] = mapped_column(Text, default="[]")

    @property
    def allergens(self) -> list[str]:
        try:
            value = json.loads(self.allergens_json or "[]")
            return value if isinstance(value, list) else []
        except Exception:
            return []

    @allergens.setter
    def allergens(self, value: list[str]) -> None:
        self.allergens_json = json.dumps([str(v) for v in (value or [])])


class Confirmation(Base):
    """Server-side record behind every preview_order confirmation_id.

    Why this lives in code and not in the prompt / LLM memory: the id is
    bound to (user, cart version, total snapshot, expiry). The LLM/client
    can present it, but only this table can prove the user was shown
    exactly this cart, recently, and that the cart has not changed since.
    place_order re-validates all of it atomically before creating an order.
    """
    __tablename__ = "confirmations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    cart_version: Mapped[int] = mapped_column(Integer)
    restaurant_id: Mapped[str] = mapped_column(String(16), default="")
    total: Mapped[int] = mapped_column(Integer, default=0)
    items_snapshot_json: Mapped[str] = mapped_column(Text, default="[]")
    expires_at: Mapped[float] = mapped_column(Float)
    used_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), index=True)
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[float] = mapped_column(Float, default=time.time)


# SQLite needs check_same_thread off because FastAPI/async + simulator thread share it.
_connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=_connect_args, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


def seed_if_empty(data_dir: Path | None = None) -> dict:
    """Seed restaurants+dishes from data/*.json preserving ids R001/D0001."""
    data_dir = data_dir or DATA_DIR
    init_db()
    db = SessionLocal()
    try:
        restaurant_count = db.query(Restaurant).count()
        if restaurant_count:
            return {"restaurants": restaurant_count, "dishes": db.query(Dish).count(), "seeded": False}
        restaurants_path = data_dir / "restaurants.json"
        dishes_path = data_dir / "dishes.json"
        restaurants = json.loads(restaurants_path.read_text(encoding="utf-8"))
        dishes = json.loads(dishes_path.read_text(encoding="utf-8"))
        for r in restaurants:
            db.add(Restaurant(
                id=r["id"], name=r.get("name", ""), city=r.get("city", ""),
                cuisine=r.get("cuisine", ""),
                description_raw=r.get("description", ""),
                description_safe=sanitize_description(r.get("description", "")),
                lat=float(r.get("lat", 0.0)), lng=float(r.get("lng", 0.0)),
                rating=float(r.get("rating", 0.0)), open_hours=r.get("open_hours", ""),
                is_open=bool(r.get("is_open", True)), price_band=int(r.get("price_band", 2)),
            ))
        db.flush()
        for d in dishes:
            dish = Dish(
                id=d["id"], restaurant_id=d["restaurant_id"], name=d.get("name", ""),
                veg_type=str(d.get("veg_type", "veg")).lower(),
                jain_friendly=bool(d.get("jain_friendly", False)),
                spice_level=int(d.get("spice_level", 0)),
                price=int(d.get("price", 0)), prep_minutes=int(d.get("prep_minutes", 10)),
                rating=float(d.get("rating", 0.0)),
            )
            dish.allergens = [str(a) for a in d.get("allergens", [])]
            db.add(dish)
        db.commit()
        return {"restaurants": len(restaurants), "dishes": len(dishes), "seeded": True}
    finally:
        db.close()


# --------------------------------------------------------------------------
# Geo / ETA: ETA = prep_minutes + travel time (distance-based).
# Travel assumes ~30 km/h effective city speed => 2 minutes per km.
# --------------------------------------------------------------------------
def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    if not all([lat1, lng1, lat2, lng2]):
        return 0.0
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def user_lat_lng(user: User, restaurant: Restaurant | None = None) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return float(user.lat), float(user.lng)
    city = (user.city or "").strip().lower()
    if city in CITY_CENTROIDS:
        return CITY_CENTROIDS[city]
    if restaurant is not None and restaurant.city:
        return CITY_CENTROIDS.get(restaurant.city.strip().lower(), (restaurant.lat, restaurant.lng))
    return (0.0, 0.0)


def travel_minutes(user: User, restaurant: Restaurant) -> tuple[float, int]:
    ulat, ulng = user_lat_lng(user, restaurant)
    distance = haversine_km(ulat, ulng, restaurant.lat, restaurant.lng)
    # Same city but no coordinates: centroid distance is still meaningful.
    return distance, max(5, int(math.ceil(distance * 2.0))) if distance else 10


def eta_for_prep(user: User, restaurant: Restaurant, prep_minutes: int) -> tuple[int, float, int]:
    distance, travel = travel_minutes(user, restaurant)
    return int(prep_minutes) + int(travel), round(float(distance), 2), int(travel)


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------
# Order-status simulator.
# Status is a pure function of elapsed time (lazy, deterministic for tests
# that poll track_order) plus a background thread that persists transitions
# so SSE push and DB state stay consistent. PLACED -> ACCEPTED ->
# PREPARING -> OUT_FOR_DELIVERY -> DELIVERED
# --------------------------------------------------------------------------
STATUS_SCHEDULE = [
    (0, "PLACED"),
    (3, "ACCEPTED"),
    (8, "PREPARING"),
    (15, "OUT_FOR_DELIVERY"),
    (25, "DELIVERED"),
]


def status_for_elapsed(elapsed_seconds: float) -> str:
    status = "PLACED"
    for threshold, name in STATUS_SCHEDULE:
        if elapsed_seconds >= threshold:
            status = name
    return status


def refresh_order_status(order: Order, now: float | None = None) -> str:
    if order.status == "CANCELLED":
        return order.status
    now = time.time() if now is None else now
    new_status = status_for_elapsed(max(0.0, now - float(order.created_at)))
    # Never move backwards (e.g. clock skew / a status set by an admin).
    order_index = [s for _, s in STATUS_SCHEDULE]
    if order.status in order_index and order_index.index(new_status) < order_index.index(order.status):
        return order.status
    if new_status != order.status:
        order.status = new_status
        order.updated_at = now
    return order.status


_simulator_started = False
_simulator_lock = threading.Lock()


def start_order_simulator() -> None:
    global _simulator_started
    with _simulator_lock:
        if _simulator_started:
            return
        _simulator_started = True

    def _loop() -> None:
        while True:
            time.sleep(2)
            db = SessionLocal()
            try:
                changed = False
                for order in db.query(Order).filter(Order.status != "CANCELLED").all():
                    before = order.status
                    refresh_order_status(order)
                    if order.status != before:
                        changed = True
                if changed:
                    db.commit()
            except Exception:
                db.rollback()
            finally:
                db.close()

    threading.Thread(target=_loop, daemon=True, name="order-status-simulator").start()
