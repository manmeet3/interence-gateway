import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import structlog
from fastapi import HTTPException, Request

logger = structlog.get_logger(__name__)

_DAY_SECONDS = 86400


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after: int = 0


class SlidingWindowRateLimiter:
    """Per-user request limiter backed by a Redis sorted set of request timestamps."""

    def __init__(self, redis, limit: int, window_seconds: int = 60, clock=time.time) -> None:
        self._redis = redis
        self.limit = limit
        self.window = window_seconds
        self._clock = clock

    def _key(self, user_id: str) -> str:
        return f"ratelimit:{user_id}"

    async def hit(self, user_id: str) -> RateLimitResult:
        """Record a request and report whether it fits in the window."""
        key = self._key(user_id)
        now = self._clock()
        member = f"{now}:{uuid.uuid4().hex}"

        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, 0, now - self.window)
            pipe.zadd(key, {member: now})
            pipe.zcard(key)
            pipe.zrange(key, 0, 0, withscores=True)
            pipe.expire(key, self.window)
            _, _, count, oldest, _ = await pipe.execute()

        if count <= self.limit:
            return RateLimitResult(allowed=True)

        # Rejected requests must not extend their own lockout.
        await self._redis.zrem(key, member)
        retry_after = math.ceil(oldest[0][1] + self.window - now)
        return RateLimitResult(allowed=False, retry_after=max(1, retry_after))

    async def current(self, user_id: str) -> int:
        return await self._redis.zcount(self._key(user_id), self._clock() - self.window, "+inf")


class DailyTokenQuota:
    """Per-user token budget that resets at 00:00 UTC."""

    def __init__(self, redis, limit: int, clock=time.time) -> None:
        self._redis = redis
        self.limit = limit
        self._clock = clock

    def _key(self, user_id: str) -> str:
        day = datetime.fromtimestamp(self._clock(), tz=timezone.utc).strftime("%Y%m%d")
        return f"quota:tokens:{user_id}:{day}"

    def seconds_until_reset(self) -> int:
        return math.ceil(_DAY_SECONDS - self._clock() % _DAY_SECONDS)

    async def used(self, user_id: str) -> int:
        return int(await self._redis.get(self._key(user_id)) or 0)

    async def charge(self, user_id: str, tokens: int) -> None:
        key = self._key(user_id)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, tokens)
            # Keyed by date, so a TTL past the day boundary is just garbage collection.
            pipe.expire(key, 2 * _DAY_SECONDS)
            await pipe.execute()


# The helpers below sit between the limiters and the route handlers. A Redis failure
# must never take the gateway down, so every check fails open.

async def enforce_rate_limit(request: Request, user_id: str) -> None:
    limiter: SlidingWindowRateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        return
    try:
        result = await limiter.hit(user_id)
    except Exception as exc:
        logger.warning("rate_limiter_error", error=str(exc))
        return
    if not result.allowed:
        logger.info("rate_limited", limit=limiter.limit, retry_after=result.retry_after)
        raise HTTPException(
            status_code=429,
            detail={
                "error": "rate_limit_exceeded",
                "message": f"limit of {limiter.limit} requests per {limiter.window}s exceeded",
                "limit": limiter.limit,
                "retry_after_seconds": result.retry_after,
            },
            headers={"Retry-After": str(result.retry_after)},
        )


async def enforce_token_quota(request: Request, user_id: str) -> None:
    quota: DailyTokenQuota | None = getattr(request.app.state, "token_quota", None)
    if quota is None:
        return
    try:
        used = await quota.used(user_id)
    except Exception as exc:
        logger.warning("token_quota_error", error=str(exc))
        return
    # Checked before the call, so one in-flight request can overshoot the budget.
    if used >= quota.limit:
        retry_after = quota.seconds_until_reset()
        logger.info("quota_exceeded", used=used, limit=quota.limit)
        raise HTTPException(
            status_code=429,
            detail={
                "error": "daily_token_quota_exceeded",
                "message": f"daily quota of {quota.limit} tokens used up",
                "limit": quota.limit,
                "used": used,
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )


async def charge_tokens(request: Request, user_id: str, tokens: int) -> None:
    quota: DailyTokenQuota | None = getattr(request.app.state, "token_quota", None)
    if quota is None:
        return
    try:
        await quota.charge(user_id, tokens)
    except Exception as exc:
        logger.warning("token_quota_error", error=str(exc))
