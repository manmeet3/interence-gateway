# Working Doc — LLM Inference Gateway

A running log of what's been built and how it was verified. Newest phase on top.

---

## Phase 4 — Auth, Rate Limiting & Quotas

**Status:** Complete and verified — 32/32 unit tests pass (14 new + 18 existing) and
the behaviour was exercised live against the `docker compose` stack with real Ollama.
Changes are not yet committed.

### Goal

Stop one caller from monopolising the gateway or running up unbounded upstream
cost: identify callers by API key, cap their request rate, and cap their daily
token spend. Redis trouble must never take the gateway down.

### What was built

| Area | File | What it does |
|------|------|--------------|
| Auth | `gateway/app/api/middleware/auth.py` | `authenticate` resolves `Authorization: Bearer <key>` to a user_id via constant-time compare against `API_KEYS`. Returns `None` when no keys are configured (auth disabled). `require_user` is the strict variant for endpoints that need an identity. |
| Rate limiter | `gateway/app/api/middleware/rate_limit.py` | `SlidingWindowRateLimiter`: per-user Redis sorted set of request timestamps, one `MULTI/EXEC` pipeline per request. Rejected requests are removed again so they don't extend their own lockout. |
| Token quota | `gateway/app/api/middleware/rate_limit.py` | `DailyTokenQuota`: per-user, per-UTC-day counter (`quota:tokens:{user}:{YYYYMMDD}`), charged with actual `tokens_in + tokens_out` after a real provider call. |
| Fail-open helpers | `gateway/app/api/middleware/rate_limit.py` | `enforce_rate_limit`, `enforce_token_quota`, `charge_tokens` raise structured 429s (with `Retry-After`) and swallow Redis errors with a warning log. |
| Admin | `gateway/app/api/routes/admin.py` | `GET /admin/usage` returns the caller's own request-window and token usage. |
| Chat endpoint | `gateway/app/api/routes/chat.py` | Authenticated identity overrides body `user_id`; rate limit runs before the cache; token quota is checked only on a cache miss and charged after routing. |
| Wiring | `gateway/app/main.py` | Builds limiter/quota in lifespan, logs `auth_disabled` when `API_KEYS` is unset, mounts the admin router. |
| Config | `gateway/app/config.py`, `.env.example` | `api_keys` (JSON map key → user_id), `enable_rate_limit`, `rate_limit_requests_per_minute` (60), `daily_token_quota` (100000). |
| Unit tests | `gateway/tests/unit/test_rate_limit.py` | 14 tests, in-memory fake Redis, injectable clock, in-process ASGI app with a stub router. |

### Design decisions

- **Identity comes from the key, not the body.** With auth on, a client-supplied `user_id` is ignored, so it can't be changed to dodge a limit. With `API_KEYS` unset the body `user_id` is trusted (local-dev default) and a warning is logged at startup.
- **Cache hits count toward the request rate but not the token quota.** The rate limit protects the gateway, so it runs first. Hits cost no upstream tokens, so a user who has exhausted their tokens can still be served cached answers.
- **Fail open.** Any Redis error in the limiter or quota is logged and the request proceeds, matching the "Redis down: bypass and continue" constraint.
- **Quota is checked before the call and charged after**, so one in-flight request can overshoot the budget; the 429 applies to the next request.
- **`/admin/usage` is own-usage only**, which avoids needing an admin role. `/admin/costs` is deferred to Phase 7 (needs the Postgres request logs).

### How it was verified

**Unit tests — 32/32 passed** (run inside the app container; see "How to re-run").

- Limiter: allows up to the limit then rejects; limits are per user; the window slides and `Retry-After` points at when the oldest request leaves; rejected requests don't extend the lockout; `current()` counts only in-window requests.
- Quota: accumulates per user, resets at 00:00 UTC.
- HTTP: 401 for missing/invalid key; authenticated identity beats the body `user_id`; 429 + `Retry-After` on rate limit; tokens charged and quota blocks before reaching a provider; cache hits count as requests but not tokens; Redis failure fails open; `/admin/usage` reports only the caller's own numbers and returns 403 when auth isn't configured.

**Limiter against the real redis-py client.** Docker was not running at the time, so this used `fakeredis` (an emulator driven through the real client) rather than a Redis server: 5 hits at limit 3 → `[True, True, True, False, False]`, `zcard` stayed 3 (rejections removed), key TTL 60s, quota key TTL 172800s.

**Live, against the running compose stack** with real Ollama (`llama3.2`), 2 API keys, limit 3 requests/min and a 50-token daily quota:

| Check | Result |
|-------|--------|
| No key / bad key | 401, `unauthorized` |
| Request with spoofed body `user_id` | Logged and limited as the key's owner |
| Cache hit | 200 in 0.12 ms; request count +1, tokens unchanged (34 → 34) |
| 4th request within the minute | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| Second user while the first is limited | Unaffected |
| User over token quota (54/50) | New prompt → 429 `daily_token_quota_exceeded`; their cached prompt → 200 |
| `GET /admin/usage` | Correct per-user numbers; 401 without a key |
| Redis stopped | `/v1/chat` still 200; `rate_limiter_error` / `token_quota_error` warnings logged |

### Issue found and fixed during testing

The Phase 3 commit (`80c54b7`) deleted the two lines in `main.py` that set `app.state.providers` and `app.state.router`. Every cache-miss request to `/v1/chat` would have raised `AttributeError`, and so would shutdown. The Phase 3 unit tests don't touch that path, so it went unnoticed. The two lines were restored. Phase 3 had only been verified by unit tests, not compose.

### How to re-run (nothing installed on the host)

The app code is volume-mounted, so no rebuild is needed for code changes. Put the test settings in a throwaway override file instead of editing `docker-compose.yml`:

```yaml
# compose.test.yml
services:
  app:
    environment:
      API_KEYS: '{"sk-alice": "alice", "sk-bob": "bob"}'
      RATE_LIMIT_REQUESTS_PER_MINUTE: "3"
      DAILY_TOKEN_QUOTA: "50"
```

```bash
docker compose -f docker-compose.yml -f compose.test.yml up -d
docker compose exec app sh -c "pip install -q pytest pytest-asyncio && python -m pytest tests -q"
curl -s -X POST localhost:8000/v1/chat -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer sk-alice' \
  -d '{"user_id":"x","messages":[{"role":"user","content":"hi"}]}'
curl -s localhost:8000/admin/usage -H 'Authorization: Bearer sk-alice'
docker compose down
```

Redis state persists in a volume; clear `ratelimit:*`, `quota:*` and `cache:*` between runs.

### Known limitations

- Auth is off (body `user_id` trusted) when `API_KEYS` is unset — a prod deploy that forgets the variable would run open.
- `docker-compose.yml` does not pass `API_KEYS` through (an empty value fails JSON parsing); use the override file above.
- API keys live in an env var. Moving them to Secrets Manager / a Postgres table is Phase 7 work.
- The quota can be overshot by an in-flight request (see design decisions).

### Out of scope for Phase 4 (later phases)

- `/admin/costs` (needs Postgres request logs — Phase 7)
- Streaming endpoint (Phase 5); Prometheus metrics for rate-limit/quota events (Phase 6)

---

## Phase 3 — Dual-Layer Caching (Exact & Semantic)

**Status:** Complete and verified — 18/18 unit tests pass (cache + routing) with zero external network dependencies.

### Goal

Eliminate redundant upstream model calls, reduce response latency from ~1000ms+ to <50ms, and lower cloud inference costs by sitting a dual-layer caching subsystem before routing:
1. **Exact Cache**: Deterministic SHA-256 hash of `(model, messages)` $\rightarrow$ sub-5ms Redis lookup.
2. **Semantic Cache**: Local `sentence-transformers` (`all-MiniLM-L6-v2`) embeddings with cosine similarity search ($\ge 0.92$) $\rightarrow$ ~15ms lookup.
3. **Fault Tolerance**: Automatic exception shielding so Redis outages or embedder issues degrade seamlessly to upstream providers without failing user requests.

### What was built

| Area | File | What it does |
|------|------|--------------|
| Cache Abstractions | `gateway/app/cache/base.py` | `Embedder` protocol, `SentenceTransformerEmbedder` (CPU), `FakeEmbedder` (mock for tests), `CacheHitResult`. |
| Exact Cache | `gateway/app/cache/exact.py` | `ExactCache` with SHA-256 hash over normalized messages/model, fast Redis `GET`/`SETEX`. |
| Semantic Cache | `gateway/app/cache/semantic.py` | `SemanticCache` generating 384-dim normalized vectors, maintaining Redis entry keys, computing cosine similarity ($\ge 0.92$). |
| Cache Manager | `gateway/app/cache/manager.py` | `CacheManager` coordinating exact $\rightarrow$ semantic lookups, writes to both caches, and catches Redis errors gracefully. |
| Lifespan & Wiring | `gateway/app/main.py` | Lifespan warms up embedder, initializes `CacheManager`, attaches to `app.state.cache_manager`. |
| Chat Endpoint | `gateway/app/api/routes/chat.py` | Checks cache before routing; logs `cache_hit`, `cache_type`, and `similarity`; populates cache on completion. |
| Config | `gateway/app/config.py` | Cache parameters: `enable_cache`, `exact_cache_ttl_seconds`, `semantic_cache_ttl_seconds`, `semantic_cache_threshold`, `semantic_cache_model_name`. |
| Dependencies | `gateway/requirements.txt` | Added `sentence-transformers` and `numpy`. |
| Unit Tests | `gateway/tests/unit/test_cache.py` | 6 unit tests covering exact hit/miss, semantic similarity hit/miss, exact priority, and Redis exception shielding. |

### How it was verified

- **Unit tests (18/18 passed)**:
  - Exact Cache: Hash consistency, cache hit returns cached response, cache miss on different model or query.
  - Semantic Cache: Cosine similarity $\ge 0.92$ returns semantic hit, low similarity ($<0.92$) returns miss.
  - Cache Manager: Exact cache takes priority (short-circuits before embedding), semantic fallback works when exact misses, and Redis connection failures are shielded gracefully.
  - All 12 Phase 2 routing unit tests continue to pass cleanly.

### Live verification of the semantic layer (added during Phase 4 testing)

Phase 3 was originally verified with a fake embedder only. The app image was
then two months stale (no `sentence-transformers`/`numpy`, so the semantic cache
silently degraded to exact-only). After `docker compose build app` the real
`all-MiniLM-L6-v2` embedder loaded and was exercised through `/v1/chat` with
`semantic_cache_threshold=0.92`, after caching "What is the capital of France?":

| Prompt | Cosine similarity | Result |
|--------|-------------------|--------|
| "What is France's capital?" | 0.984 | Semantic hit, 8.5 ms (the Ollama call took 2.5 s) |
| "Which city is the capital of France?" | 0.942 | Semantic hit, 7.2 ms |
| "Tell me the capital city of France." | 0.918 | Miss — just under the threshold (correct) |
| "How do I boil an egg?" | 0.127 | Miss |
| Same prompt repeated | — | Exact hit, 0.12 ms |

The 0.918 near-miss shows how sensitive the cutoff is: lower it to catch more
paraphrases, at the cost of a higher risk of serving a wrong answer. Redis held
the written semantic entries and no `semantic_cache_error` warnings were logged.

Notes:
- The rebuilt image is ~9.7 GB (was 376 MB) because `torch` is pulled in. All of it lives in Docker; `docker compose down --rmi local` reclaims it.
- **Open issue:** `SemanticCache.get()` accepts a `model` argument but never uses it, so a request naming one model can be served a cached answer generated by another. The exact cache keys on the model; the semantic layer does not.

### Out of scope for Phase 3 (later phases)

- No rate limiting / quotas (Phase 4)
- No streaming endpoint (Phase 5)
- No Prometheus metrics endpoint (Phase 6)
- No DB log persistence / Celery cost attribution (Phase 7)

---


## Phase 2 — Routing and Fallback

**Status:** Complete and verified — routing unit tests pass and the stack was
exercised end-to-end via `docker compose`.

### Goal

Sit a routing layer between `/v1/chat` and multiple backends: classify each
query, pick a provider on cost grounds (cheap/simple → local Ollama,
complex → cloud), and fall through a chain on failure. Add Anthropic and OpenAI
providers behind the same `LLMProvider` interface.

Decisions (agreed with the user): implement **both** Anthropic + OpenAI; models
**`claude-sonnet-5`** and **`gpt-4o`**; **cost-first** routing with fallback
chain Ollama → Anthropic → OpenAI. All providers use httpx (not vendor SDKs) so
they stay uniform behind the interface. Streaming stays out (Phase 5).

### What was built

| Area | File | What it does |
|------|------|--------------|
| Anthropic provider | `gateway/app/providers/anthropic.py` | httpx call to `POST /v1/messages`; system prompt lifted to top-level `system`; maps text + usage to `LLMResponse`. |
| OpenAI provider | `gateway/app/providers/openai.py` | httpx call to `POST /chat/completions`; maps `choices[0].message.content` + usage. |
| Classifier | `gateway/app/routing/classifier.py` | `ComplexityClassifier.classify()` → `"simple"`/`"complex"` from user-message length + keyword signals (threshold configurable). |
| Cost strategy | `gateway/app/routing/strategies.py` | `CostStrategy.select(complexity)` → ordered provider chain (chains from config). |
| Fallback chain | `gateway/app/routing/strategies.py` | `FallbackChain.execute()` — tries each `(provider, model)`, falls through on `ProviderError`, raises `AllProvidersFailedError` if all fail. |
| Router | `gateway/app/routing/router.py` | Named model → owning provider first; else classify + strategy. Filters to registered providers, then runs the chain. |
| Base changes | `gateway/app/providers/base.py` | Added `ProviderError` (stable `reason` code), `provider` field on `LLMResponse`, `name` on providers. |
| Ollama change | `gateway/app/providers/ollama.py` | Now raises `ProviderError` so the chain can route around it. |
| Wiring | `gateway/app/main.py`, `gateway/app/api/routes/chat.py` | Lifespan builds the provider registry (cloud only when keyed) + `Router`; `/v1/chat` routes through it, `model` now optional, log line carries routing metadata. |
| Config | `gateway/app/config.py` | Cloud keys/models/base URLs, `cloud_max_tokens`, classifier threshold — env-only. |
| Tests | `gateway/tests/unit/test_routing.py` | 12 unit tests for classifier / strategy / fallback / router — no LLM calls. |

### How to run

Cloud keys are optional (env-only); leave them blank to run Ollama-only:
```bash
# optional: export ANTHROPIC_API_KEY / OPENAI_API_KEY before bringing it up
docker compose up --build
```

Routing unit tests:
```bash
cd gateway && pip install -r requirements-dev.txt && pytest   # 12 passed
```

### How it was verified

- **Unit tests** — 12/12 pass covering classifier (simple/complex/keyword),
  `CostStrategy` selection, `FallbackChain` (first-success / fall-through /
  all-fail), and `Router` (simple→Ollama, complex→Anthropic, explicit-model,
  skip-unavailable, fall-back-on-error). No network.
- **Startup** — `providers_ready` logged `["ollama"]` with no cloud keys set.
- **Simple query** — classified `simple`, served by Ollama; log line carried
  `classification`, `provider`, `providers_attempted`, `fallback: false`.
- **Complex query** — classified `complex`; with no cloud keys the chain
  (`anthropic → openai → ollama`) filtered to Ollama and it served — graceful
  degradation confirmed.
- **Outage** — stopped Ollama; with nothing left in the chain the endpoint
  returned **HTTP 503** `all_providers_unavailable`.

### Not yet verified against a real backend

A live cloud call (Anthropic/OpenAI) needs a real API key in `.env`. The wire
formats are unit-tested and import-clean, but no real `claude-sonnet-5` /
`gpt-4o` request has been made yet.

### Out of scope for Phase 2 (later phases)

- No caching — `cache_hit` still always `false` (Phase 3)
- No rate limiting / quotas (Phase 4)
- No streaming endpoint (Phase 5)
- No DB writes — request logs still stdout-only, not persisted to PostgreSQL
- No Prometheus metrics (Phase 6)

Full detail: `docs/detailed-architecture.md` → Phase 2.

---

## Phase 1 — Foundation

**Status:** Complete and verified end-to-end via `docker compose`.

### Goal

A runnable FastAPI gateway that accepts a chat request, forwards it to a local
Ollama model, and returns a structured response — with JSON request logging and
a full local dev stack. No routing, caching, auth, or DB writes yet (those are
later phases).

### What was built

| Area | File | What it does |
|------|------|--------------|
| App entrypoint | `gateway/app/main.py` | FastAPI app with a `lifespan` that initializes the DB pool, Redis client, OTel tracer, and Ollama provider on startup and tears them down on shutdown. HTTP middleware binds a `trace_id` per request (from `X-Trace-ID` header or generated). |
| Config | `gateway/app/config.py` | `pydantic-settings` — every value comes from env vars, cached as a singleton. No secrets in code. |
| Provider interface | `gateway/app/providers/base.py` | Abstract `LLMProvider` plus `Message` / `LLMResponse` dataclasses, so backends are swappable. |
| Ollama provider | `gateway/app/providers/ollama.py` | Calls Ollama `POST /api/chat` over httpx; maps a missing model to a clear error. |
| Chat endpoint | `gateway/app/api/routes/chat.py` | `POST /v1/chat` — takes `{model, messages, user_id}`, returns `{response, model_used, latency_ms, tokens_in, tokens_out}`. Logs a structured completion line. |
| Health | `gateway/app/api/routes/health.py` | `GET /health` (liveness) and `GET /ready` (checks Redis). |
| Logging | `gateway/app/observability/logging.py` | structlog → JSON to stdout. |
| Tracing | `gateway/app/observability/tracing.py` | OTel `TracerProvider`, optional OTLP export. |
| DB pool | `gateway/app/db/session.py` | Async SQLAlchemy engine + session factory (pool initialized; no writes yet). |
| Local stack | `docker-compose.yml` | `app` + `postgres` + `redis` + `ollama` + `ollama_init` (pulls `llama3.2` once into a volume). |
| Container | `gateway/Dockerfile` | Python 3.12 slim image running uvicorn. |

### How to run

```bash
docker compose up --build
```

Startup order is enforced by healthchecks and `depends_on`:
postgres + redis healthy → ollama healthy → `ollama_init` pulls `llama3.2` and
exits → app starts.

### How it was tested

All checks passed against the running stack:

1. **Lifespan logs** — app emitted, in order:
   `starting` → `db_pool_ready` → `redis_ready` → `providers_ready` →
   `Application startup complete`.

2. **Health / readiness**
   ```bash
   curl -s http://localhost:8000/health   # {"status":"ok"}
   curl -s http://localhost:8000/ready    # {"status":"ready"}
   ```

3. **Real inference against local Ollama**
   ```bash
   curl -s -X POST http://localhost:8000/v1/chat \
     -H "Content-Type: application/json" \
     -d '{"model":"llama3.2","messages":[{"role":"user","content":"What is 2+2? One word."}],"user_id":"user-123"}'
   ```
   Returned:
   ```json
   {"response":"4.","model_used":"llama3.2","latency_ms":1604.2,"tokens_in":35,"tokens_out":3}
   ```

4. **Structured log line** — each request produces a JSON log containing
   `trace_id`, `user_id`, `model`, `tokens_in`, `tokens_out`, `latency_ms`,
   `cache_hit`, and `provider`.

A more detailed run/validate guide also lives in
`docs/detailed-architecture.md`.

### Issue found and fixed during testing

On first `docker compose up`, the **app container never started**. Root cause
was a broken dependency chain:

```
ollama (unhealthy) → ollama_init (never ran) → app (never started)
```

The ollama healthcheck used `curl`, but the `ollama/ollama` image ships no
`curl` (or `wget`), so every probe failed with `curl: not found` and ollama
stayed permanently unhealthy. Since `ollama_init` waits on ollama being
healthy and `app` waits on `ollama_init` completing, both stayed in `Created`.

**Fix** (commit `c9874ca`): switched the healthcheck to the bundled CLI, which
exists in the image and exercises the API server:

```yaml
healthcheck:
  test: ["CMD", "ollama", "list"]
```

After the fix, ollama went healthy, `ollama_init` exited 0, the app started,
and all the tests above passed.

### Out of scope for Phase 1 (later phases)

- No DB writes — the pool is initialized but nothing is persisted yet
- No caching — `cache_hit` is always `false`
- No routing, fallback, auth, rate limiting, or streaming
- No Prometheus metrics endpoint
