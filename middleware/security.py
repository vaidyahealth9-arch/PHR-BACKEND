"""Security headers and lightweight rate-limiting middleware for PHR backend."""

from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from typing import Callable, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """Fixed-window rate limiter backed by Redis when REDIS_URL is set, with bounded memory fallback."""

    _MAX_BUCKETS = 20_000

    def __init__(self, redis_url: Optional[str] = None):
        self._redis = None
        self._buckets: dict[str, tuple[int, float]] = {}
        url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
        if url:
            try:
                import redis

                self._redis = redis.from_url(url, decode_responses=True, socket_timeout=1.5)
            except Exception as exc:
                logger.warning("RateLimiter Redis init failed, using bounded memory fallback: %s", exc)
                self._redis = None

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, reset_at) in self._buckets.items() if reset_at <= now]
        for k in expired:
            self._buckets.pop(k, None)
        if len(self._buckets) > self._MAX_BUCKETS:
            oldest = sorted(self._buckets.items(), key=lambda x: x[1][1])[: len(self._buckets) - self._MAX_BUCKETS]
            for k, _ in oldest:
                self._buckets.pop(k, None)

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.time()
        window_bucket = int(now // window_seconds)
        redis_key = f"phr:rl:{key}:{window_bucket}"

        if self._redis is not None:
            try:
                count = int(self._redis.incr(redis_key))
                if count == 1:
                    self._redis.expire(redis_key, window_seconds + 5)
                if count > limit:
                    retry_after = max(1, int((window_bucket + 1) * window_seconds - now))
                    return False, retry_after
                return True, 0
            except Exception as exc:
                logger.warning("RateLimiter Redis error, falling back to memory: %s", exc)

        self._prune(now)
        count, reset_at = self._buckets.get(redis_key, (0, (window_bucket + 1) * window_seconds))
        count += 1
        self._buckets[redis_key] = (count, reset_at)
        if count > limit:
            return False, max(1, int(reset_at - now))
        return True, 0


# (path_prefix, max_requests, window_seconds, bucket_name)
_DEFAULT_RULES: tuple[tuple[str, int, int, str], ...] = (
    ("/api/v1/auth/login-password", 15, 60, "login_pw"),
    ("/api/v1/auth/signup", 10, 60, "signup"),
    ("/api/v1/auth/verify-firebase-token", 20, 60, "fb_verify"),
    ("/api/v1/auth/send-otp", 10, 60, "send_otp"),
    ("/api/v1/auth/verify-otp", 20, 60, "verify_otp"),
    ("/api/v1/checkin/phone-status", 20, 60, "checkin_phone"),
    ("/api/v1/checkin/submit", 15, 60, "checkin_submit"),
    ("/api/v1/share/", 60, 60, "share_read"),
)

_rate_limiter = RateLimiter()


async def rate_limit_middleware(request: Request, call_next: Callable):
    if os.getenv("DISABLE_RATE_LIMITING", "false").lower() == "true":
        return await call_next(request)

    path = request.url.path
    for prefix, limit, window, name in _DEFAULT_RULES:
        if path.startswith(prefix):
            ip = _client_ip(request)
            allowed, retry_after = _rate_limiter.check(f"{name}:{ip}", limit, window)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "Too many requests. Please try again shortly.",
                            "details": {"retry_after_seconds": retry_after},
                        }
                    },
                    headers={"Retry-After": str(retry_after)},
                )
            break

    return await call_next(request)


async def security_headers_middleware(request: Request, call_next: Callable):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    if os.getenv("ENVIRONMENT", "development").strip().lower() in {"prod", "production"}:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response
