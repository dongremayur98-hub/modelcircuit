    # CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

ModelCircuit: a multi-provider LLM gateway. One OpenAI-compatible API (`POST /v1/chat/completions`, `GET /v1/models`) in front of OpenAI and Google Gemini, with per-tenant API keys, model routing, Redis rate limits, retries, SSE streaming and usage tracking. Python 3.12, FastAPI, async SQLAlchemy + asyncpg, Redis, raw `httpx` (no provider SDKs).

## Commands

Uses `uv`. CI runs exactly this chain:

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

- Single test: `uv run pytest tests/test_retries.py::test_name -x` (pytest `asyncio_mode = "auto"`, so no per-test markers).
- Tests need no external services: SQLite (aiosqlite), `fakeredis`, and `respx`-mocked upstream hosts (see `tests/conftest.py`, `gw` fixture).
- mypy is `strict` with the pydantic plugin; ruff line length is 100.
- Run the app: `uv run uvicorn --factory modelcircuit.main:create_app --reload` (it's an app factory, so `--factory` is required).
- Migrations: `uv run alembic upgrade head`. Create a tenant + key: `uv run python scripts/create_api_key.py <name> --rpm 120`.
- Config is `MC_`-prefixed env vars (`src/modelcircuit/config.py`, template in `.env.example`).

Local environment: this Mac has no Docker. Use Homebrew `postgresql@16` and `redis` services (db/role `modelcircuit`, matching the default `MC_DATABASE_URL`) rather than `docker compose`. Don't ask for or handle real provider API keys in chat; the user puts them in `.env`.

## Architecture

Request flow for chat completions (`api/v1/chat.py`): `require_api_key` (auth) → `rate_limiter.check` → `ModelRouter.resolve` (model alias → provider + upstream model, from `config/models.yaml`) → `Provider.chat` / `Provider.stream_chat` → `UsageRecorder.record_nowait`.

Things that span several files:

- **App wiring**: `main.py:create_app` builds everything in the lifespan and hangs it on `app.state` (settings, providers, `model_router`, `authenticator`, `rate_limiter`, `recorder`, one shared `httpx.AsyncClient`). Routes read dependencies from `request.app.state`. `create_app` accepts `settings` and `redis_client` overrides, which is how tests inject fakes.
- **Providers** (`providers/`): `Provider` is a Protocol in `base.py`. A provider is only enabled if its API key is set; a route to a disabled provider returns 503. `OpenAIProvider` is passthrough; `GeminiProvider` translates OpenAI requests, responses and stream chunks to/from `generateContent`/`streamGenerateContent`, and rejects unsupported params (tools, logprobs, etc.). Adding a provider means a new class, an entry in `build_providers`, and adding its name to `KNOWN_PROVIDERS` in `routing/router.py`.
- **Streaming contract**: `stream_chat` yields OpenAI-format chunks; the final chunk has `usage` with empty `choices`. The chat route pulls the first chunk *before* returning the response, so upstream failures before any output still become proper HTTP errors. Retries (`send_with_retry` in `providers/base.py`) happen only before any byte reaches the client.
- **Errors**: everything client-facing is a `GatewayError` (`errors.py`) rendered in OpenAI error format; upstream non-2xx are mapped by `upstream_error`. Upstream 401/403 become 502, never the client's fault.
- **Usage recording** (`usage/recorder.py`): fire-and-forget background INSERTs into `usage_records`; the lifespan calls `recorder.drain()` on shutdown. Tests call `gw.drain_usage()` before asserting on rows.
- **Auth** (`auth/api_keys.py`): keys are `mc_...`, stored as SHA-256 hashes, lookups cached in Redis (`auth_cache_ttl_s`, so revocation lags up to 60s).
- **Rate limiting**: Redis fixed-window RPM per tenant; currently fails open if Redis is down.
- **Request ID**: `RequestContextMiddleware` (`logging.py`) sets a request ID in structlog context and echoes it as `X-Request-ID`.

## Docs

`docs/` holds the design/status material (untracked at time of writing): `PROJECT_STATUS.md`, `DEVIATIONS.md` (known defects and planned fixes by phase, e.g. retry safety on 500/502/504, no budgets, fail-open limiter), `API_CONTRACTS.md`, `DATABASE.md`. Check `DEVIATIONS.md` before changing retry, rate-limit or usage behavior, since those are known-incomplete areas with planned phases. The docs reference an `ENGINEERING_PLAN.md` that doesn't exist yet.
