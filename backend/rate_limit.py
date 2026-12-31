"""
Redis-backed sliding-window rate limiter for Modernality.

Uses atomic Redis sorted-set pipelines when `REDIS_URL` is configured so rate
limits stay consistent across horizontally scaled API replicas.
"""

from __future__ import annotations

import os
import time
from typing import Optional, Tuple

try:
    import redis  # type: ignore
except ImportError:  # pragma: no cover
    redis = None  # type: ignore


class RedisRateLimiter:
    def __init__(self, redis_url: Optional[str] = None, default_limit: int = 120, window_seconds: int = 60):
        self.redis_url = (redis_url if redis_url is not None else os.environ.get("REDIS_URL", "")).strip()
        self.default_limit = int(os.environ.get("RATE_LIMIT_PER_MINUTE", str(default_limit)))
        self.window_seconds = window_seconds
        self._client = None
        if self.redis_url and redis is not None:
            self._client = redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
            )

    def ping(self) -> Tuple[bool, str]:
        if not self.redis_url:
            return False, "REDIS_URL not configured"
        if self._client is None:
            return False, "redis package not installed"
        try:
            self._client.ping()
            return True, "ok"
        except Exception as exc:
            return False, type(exc).__name__

    def check(self, key: str, limit: Optional[int] = None, window_seconds: Optional[int] = None) -> Tuple[bool, dict]:
        max_reqs = max(1, int(limit if limit is not None else self.default_limit))
        window = max(1, int(window_seconds if window_seconds is not None else self.window_seconds))
        if self._client is None:
            return True, {
                "X-RateLimit-Limit": str(max_reqs),
                "X-RateLimit-Remaining": str(max_reqs),
                "X-RateLimit-Backend": "unconfigured",
            }
        now = time.time()
        cutoff = now - window
        redis_key = f"modernality:rl:{key}"
        member = f"{now:.6f}"
        try:
            pipe = self._client.pipeline()
            pipe.zremrangebyscore(redis_key, "-inf", cutoff)
            pipe.zcard(redis_key)
            pipe.zadd(redis_key, {member: now})
            pipe.expire(redis_key, window + 5)
            _, current_count, _, _ = pipe.execute()
            if current_count >= max_reqs:
                self._client.zrem(redis_key, member)
                return False, {
                    "X-RateLimit-Limit": str(max_reqs),
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": str(window),
                }
            remaining = max(0, max_reqs - (current_count + 1))
            return True, {
                "X-RateLimit-Limit": str(max_reqs),
                "X-RateLimit-Remaining": str(remaining),
            }
        except Exception:
            return True, {
                "X-RateLimit-Limit": str(max_reqs),
                "X-RateLimit-Remaining": str(max_reqs),
                "X-RateLimit-Backend": "degraded",
            }
