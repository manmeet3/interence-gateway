from __future__ import annotations

from dataclasses import dataclass

import httpx
from fastapi import FastAPI

from app.api.middleware.rate_limit import DailyTokenQuota, SlidingWindowRateLimiter
from app.api.routes import admin, chat
from app.providers.base import LLMResponse


class FakePipeline:
    """Buffers commands like redis-py's pipeline and replays them on execute()."""

    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[tuple[str, tuple]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __getattr__(self, name: str):
        def queue(*args, **kwargs):
            self._ops.append((name, args))
        return queue

    async def execute(self):
        return [await getattr(self._redis, name)(*args) for name, args in self._ops]


class FakeRedis:
    """In-memory async Redis stand-in covering the sorted-set and counter calls the limiters use."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.counters: dict[str, int] = {}
        self.should_fail = False

    def _check(self) -> None:
        if self.should_fail:
            raise ConnectionError("Redis connection lost")

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        self._check()
        return FakePipeline(self)

    async def zremrangebyscore(self, key, lo, hi):
        self._check()
        zset = self.zsets.get(key, {})
        for member in [m for m, s in zset.items() if lo <= s <= hi]:
            del zset[member]

    async def zadd(self, key, mapping):
        self._check()
        self.zsets.setdefault(key, {}).update(mapping)

    async def zcard(self, key):
        self._check()
        return len(self.zsets.get(key, {}))

    async def zrange(self, key, start, end, withscores=False):
        self._check()
        ordered = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        return ordered[start : end + 1]

    async def zrem(self, key, member):
        self._check()
        self.zsets.get(key, {}).pop(member, None)

    async def zcount(self, key, lo, hi):
        self._check()
        hi = float("inf") if hi == "+inf" else hi
        return sum(1 for s in self.zsets.get(key, {}).values() if lo <= s <= hi)

    async def expire(self, key, seconds):
        self._check()

    async def incrby(self, key, amount):
        self._check()
        self.counters[key] = self.counters.get(key, 0) + amount

    async def get(self, key):
        self._check()
        value = self.counters.get(key)
        return None if value is None else str(value)


class Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# --- SlidingWindowRateLimiter ---

async def test_allows_up_to_limit_then_rejects():
    limiter = SlidingWindowRateLimiter(FakeRedis(), limit=3, clock=Clock())
    for _ in range(3):
        assert (await limiter.hit("alice")).allowed
    assert not (await limiter.hit("alice")).allowed


async def test_limits_are_per_user():
    limiter = SlidingWindowRateLimiter(FakeRedis(), limit=1, clock=Clock())
    assert (await limiter.hit("alice")).allowed
    assert (await limiter.hit("bob")).allowed
    assert not (await limiter.hit("alice")).allowed


async def test_window_slides_and_retry_after_points_at_oldest_request():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(FakeRedis(), limit=2, window_seconds=60, clock=clock)
    await limiter.hit("alice")  # t=0
    clock.now += 20
    await limiter.hit("alice")  # t=20

    clock.now += 10  # t=30, window still holds both
    rejected = await limiter.hit("alice")
    assert not rejected.allowed
    assert rejected.retry_after == 30  # the t=0 request leaves the window at t=60

    clock.now += 31  # t=61, t=0 request has expired
    assert (await limiter.hit("alice")).allowed


async def test_rejected_requests_do_not_extend_lockout():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(FakeRedis(), limit=1, window_seconds=60, clock=clock)
    await limiter.hit("alice")
    for _ in range(5):
        clock.now += 5
        assert not (await limiter.hit("alice")).allowed
    clock.now += 40  # t=65: only the t=0 request ever counted
    assert (await limiter.hit("alice")).allowed


async def test_current_counts_requests_in_window():
    clock = Clock()
    limiter = SlidingWindowRateLimiter(FakeRedis(), limit=10, window_seconds=60, clock=clock)
    await limiter.hit("alice")
    clock.now += 30
    await limiter.hit("alice")
    assert await limiter.current("alice") == 2
    clock.now += 40
    assert await limiter.current("alice") == 1


# --- DailyTokenQuota ---

async def test_quota_accumulates_and_resets_at_utc_midnight():
    clock = Clock(now=86400 * 19000 + 3600)  # 01:00 UTC on some day
    quota = DailyTokenQuota(FakeRedis(), limit=100, clock=clock)
    await quota.charge("alice", 30)
    await quota.charge("alice", 20)
    assert await quota.used("alice") == 50
    assert await quota.used("bob") == 0
    assert quota.seconds_until_reset() == 86400 - 3600

    clock.now += 86400  # next day, fresh counter
    assert await quota.used("alice") == 0


# --- HTTP behaviour ---

@dataclass
class _Routed:
    response: LLMResponse
    classification: str = "simple"
    providers_attempted: tuple = ("ollama",)
    fallback_reason: str | None = None


class StubRouter:
    def __init__(self, tokens_in: int = 10, tokens_out: int = 5) -> None:
        self.calls = 0
        self._tokens = (tokens_in, tokens_out)

    async def route(self, messages, requested_model=None):
        self.calls += 1
        return _Routed(
            LLMResponse(
                content="ok", model="llama3.2", provider="ollama",
                tokens_in=self._tokens[0], tokens_out=self._tokens[1],
            )
        )


def make_app(*, api_keys=None, limit=100, quota=1000, redis=None, router=None) -> FastAPI:
    redis = redis or FakeRedis()
    app = FastAPI()
    app.include_router(chat.router)
    app.include_router(admin.router)
    app.state.redis = redis
    app.state.router = router or StubRouter()
    app.state.api_keys = api_keys or {}
    app.state.rate_limiter = SlidingWindowRateLimiter(redis, limit=limit)
    app.state.token_quota = DailyTokenQuota(redis, limit=quota)
    return app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def chat_body(user_id: str = "anyone") -> dict:
    return {"messages": [{"role": "user", "content": "hi"}], "user_id": user_id}


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


async def test_auth_rejects_missing_and_invalid_keys():
    async with client_for(make_app(api_keys={"sk-a": "alice"})) as client:
        missing = await client.post("/v1/chat", json=chat_body())
        wrong = await client.post("/v1/chat", json=chat_body(), headers=bearer("sk-nope"))
        ok = await client.post("/v1/chat", json=chat_body(), headers=bearer("sk-a"))
    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert ok.status_code == 200


async def test_authenticated_identity_overrides_body_user_id():
    # Claiming a different user_id in the body must not dodge alice's limit.
    app = make_app(api_keys={"sk-a": "alice"}, limit=1)
    async with client_for(app) as client:
        first = await client.post("/v1/chat", json=chat_body("mallory-1"), headers=bearer("sk-a"))
        second = await client.post("/v1/chat", json=chat_body("mallory-2"), headers=bearer("sk-a"))
    assert first.status_code == 200
    assert second.status_code == 429


async def test_rate_limit_returns_429_with_retry_after():
    async with client_for(make_app(limit=1)) as client:
        await client.post("/v1/chat", json=chat_body())
        resp = await client.post("/v1/chat", json=chat_body())
    assert resp.status_code == 429
    assert resp.json()["detail"]["error"] == "rate_limit_exceeded"
    assert int(resp.headers["Retry-After"]) >= 1


async def test_tokens_are_charged_and_quota_blocks_further_calls():
    router = StubRouter(tokens_in=60, tokens_out=40)
    async with client_for(make_app(quota=100, router=router)) as client:
        first = await client.post("/v1/chat", json=chat_body())
        second = await client.post("/v1/chat", json=chat_body())
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["detail"]["error"] == "daily_token_quota_exceeded"
    assert router.calls == 1  # blocked before reaching a provider


async def test_cache_hits_count_as_requests_but_not_tokens():
    class HitCache:
        async def get(self, messages, model=None):
            from app.cache.base import CacheHitResult
            return CacheHitResult(
                response=LLMResponse("cached", "llama3.2", 100, 100, "ollama"), cache_type="exact"
            )

    # Quota already exhausted by tokens: a cache hit is still served and charges nothing.
    app = make_app(quota=1, limit=2)
    app.state.cache_manager = HitCache()
    await app.state.token_quota.charge("anyone", 999)
    async with client_for(app) as client:
        hit1 = await client.post("/v1/chat", json=chat_body())
        hit2 = await client.post("/v1/chat", json=chat_body())
        hit3 = await client.post("/v1/chat", json=chat_body())
    assert [hit1.status_code, hit2.status_code, hit3.status_code] == [200, 200, 429]
    assert await app.state.token_quota.used("anyone") == 999


async def test_redis_failure_fails_open():
    redis = FakeRedis()
    redis.should_fail = True
    async with client_for(make_app(limit=1, redis=redis)) as client:
        responses = [await client.post("/v1/chat", json=chat_body()) for _ in range(3)]
    assert [r.status_code for r in responses] == [200, 200, 200]


async def test_admin_usage_reports_callers_own_usage():
    app = make_app(api_keys={"sk-a": "alice", "sk-b": "bob"}, limit=10, quota=500)
    async with client_for(app) as client:
        await client.post("/v1/chat", json=chat_body(), headers=bearer("sk-a"))
        alice = await client.get("/admin/usage", headers=bearer("sk-a"))
        bob = await client.get("/admin/usage", headers=bearer("sk-b"))
        anon = await client.get("/admin/usage")
    assert alice.json()["requests"]["used"] == 1
    assert alice.json()["tokens"]["used"] == 15
    assert bob.json()["requests"]["used"] == 0
    assert anon.status_code == 401


async def test_admin_usage_requires_auth_to_be_configured():
    async with client_for(make_app()) as client:
        resp = await client.get("/admin/usage")
    assert resp.status_code == 403
