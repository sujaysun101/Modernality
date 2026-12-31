"""
Production authentication and RBAC primitives for Modernality.

- Password hashing: Argon2id (`argon2-cffi`).
- Sessions: signed HS256 JWT in HttpOnly SameSite=Lax cookie backed by PostgreSQL
  `sessions` table for server-side revocation (no ephemeral in-memory session maps).
- RBAC: explicit hierarchy `viewer` < `member` < `admin`, enforced server-side.
- Fail-closed: missing `JWT_SECRET` in production or invalid/expired/revoked tokens
  always return 401/503 — never fall back to a default user or hardcoded secret.
"""

from __future__ import annotations

import datetime
import os
import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Optional

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import HTTPException, Request

ROLE_RANK = {
    "viewer": 1,
    "member": 2,
    "admin": 3,
}

SESSION_COOKIE_NAME = "modernality_session"
TOKEN_TTL_HOURS = 24
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)


@dataclass(frozen=True)
class AuthenticatedUser:
    id: str
    email: str
    name: str
    role: str
    jti: str


def normalize_email(email: str) -> str:
    cleaned = (email or "").strip().lower()
    if not _EMAIL_RE.fullmatch(cleaned) or len(cleaned) > 254:
        raise ValueError("Enter a valid email address.")
    return cleaned


def validate_password_strength(password: str) -> str:
    if not isinstance(password, str) or len(password) < 10:
        raise ValueError("Password must be at least 10 characters.")
    if len(password) > 128:
        raise ValueError("Password must be 128 characters or fewer.")
    return password


def hash_password(password: str) -> str:
    validate_password_strength(password)
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bool(_hasher.verify(password_hash, password))
    except (VerifyMismatchError, VerificationError, ValueError):
        return False


def get_jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET", "").strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Authentication signing key is not configured.",
        )
    if len(secret) < 32:
        raise HTTPException(
            status_code=503,
            detail="Authentication signing key must be at least 32 characters.",
        )
    return secret


def is_cookie_secure() -> bool:
    override = os.environ.get("AUTH_COOKIE_SECURE", "").strip().lower()
    if override in ("true", "1", "yes"):
        return True
    if override in ("false", "0", "no"):
        return False
    return os.environ.get("APP_ENV", "").strip().lower() == "production" or bool(
        os.environ.get("K_SERVICE")
    )


def create_session_token(
    user_id: str,
    email: str,
    name: str,
    role: str,
    ttl_hours: int = TOKEN_TTL_HOURS,
    secret: Optional[str] = None,
) -> tuple[str, str, datetime.datetime]:
    if role not in ROLE_RANK:
        raise ValueError(f"Unsupported role: {role}")
    signing_key = secret if secret is not None else get_jwt_secret()
    now = datetime.datetime.now(datetime.timezone.utc)
    expires_at = now + datetime.timedelta(hours=ttl_hours)
    jti = secrets.token_hex(16)
    payload = {
        "sub": user_id,
        "email": email,
        "name": name,
        "role": role,
        "jti": jti,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, signing_key, algorithm="HS256")
    return token, jti, expires_at


def decode_session_token(token: str, secret: Optional[str] = None) -> AuthenticatedUser:
    signing_key = secret if secret is not None else get_jwt_secret()
    try:
        payload = jwt.decode(
            token,
            signing_key,
            algorithms=["HS256"],
            options={"require": ["sub", "email", "role", "jti", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired session.") from exc
    role = str(payload.get("role", "")).strip().lower()
    if role not in ROLE_RANK:
        raise HTTPException(status_code=401, detail="Invalid session role.")
    return AuthenticatedUser(
        id=str(payload["sub"]),
        email=str(payload["email"]),
        name=str(payload.get("name", "")),
        role=role,
        jti=str(payload["jti"]),
    )


def extract_session_token(request: Request) -> Optional[str]:
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie:
        return cookie.strip()
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        return token or None
    return None


def has_min_role(actual_role: str, required_role: str) -> bool:
    if actual_role not in ROLE_RANK or required_role not in ROLE_RANK:
        return False
    return ROLE_RANK[actual_role] >= ROLE_RANK[required_role]


def require_min_role(user: AuthenticatedUser, required_role: str) -> None:
    if not has_min_role(user.role, required_role):
        raise HTTPException(
            status_code=403,
            detail=f"Insufficient permissions; requires {required_role}.",
        )


def new_user_id() -> str:
    return f"usr_{uuid.uuid4().hex[:20]}"


def new_session_id() -> str:
    return f"ses_{uuid.uuid4().hex[:20]}"
