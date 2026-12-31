"""
Idempotent admin account bootstrap driven exclusively by environment variables.

Required env vars:
- DATABASE_URL
- ADMIN_EMAIL
- ADMIN_PASSWORD (min 10 chars)
Optional env vars:
- ADMIN_NAME (defaults to "Admin")

Never hardcode plaintext admin secrets in git.
"""

from __future__ import annotations

import os
import sys

import psycopg

from backend.auth import hash_password, new_user_id, normalize_email


def seed_admin_from_env() -> int:
    database_url = os.environ.get("DATABASE_URL", "").strip()
    raw_email = os.environ.get("ADMIN_EMAIL", "").strip()
    raw_password = os.environ.get("ADMIN_PASSWORD", "")
    admin_name = os.environ.get("ADMIN_NAME", "Admin").strip() or "Admin"

    if not database_url or not raw_email or not raw_password:
        print(
            "Skipping admin seed: DATABASE_URL, ADMIN_EMAIL, and ADMIN_PASSWORD must all be set.",
            file=sys.stderr,
        )
        return 1

    email = normalize_email(raw_email)
    pw_hash = hash_password(raw_password)
    user_id = new_user_id()

    with psycopg.connect(database_url, autocommit=True, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (id, email, name, password_hash, role, is_active)
                VALUES (%s, %s, %s, %s, 'admin', TRUE)
                ON CONFLICT (email) DO UPDATE
                SET name = EXCLUDED.name,
                    role = 'admin',
                    is_active = TRUE,
                    updated_at = NOW();
                """,
                (user_id, email, admin_name, pw_hash),
            )
    print(f"Seeded/updated admin account for {email}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(seed_admin_from_env())
