"""Password hashing (scrypt, stdlib), JWT sessions, roles."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import timedelta

import jwt

from cloudragx.core.ids import utcnow

ROLES = ("viewer", "responder", "admin")
ROLE_RANK = {r: i for i, r in enumerate(ROLES)}


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, dk_b64 = stored.split("$")
        salt, dk = base64.b64decode(salt_b64), base64.b64decode(dk_b64)
    except ValueError:
        return False
    test = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(test, dk)


def make_token(user_id: str, org_id: str, role: str, secret: str, ttl_minutes: int) -> str:
    now = utcnow()
    return jwt.encode({"sub": user_id, "org": org_id, "role": role, "iat": now, "exp": now + timedelta(minutes=ttl_minutes)},
                      secret, algorithm="HS256")


def decode_token(token: str, secret: str) -> dict:
    return jwt.decode(token, secret, algorithms=["HS256"])


def role_at_least(role: str, needed: str) -> bool:
    return ROLE_RANK.get(role, -1) >= ROLE_RANK[needed]
