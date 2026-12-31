import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import auth, rate_limit  # noqa: E402

TEST_SECRET = "s" * 48


class TestAuthAndRbac(unittest.TestCase):
    def test_argon2id_hash_verify_and_password_policy(self):
        with self.assertRaises(ValueError):
            auth.hash_password("short")
        hashed = auth.hash_password("correct-horse-battery-staple")
        self.assertTrue(hashed.startswith("$argon2id$"))
        self.assertTrue(auth.verify_password("correct-horse-battery-staple", hashed))
        self.assertFalse(auth.verify_password("wrong-password", hashed))

    def test_email_normalization(self):
        self.assertEqual(auth.normalize_email("  Alice@Example.ORG "), "alice@example.org")
        with self.assertRaises(ValueError):
            auth.normalize_email("not-an-email")

    def test_jwt_secret_fails_closed(self):
        with mock.patch.dict(os.environ, {"JWT_SECRET": ""}, clear=False):
            with self.assertRaises(HTTPException) as ctx:
                auth.get_jwt_secret()
            self.assertEqual(ctx.exception.status_code, 503)
        with mock.patch.dict(os.environ, {"JWT_SECRET": "too-short"}, clear=False):
            with self.assertRaises(HTTPException) as ctx:
                auth.get_jwt_secret()
            self.assertEqual(ctx.exception.status_code, 503)

    def test_session_token_roundtrip_and_rbac(self):
        token, jti, _ = auth.create_session_token(
            user_id="usr_1",
            email="viewer@example.org",
            name="Viewer",
            role="viewer",
            secret=TEST_SECRET,
        )
        decoded = auth.decode_session_token(token, secret=TEST_SECRET)
        self.assertEqual(decoded.id, "usr_1")
        self.assertEqual(decoded.role, "viewer")
        self.assertEqual(decoded.jti, jti)

        with self.assertRaises(HTTPException) as ctx:
            auth.require_min_role(decoded, "admin")
        self.assertEqual(ctx.exception.status_code, 403)

        admin = auth.AuthenticatedUser("usr_2", "admin@example.org", "Admin", "admin", "jti2")
        auth.require_min_role(admin, "member")
        auth.require_min_role(admin, "admin")

    def test_tampered_token_rejected(self):
        token, _, _ = auth.create_session_token(
            "usr_1", "a@b.co", "A", "member", secret=TEST_SECRET
        )
        with self.assertRaises(HTTPException) as ctx:
            auth.decode_session_token(token + "x", secret=TEST_SECRET)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_cookie_secure_defaults_true_in_production(self):
        with mock.patch.dict(os.environ, {"APP_ENV": "production", "AUTH_COOKIE_SECURE": ""}, clear=False):
            self.assertTrue(auth.is_cookie_secure())
        with mock.patch.dict(os.environ, {"APP_ENV": "development", "AUTH_COOKIE_SECURE": "false"}, clear=False):
            self.assertFalse(auth.is_cookie_secure())


class TestRateLimiterAndInfra(unittest.TestCase):
    def test_rate_limiter_unconfigured_is_explicit(self):
        limiter = rate_limit.RedisRateLimiter(redis_url="", default_limit=10)
        ok, headers = limiter.check("ip:127.0.0.1")
        self.assertTrue(ok)
        self.assertEqual(headers["X-RateLimit-Backend"], "unconfigured")

    def test_rate_limiter_blocks_over_limit_with_retry_after(self):
        limiter = rate_limit.RedisRateLimiter(redis_url="", default_limit=2)

        class FakePipe:
            def zremrangebyscore(self, *args):
                return self

            def zcard(self, *args):
                return self

            def zadd(self, *args):
                return self

            def expire(self, *args):
                return self

            def execute(self):
                return (0, 2, 1, True)

        class FakeRedis:
            def pipeline(self):
                return FakePipe()

            def zrem(self, *args):
                return 1

        limiter._client = FakeRedis()
        allowed, headers = limiter.check("signin:1.2.3.4", limit=2, window_seconds=60)
        self.assertFalse(allowed)
        self.assertEqual(headers["X-RateLimit-Remaining"], "0")
        self.assertEqual(headers["Retry-After"], "60")

    def test_migration_and_dockerfile_hardening(self):
        sql = (ROOT / "backend" / "migrations" / "001_auth_rbac_audit.sql").read_text(encoding="utf-8")
        for table in ("CREATE TABLE IF NOT EXISTS users", "CREATE TABLE IF NOT EXISTS sessions", "CREATE TABLE IF NOT EXISTS audit_logs"):
            self.assertIn(table, sql)
        self.assertIn("CHECK (role IN ('admin', 'member', 'viewer'))", sql)

        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER appuser", dockerfile)
        self.assertNotIn("chmod -R 777", dockerfile)

        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("redis:7-alpine", compose)
        self.assertIn("postgres:17-alpine", compose)
        self.assertIn("qdrant/qdrant", compose)


if __name__ == "__main__":
    unittest.main()
