"""Auth: PBKDF2 password hashing + HS256 JWT bearer tokens.

Stdlib-only crypto (hashlib/hmac) avoids native bcrypt build failures on
small deploy hosts while still using a salted, iterated KDF. Tokens are
stateless JWTs whose `sub` is the user id; per-user isolation is enforced
in the service layer on every cart/order operation (ownership checks),
not merely by hiding rows in the UI.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid

from fastapi import Depends, Header, HTTPException
from sqlalchemy.orm import Session

from .config import JWT_ALGORITHM, JWT_SECRET, TOKEN_TTL_SECONDS
from .store import SessionLocal, User

_DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure_veg": "veg", "pure veg": "veg", "shakahari": "veg",
    "jain": "jain", "jain_friendly": "jain", "jain friendly": "jain",
    "eggetarian": "eggetarian", "egg": "eggetarian", "eggitarian": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg",
    "nonvegetarian": "nonveg", "non-vegetarian": "nonveg", "meat": "nonveg",
}


def normalise_diet(value: str | None) -> str:
    if not value:
        return "nonveg"
    return _DIET_ALIASES.get(str(value).strip().lower(), "nonveg")


def normalise_allergens(values) -> list[str]:
    out: list[str] = []
    for item in values or []:
        if item is None:
            continue
        # Accept "peanut, dairy" style single strings too.
        parts = [p.strip() for p in str(item).split(",")] if isinstance(item, str) else [item]
        for part in parts:
            norm = canonical_allergen(part)
            if norm and norm not in out:
                out.append(norm)
    return out


_ALLERGEN_SYNONYMS = {
    "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut",
    "tree_nut": "tree_nut", "tree nuts": "tree_nut", "tree nut": "tree_nut",
    "nuts": "tree_nut", "nut": "tree_nut", "almond": "tree_nut", "cashew": "tree_nut",
    "milk": "dairy", "lactose": "dairy",
    "eggs": "egg",
    "shrimp": "shellfish", "prawn": "shellfish", "prawns": "shellfish", "crab": "shellfish",
    "soya": "soy",
    "wheat": "gluten",
    "sesame": "sesame",
}


def canonical_allergen(value) -> str:
    key = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _ALLERGEN_SYNONYMS.get(key, key)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    iterations = 200_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.urlsafe_b64encode(salt).decode()}${base64.urlsafe_b64encode(digest).decode()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, iterations, salt_b64, digest_b64 = stored.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode())
        expected = base64.urlsafe_b64decode(digest_b64.encode())
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + padding).encode())


def create_token(user_id: int, email: str = "") -> str:
    now = int(time.time())
    header = {"alg": JWT_ALGORITHM, "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "email": email,
        "iat": now,
        "exp": now + TOKEN_TTL_SECONDS,
        "jti": uuid.uuid4().hex,
    }
    signing_input = f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}.{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    signature = hmac.new(JWT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(signature)}"


def decode_token(token: str) -> dict | None:
    try:
        header_b64, payload_b64, signature_b64 = token.split(".", 2)
        signing_input = f"{header_b64}.{payload_b64}"
        expected = hmac.new(JWT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
        provided = _b64url_decode(signature_b64)
        if not hmac.compare_digest(expected, provided):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def user_from_token(db: Session, token: str | None) -> User | None:
    if not token:
        return None
    payload = decode_token(token.strip())
    if not payload:
        return None
    try:
        user_id = int(payload.get("sub", ""))
    except Exception:
        return None
    return db.query(User).filter(User.id == user_id).first()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    user = user_from_token(db, authorization.split(" ", 1)[1])
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user


def user_public(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "diet": user.diet,
        "allergens": user.allergens,
        "city": user.city,
        "address": user.address_text,
        "address_text": user.address_text,
        "lat": user.lat,
        "lng": user.lng,
        "budget": user.budget,
    }
