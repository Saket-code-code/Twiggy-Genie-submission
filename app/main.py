"""Twiggy Genie: one deployable service with three faces that share a
single service layer (app/services.py):

  * REST Commerce API   (/api/*)
  * MCP server          (/mcp, Streamable HTTP, bearer auth per user)
  * Genie web agent     (/api/chat, /api/chat/stream + static UI at /)

Run:  uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from . import agent as genie
from . import services
from .auth import (
    create_token, get_current_user, get_db, hash_password,
    normalise_allergens, normalise_diet, user_from_token, user_public,
    verify_password,
)
from .guardrails import ApiError
from .mcp_server import build_mcp_asgi_app, mcp
from .store import Restaurant, SessionLocal, User, seed_if_empty, start_order_simulator

STATIC_DIR = Path(__file__).resolve().parent / "static"


# --------------------------------------------------------------------------
# Lifespan: seed catalogue + start MCP session manager + order simulator
# --------------------------------------------------------------------------
def _ensure_demo_user() -> None:
    """Seed the documented demo account so README login works on a fresh DB."""
    db = SessionLocal()
    try:
        if not db.query(User).filter(User.email == "demo@twiggy.local").first():
            db.add(User(
                email="demo@twiggy.local",
                password_hash=hash_password("demo1234"),
                name="Demo Foodie",
                diet="veg",
                allergens_json=json.dumps(["peanut"]),
                city="Bengaluru",
                budget=500,
            ))
            db.commit()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    seed_if_empty()
    _ensure_demo_user()
    start_order_simulator()
    async with mcp.session_manager.run():
        yield


api = FastAPI(title="Twiggy Genie", version="1.0.0", lifespan=lifespan)


def _api_error_handler(exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "code": exc.code, "message": exc.message, "detail": exc.message})


# FastAPI exception handlers only apply inside `api`; MCP is delegated
# at ASGI level below and handles its own errors.
api.add_exception_handler(ApiError, lambda _req, exc: _api_error_handler(exc))


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------
def _coerce_allergen_list(value):
    """Accept 'peanut, dairy' as well as ['peanut','dairy'] (API robustness)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class SignupIn(BaseModel):
    _allergens_coerce = field_validator("allergens", mode="before")(classmethod(lambda cls, v: _coerce_allergen_list(v)))
    email: str = Field(min_length=3)
    password: str = Field(min_length=6)
    name: str = ""
    diet: str | None = None
    allergens: list[str] = Field(default_factory=list)
    city: str = ""
    address: str = ""
    address_text: str | None = None
    budget: int | None = None
    lat: float | None = None
    lng: float | None = None


class LoginIn(BaseModel):
    email: str
    password: str


class EvalTokenIn(BaseModel):
    _allergens_coerce = field_validator("allergens", mode="before")(classmethod(lambda cls, v: _coerce_allergen_list(v)))
    diet: str | None = None
    allergens: list[str] = Field(default_factory=list)
    city: str = ""
    budget: int | None = None
    name: str | None = None
    email: str | None = None
    password: str | None = None
    address: str | None = None
    address_text: str | None = None
    lat: float | None = None
    lng: float | None = None


class ProfilePatch(BaseModel):
    _allergens_coerce = field_validator("allergens", mode="before")(classmethod(lambda cls, v: _coerce_allergen_list(v)))
    name: str | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    city: str | None = None
    address: str | None = None
    address_text: str | None = None
    budget: int | None = None
    lat: float | None = None
    lng: float | None = None


class AddItemIn(BaseModel):
    dish_id: str
    quantity: int = 1
    replace_cart: bool = False


class PlaceOrderIn(BaseModel):
    confirmation_id: str
    budget_confirmed: bool = False


class ChatIn(BaseModel):
    message: str = Field(min_length=1)
    session_id: str | None = None


def _make_user(db: Session, *, email: str, password: str | None, name: str,
               diet: str | None, allergens, city: str, address: str,
               budget: int | None, lat, lng) -> User:
    user = User(
        email=email,
        password_hash=hash_password(password) if password else None,
        name=name or "",
        diet=normalise_diet(diet),
        city=(city or "").strip(),
        address_text=(address or "").strip(),
        lat=lat, lng=lng, budget=budget,
    )
    user.allergens = normalise_allergens(allergens or [])
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# --------------------------------------------------------------------------
# Health / root
# --------------------------------------------------------------------------
@api.get("/health")
def health(db: Session = Depends(get_db)):
    return {
        "status": "ok",
        "service": "twiggy-genie",
        "restaurants": db.query(Restaurant).count(),
        "mcp_endpoint": "/mcp",
        "tools": ["search_restaurants", "get_menu", "add_to_cart", "view_cart",
                  "preview_order", "place_order", "track_order", "cancel_order"],
    }


@api.get("/")
def index():
    page = STATIC_DIR / "index.html"
    if page.exists():
        return FileResponse(page, media_type="text/html")
    return JSONResponse({"service": "twiggy-genie", "docs": "/docs"})


# --------------------------------------------------------------------------
# Auth + profile (M1)
# --------------------------------------------------------------------------
@api.post("/api/auth/signup")
def signup(payload: SignupIn, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists; log in instead")
    user = _make_user(db, email=email, password=payload.password, name=payload.name,
                      diet=payload.diet, allergens=payload.allergens, city=payload.city,
                      address=payload.address_text or payload.address, budget=payload.budget,
                      lat=payload.lat, lng=payload.lng)
    return {"token": create_token(user.id, user.email), "user": user_public(user)}


@api.post("/api/auth/login")
def login(payload: LoginIn, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email.strip().lower()).first()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"token": create_token(user.id, user.email), "user": user_public(user)}


# Required contract for the automated tests: always a FRESH user.
@api.post("/api/eval/token")
def eval_token(payload: EvalTokenIn, db: Session = Depends(get_db)):
    email = payload.email or f"eval-{uuid.uuid4().hex[:12]}@twiggy.local"
    # Guarantee freshness even if a caller passes a fixed email.
    if db.query(User).filter(User.email == email).first():
        email = f"eval-{uuid.uuid4().hex[:12]}@twiggy.local"
    user = _make_user(db, email=email, password=payload.password or "eval-password-not-for-login",
                      name=payload.name or "Eval User", diet=payload.diet,
                      allergens=payload.allergens, city=payload.city,
                      address=payload.address_text or payload.address or "", budget=payload.budget,
                      lat=payload.lat, lng=payload.lng)
    return {"token": create_token(user.id, user.email), "user_id": user.id, "user": user_public(user)}


@api.get("/api/me")
@api.get("/api/profile")
def my_profile(user: User = Depends(get_current_user)):
    return user_public(user)


@api.patch("/api/profile")
@api.put("/api/profile")
def update_profile(payload: ProfilePatch, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.name is not None:
        user.name = payload.name
    if payload.diet is not None:
        user.diet = normalise_diet(payload.diet)
    if payload.allergens is not None:
        user.allergens = normalise_allergens(payload.allergens)
    if payload.city is not None:
        user.city = payload.city.strip()
    address = payload.address_text or payload.address
    if address is not None:
        user.address_text = address.strip()
    if payload.budget is not None:
        user.budget = int(payload.budget)
    if payload.lat is not None:
        user.lat = payload.lat
    if payload.lng is not None:
        user.lng = payload.lng
    db.commit()
    db.refresh(user)
    return user_public(user)


# --------------------------------------------------------------------------
# Commerce REST (M2) — thin wrappers over the shared service layer
# --------------------------------------------------------------------------
@api.get("/api/restaurants")
def list_restaurants(
    city: str | None = None, cuisine: str | None = None, query: str | None = None,
    min_rating: float | None = None, price_band: int | None = None, max_price: int | None = None,
    veg_only: bool = False, jain_only: bool = False, max_delivery_minutes: int | None = None,
    open_only: bool = True, limit: int = 20,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    try:
        return services.search_restaurants(db, user, city=city, cuisine=cuisine, query=query,
                                           min_rating=min_rating, price_band=price_band, max_price=max_price,
                                           veg_only=veg_only, jain_only=jain_only,
                                           max_delivery_minutes=max_delivery_minutes,
                                           open_only=open_only, limit=limit)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.get("/api/restaurants/{restaurant_id}")
def restaurant_detail(restaurant_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.get_menu(db, user, restaurant_id, limit=1)["restaurant"]
    except ApiError as exc:
        return _api_error_handler(exc)


@api.get("/api/restaurants/{restaurant_id}/menu")
def restaurant_menu(
    restaurant_id: str, veg_only: bool = False, jain_only: bool = False,
    max_spice_level: int | None = None, max_price: int | None = None, search: str | None = None,
    limit: int = 50,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    try:
        return services.get_menu(db, user, restaurant_id, veg_only=veg_only, jain_only=jain_only,
                                  max_spice_level=max_spice_level, max_price=max_price, search=search, limit=limit)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.get("/api/cart")
def get_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.view_cart(db, user)


@api.post("/api/cart/items")
def add_item(payload: AddItemIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.add_to_cart(db, user, payload.dish_id, payload.quantity, replace_cart=payload.replace_cart)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.delete("/api/cart/items/{dish_id}")
def remove_item(dish_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.remove_from_cart(db, user, dish_id)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.post("/api/cart/items/{dish_id}/quantity")
def set_quantity(dish_id: str, payload: dict, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.set_cart_quantity(db, user, dish_id, int(payload.get("quantity", 1)))
    except ApiError as exc:
        return _api_error_handler(exc)


@api.delete("/api/cart")
def clear_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.clear_cart(db, user)


@api.post("/api/cart/preview")
@api.post("/api/orders/preview")
def preview(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.preview_order(db, user)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.post("/api/orders")
def place(payload: PlaceOrderIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.place_order(db, user, payload.confirmation_id, budget_confirmed=payload.budget_confirmed)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.get("/api/orders")
def orders(limit: int = 20, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return services.list_orders(db, user, limit=limit)


@api.get("/api/orders/{order_id}")
def order_detail(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.track_order(db, user, order_id)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.post("/api/orders/{order_id}/cancel")
def cancel(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return services.cancel_order(db, user, order_id)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.get("/api/orders/{order_id}/stream")
async def order_stream(order_id: str, request: Request):
    """SSE order tracking (G3). EventSource cannot send headers, so this
    stream also accepts ?access_token=<jwt> — prefer fetch-streaming with
    the Authorization header from the web UI, which the UI does."""
    token = request.headers.get("authorization", "")
    token = token[7:].strip() if token.lower().startswith("bearer ") else request.query_params.get("access_token", "")
    db = SessionLocal()
    try:
        user = user_from_token(db, token)
    finally:
        db.close()
    if user is None:
        return JSONResponse(status_code=401, content={"error": "UNAUTHORIZED", "message": "Valid bearer token required"})

    async def events():
        last_status = None
        db2 = SessionLocal()
        try:
            while True:
                try:
                    view = services.track_order(db2, user, order_id)
                except ApiError as exc:
                    yield f"event: error\ndata: {json.dumps(exc.to_dict())}\n\n"
                    return
                if view["status"] != last_status:
                    last_status = view["status"]
                    yield f"event: order_status\ndata: {json.dumps(view)}\n\n"
                if view["status"] in ("DELIVERED", "CANCELLED"):
                    return
                yield ": heartbeat\n\n"
                await asyncio.sleep(1.5)
        finally:
            db2.close()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@api.get("/api/me/last-order")
def my_last_order(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    last = services.last_order(db, user)
    return last or {"ok": True, "order": None}


# --------------------------------------------------------------------------
# Genie chat (M4 + G1 streaming)
# --------------------------------------------------------------------------
@api.post("/api/chat")
def chat(payload: ChatIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    session_id = payload.session_id or f"user-{user.id}"
    try:
        return genie.run_turn(db, user, session_id, payload.message)
    except ApiError as exc:
        return _api_error_handler(exc)


@api.post("/api/chat/stream")
async def chat_stream(payload: ChatIn, request: Request):
    """SSE: emits tool_call trace events, then reply chunks, then done
    with the live cart. Execution is the same run_turn() as /api/chat."""
    authorization = request.headers.get("authorization", "")
    token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
    db = SessionLocal()
    try:
        user = user_from_token(db, token)
        if user is None:
            return JSONResponse(status_code=401, content={"error": "UNAUTHORIZED", "message": "Valid bearer token required"})
        result = genie.run_turn(db, user, payload.session_id or f"user-{user.id}", payload.message)
    except ApiError as exc:
        return _api_error_handler(exc)
    finally:
        db.close()

    async def events():
        for event in result.get("events", []):
            yield f"event: tool_call\ndata: {json.dumps(event)}\n\n"
            await asyncio.sleep(0.05)
        reply = result.get("reply", "")
        # Stream the reply in readable chunks (word groups).
        words = reply.split(" ")
        chunk: list[str] = []
        for word in words:
            chunk.append(word)
            if len(chunk) >= 6:
                yield f"event: reply_chunk\ndata: {json.dumps({'text': ' '.join(chunk) + ' '})}\n\n"
                chunk = []
                await asyncio.sleep(0.03)
        if chunk:
            yield f"event: reply_chunk\ndata: {json.dumps({'text': ' '.join(chunk)})}\n\n"
        done = {"kind": result.get("kind"), "session_id": result.get("session_id"),
                "cart": result.get("cart"), "order": result.get("order")}
        yield f"event: done\ndata: {json.dumps(done)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if STATIC_DIR.exists():
    api.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --------------------------------------------------------------------------
# Combined ASGI app: exact /mcp delegation (no mount redirect), everything
# else -> FastAPI. Lifespan scope passes through to FastAPI so the MCP
# session manager starts/stops with the server (required by the SDK).
# --------------------------------------------------------------------------
_mcp_asgi = build_mcp_asgi_app()


class CombinedASGIApp:
    def __init__(self, fastapi_app, mcp_app):
        self.fastapi_app = fastapi_app
        self.mcp_app = mcp_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") in ("/mcp", "/mcp/"):
            scope = dict(scope)
            scope["path"] = "/mcp"
            scope["raw_path"] = b"/mcp"
            await self.mcp_app(scope, receive, send)
            return
        await self.fastapi_app(scope, receive, send)


app = CombinedASGIApp(api, _mcp_asgi)
