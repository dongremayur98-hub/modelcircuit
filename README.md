# ModelCircuit

A multi-provider LLM gateway. One OpenAI-compatible API in front of OpenAI and Google Gemini, with
per-tenant API keys, model routing, rate limits, retries, streaming and usage tracking.

## Features (MVP)

- `POST /v1/chat/completions`: OpenAI wire format, streaming (SSE) and non-streaming.
- `GET /v1/models`: models from `config/models.yaml` whose provider is configured.
- `GET /health` (liveness) and `GET /ready` (Postgres and Redis reachable); `/healthz` and `/readyz` are aliases.
- **Auth**: `Authorization: Bearer mc_...`. Keys are stored as SHA-256 hashes; lookups are cached
  in Redis.
- **Routing**: the `model` field maps to a provider and upstream model via `config/models.yaml`.
- **Gemini translation**: OpenAI messages, parameters and stream chunks are translated to and from
  `generateContent` / `streamGenerateContent`.
- **Retries**: connect errors, 408, 429 and 5xx are retried with jittered exponential backoff,
  only before any byte reaches the client.
- **Rate limits**: per-tenant requests per minute (Redis fixed window). Over the limit returns 429
  with `Retry-After`. Fails open if Redis is down.
- **Usage**: tokens, latency, status and provider per request go to `usage_records`, written in
  the background.
- Structured JSON logs carrying a request ID, echoed back as `X-Request-ID`.

## Quick start

```bash
cp .env.example .env          # add MC_OPENAI_API_KEY and/or MC_GEMINI_API_KEY
docker compose up -d --build
docker compose exec app alembic upgrade head
docker compose exec app python scripts/create_api_key.py my-team --rpm 120
```

Then:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $MC_KEY" -H "Content-Type: application/json" \
  -d '{"model": "gemini-2.0-flash", "messages": [{"role": "user", "content": "Hello"}], "stream": true}'
```

Or with the official SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="mc_...")
print(
    client.chat.completions.create(
        model="gpt-4o-mini", messages=[{"role": "user", "content": "Hello"}]
    )
    .choices[0]
    .message.content
)
```

## Local development

```bash
uv sync
docker compose up -d postgres redis
uv run alembic upgrade head
uv run uvicorn --factory modelcircuit.main:create_app --reload
```

Checks (the same as CI):

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest
```

Tests run against SQLite, fakeredis and respx-mocked upstreams; no external services needed.

## Configuration

All settings are environment variables with the `MC_` prefix; see
[`src/modelcircuit/config.py`](src/modelcircuit/config.py). Models are configured in
[`config/models.yaml`](config/models.yaml):

```yaml
models:
  gemini-2.0-flash:          # what clients send as "model"
    provider: gemini         # openai | gemini
    upstream_model: gemini-2.0-flash
```

## Layout

```
src/modelcircuit/
  main.py              app factory and lifespan (HTTP client, DB, Redis)
  api/                 HTTP routes (chat, models, health)
  auth/                API keys -> tenant
  routing/             model alias -> provider + upstream model
  providers/           OpenAI passthrough, Gemini translation, retries
  ratelimit/           per-tenant RPM limiter
  usage/               background usage recording
  db/                  SQLAlchemy models and engine
alembic/               migrations
scripts/               operational scripts (create tenant + key)
tests/
```

## Roadmap

Tenant budgets and cost tables, cross-provider fallback chains, concurrency caps,
Prometheus/OpenTelemetry metrics, embeddings, an admin API, and a load-test harness to validate
the 10M requests/day target (~116 req/s average, more at peak).
