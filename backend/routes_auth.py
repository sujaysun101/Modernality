"""
Production auth, RBAC, admin audit, and readiness routes for Modernality.

All user accounts and revocable sessions persist in standalone PostgreSQL
(`backend/migrations/001_auth_rbac_audit.sql`). Never relies on in-memory Maps
and never fails open.
"""

from __future__ import annotations

import os
from typing import Optional

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from psycopg.rows import dict_row

from backend.auth import (
    SESSION_COOKIE_NAME,
    TOKEN_TTL_HOURS,
    AuthenticatedUser,
    create_session_token,
    decode_session_token,
    extract_session_token,
    hash_password,
    is_cookie_secure,
    new_session_id,
    new_user_id,
    normalize_email,
    require_min_role,
    verify_password,
)
from backend.rate_limit import RedisRateLimiter

router = APIRouter()
rate_limiter = RedisRateLimiter()


class SignUpRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=128)
    name: str = Field(min_length=1, max_length=120)


class SignInRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


def _get_db_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise HTTPException(status_code=503, detail="Database is not configured.")
    return url


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_cookie_secure(),
        samesite="lax",
        max_age=TOKEN_TTL_HOURS * 3600,
        path="/",
    )


def _enforce_rate_limit(request: Request, bucket: str, limit: int) -> None:
    client_ip = (request.client.host if request.client else "unknown")[:64]
    allowed, _headers = rate_limiter.check(f"{bucket}:{client_ip}", limit=limit, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests. Please try again shortly.")


def get_current_user(request: Request) -> AuthenticatedUser:
    token = extract_session_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")
    user = decode_session_token(token)
    db_url = _get_db_url()
    with psycopg.connect(db_url, autocommit=True, connect_timeout=3, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.revoked_at, s.expires_at, u.role, u.is_active
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_jti = %s AND s.user_id = %s;
                """,
                (user.jti, user.id),
            )
            row = cur.fetchone()
    if not row or row["revoked_at"] is not None or not row["is_active"]:
        raise HTTPException(status_code=401, detail="Session has been revoked or deactivated.")
    return AuthenticatedUser(
        id=user.id,
        email=user.email,
        name=user.name,
        role=str(row["role"]),
        jti=user.jti,
    )


def require_admin(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    require_min_role(user, "admin")
    return user


@router.get("/ready")
def readiness_check(response: Response):
    db_url = os.environ.get("DATABASE_URL", "").strip()
    pg_ok = False
    pg_status = "unconfigured"
    if db_url:
        try:
            with psycopg.connect(db_url, autocommit=True, connect_timeout=2) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1;")
            pg_ok = True
            pg_status = "ok"
        except Exception as exc:
            pg_status = type(exc).__name__

    redis_ok, redis_status = rate_limiter.ping()
    is_prod = os.environ.get("APP_ENV", "").strip().lower() == "production" or bool(
        os.environ.get("K_SERVICE")
    )
    overall_ok = pg_ok and (redis_ok or not is_prod)
    if not overall_ok and is_prod:
        response.status_code = 503
    return {
        "status": "ready" if overall_ok else "degraded",
        "postgres": {"ok": pg_ok, "detail": pg_status},
        "redis": {"ok": redis_ok, "detail": redis_status},
    }


@router.post("/api/auth/sign-up", status_code=201)
def sign_up(payload: SignUpRequest, request: Request, response: Response):
    _enforce_rate_limit(request, "signup", limit=15)
    try:
        email = normalize_email(payload.email)
        pw_hash = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    db_url = _get_db_url()
    user_id = new_user_id()
    name = payload.name.strip()
    with psycopg.connect(db_url, autocommit=True, connect_timeout=3) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE email = %s;", (email,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="An account with this email already exists.")
            cur.execute(
                """
                INSERT INTO users (id, email, name, password_hash, role, is_active)
                VALUES (%s, %s, %s, %s, 'member', TRUE);
                """,
                (user_id, email, name, pw_hash),
            )
            token, jti, expires_at = create_session_token(user_id, email, name, "member")
            ip_addr = (request.client.host if request.client else "")[:64]
            cur.execute(
                """
                INSERT INTO sessions (id, user_id, token_jti, expires_at, user_agent, ip_address)
                VALUES (%s, %s, %s, %s, %s, %s);
                """,
                (
                    new_session_id(),
                    user_id,
                    jti,
                    expires_at,
                    request.headers.get("User-Agent", "")[:300],
                    ip_addr,
                ),
            )
    _set_session_cookie(response, token)
    return {"user": {"id": user_id, "email": email, "name": name, "role": "member"}}


@router.post("/api/auth/sign-in")
def sign_in(payload: SignInRequest, request: Request, response: Response):
    _enforce_rate_limit(request, "signin", limit=20)
    try:
        email = normalize_email(payload.email)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    db_url = _get_db_url()
    with psycopg.connect(db_url, autocommit=True, connect_timeout=3, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, password_hash, role, is_active FROM users WHERE email = %s;",
                (email,),
            )
            user_row = cur.fetchone()
            if not user_row or not user_row["is_active"] or not verify_password(
                payload.password, user_row["password_hash"]
            ):
                raise HTTPException(status_code=401, detail="Invalid email or password.")
            token, jti, expires_at = create_session_token(
                user_row["id"], user_row["email"], user_row["name"], user_row["role"]
            )
            ip_addr = (request.client.host if request.client else "")[:64]
            cur.execute(
                """
                INSERT INTO sessions (id, user_id, token_jti, expires_at, user_agent, ip_address)
                VALUES (%s, %s, %s, %s, %s, %s);
                """,
                (
                    new_session_id(),
                    user_row["id"],
                    jti,
                    expires_at,
                    request.headers.get("User-Agent", "")[:300],
                    ip_addr,
                ),
            )
    _set_session_cookie(response, token)
    return {
        "user": {
            "id": user_row["id"],
            "email": user_row["email"],
            "name": user_row["name"],
            "role": user_row["role"],
        }
    }


@router.post("/api/auth/sign-out")
def sign_out(request: Request, response: Response):
    token = extract_session_token(request)
    if token:
        try:
            user = decode_session_token(token)
            db_url = os.environ.get("DATABASE_URL", "").strip()
            if db_url:
                with psycopg.connect(db_url, autocommit=True, connect_timeout=3) as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE sessions SET revoked_at = NOW() WHERE token_jti = %s;",
                            (user.jti,),
                        )
        except HTTPException:
            pass
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/api/auth/me")
def get_me(user: AuthenticatedUser = Depends(get_current_user)):
    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
        }
    }


@router.get("/api/admin/audit")
def list_audit_logs(
    limit: int = 50,
    admin: AuthenticatedUser = Depends(require_admin),
):
    capped = max(1, min(int(limit), 200))
    db_url = _get_db_url()
    with psycopg.connect(db_url, autocommit=True, connect_timeout=3, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, actor_user_id, action, resource_type, resource_id, created_at
                FROM audit_logs
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                (capped,),
            )
            rows = cur.fetchall()
    return {"requested_by": admin.email, "count": len(rows), "events": rows}
