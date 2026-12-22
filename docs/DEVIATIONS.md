# As-Built vs Master Plan: Deviation Report

Status: **Draft for review**. Written 2026-12-19 against commit `c3bc194`.

The MVP was built before Phase 0 documents existed. This report compares the code to the master
prompt and to the Phase 0 design in [ENGINEERING_PLAN.md](ENGINEERING_PLAN.md). Each item is
either a **process** gap, a **design deviation** that needs a decision, or a **defect / limitation**
to fix in a later phase.

## 1. Process deviations

| # | Master prompt rule | What happened | Resolution |
|---|---|---|---|
| P1 | Phase 0 (plan only) before any code | Code came first | These Phase 0 docs, written after the fact; MVP is treated as a reviewed spike |
| P2 | One phase at a time, each tested and reviewed | Parts of phases 1, 2, 3, 4, 5, 6, 8, 10 in one commit | Re-gate each phase against its acceptance criteria before starting Phase 7 |
| P3 | Maintain `docs/PROJECT_STATUS.md` | Did not exist | Created |
| P4 | Teach module by module, don't generate the whole app | Not done | Code walkthrough scheduled after Phase 0 review |
| P5 | Explain stack deviations | Not documented | Section 2 below |

## 2. Design deviations needing a decision

| # | Plan says | Code does | Recommendation |
|---|---|---|---|
| D1 | `GET /health`, `GET /ready` | ~~`/healthz`, `/readyz`~~ | **Resolved 2026-12-22:** `/health` and `/ready` canonical, `z` aliases kept |
| D2 | LiteLLM SDK and/or official provider SDKs | Raw `httpx` adapters | Keep `httpx` for OpenAI + Gemini (see ENGINEERING_PLAN §D4); add an optional LiteLLM adapter later for long-tail providers |
| D3 | Tenacity or custom retry | Custom bounded retry (`providers/base.py`) | Allowed by plan; keep custom, it encodes our uncertain-outcome rules |
| D4 | Fail closed when security policies can't be verified | ~~Limiter fails open~~ | **Resolved 2026-12-22:** `MC_RATELIMIT_FAIL_MODE=open|closed`, default `closed` (503 `policy_unavailable`). Budgets always fail closed |
| D5 | Model catalogue, aliases, routing policies in PostgreSQL | Static `config/models.yaml` | Keep YAML until Phase 6; then move to DB tables with an in-memory cache |
| D6 | Stack table doesn't list structlog | `structlog` used for JSON logs | Keep: small, well-known, fits OpenTelemetry later |
| D7 | Docker Compose for local dev | This Mac has no Docker; local runs use Homebrew Postgres 16 + Redis | Keep Compose for CI/other machines; document the brew path as primary local setup |

## 3. Defects and limitations found in review

Severity: **High** = violates a master-prompt rule or can cost money; **Medium** = correctness or
operability; **Low** = polish.

| # | Sev | Finding | Where | Planned fix (phase) |
|---|---|---|---|---|
| F1 | High | Retries `500/502/504` and `httpx.RemoteProtocolError`. In these cases the provider may already have processed (and billed) the request. The comment "errors raised before the upstream has seen the request" is wrong for `RemoteProtocolError` | `providers/base.py:17-19` | Phase 8: retry only definite-not-processed outcomes; classify others as *uncertain* (see ENGINEERING_PLAN §11) |
| F2 | High | ~~No budgets~~ Built in Phase 7; budgets are now mandatory (migration 0003, default `MC_DEFAULT_MONTHLY_BUDGET_USD`=10). **Remaining:** a changed limit reaches the gateway after up to 60 s (auth cache) | `budget/`, `chat.py` | Done |
| F3 | Medium | ~~Rate limiter fails open~~ Resolved with D4 | `ratelimit/redis_limiter.py` | Phase 6 |
| F4 | Medium | Only RPM; no TPM, no concurrency cap. Fixed window allows up to 2× burst at a window boundary | `ratelimit/redis_limiter.py` | Phase 6 (sliding window / GCRA, TPM, concurrency leases) |
| F5 | Medium | No total request deadline. `read=120s` is per read, so a stream that trickles bytes can run forever | `main.py:56-61` | Phase 8: total deadline + time-to-first-token deadline |
| F6 | Medium | If Postgres is down during auth, the client gets `500 server_error` instead of `503` (it does fail closed, but with the wrong status) | `auth/api_keys.py:65-76` | Phase 5 |
| F7 | Medium | Usage writes are fire-and-forget tasks: unbounded, one INSERT per request, lost on crash | `usage/recorder.py` | Phase 7 (needed for reconciliation), batching in Phase 10 |
| F8 | Medium | `usage_records` has no FK to tenants, no cost column, no attempt/outcome fields | `db/models.py:53` | Phase 4 re-gate (migration 0002) |
| F9 | Medium | Revoked keys keep working for up to `auth_cache_ttl_s` (60 s); no revoke tooling calls `invalidate` | `auth/api_keys.py:43-47` | Phase 5: revoke script/API that invalidates the cache |
| F10 | Medium | Real OpenAI / Gemini calls never verified (mocks only). Model IDs in `config/models.yaml` should be checked against current provider model lists | `config/models.yaml` | Phase 2/3 re-gate, with user-approved paid smoke test |
| F11 | Low | Gemini silently ignores some OpenAI params (`seed`, `presence_penalty`, `frequency_penalty`, …). Only `tools`, `tool_choice`, `functions`, `function_call`, `logprobs` are rejected | `providers/gemini.py:26` | Phase 3 re-gate: document or reject |
| F12 | Low | Upstream 429 retries ignore the provider's `Retry-After` | `providers/base.py:86-92` | Phase 8 |
| F13 | Low | `/v1/models` is not filtered per tenant (no permission model yet) | `api/v1/models.py` | Phase 6 |
| F14 | Low | CI does not build the Docker image; the image is unverified | `.github/workflows/ci.yml` | Phase 10 |
| F15 | Low | Upstream error messages are forwarded to clients verbatim (may expose provider details) | `providers/base.py:102-137` | Phase 8: keep message for 400s, generic text otherwise |

## 4. What the MVP already does well (keep)

- Clean module split; provider code is separate from the gateway core.
- API keys: 256-bit random, stored as SHA-256 hashes, raw key shown once.
- Streaming: the first chunk is pulled before the HTTP response starts, so pre-output failures
  still become proper HTTP errors; retries never happen after a byte reaches the client.
- Read timeouts are not retried.
- Upstream 401/403 become `502` (never blamed on the client).
- Pure-ASGI request-ID middleware (does not buffer streams).
- 37 tests, all with mocked providers; ruff + mypy `--strict` clean.

## 5. Phase 7 behavior to review (budgets)

Choices made while building Phase 7 that go beyond or differ from DATABASE §5:

- **Budgets are mandatory** (changed 2026-12-22 after review). `tenants.monthly_budget_micros` is
  NOT NULL; migration 0003 gave existing tenants $10. New tenants get
  `MC_DEFAULT_MONTHLY_BUDGET_USD` (default 10) unless `create_api_key.py --budget-usd` says otherwise;
  `set_budget.py` changes it. There is no unlimited option.
- **Cost rounds up** (`ceil`), not `//` as DATABASE §1 says, so rounding never undercharges.
- **Failure accounting.** Failed before any output → hold released, nothing charged. Success or
  mid-stream failure/disconnect → charged actual usage, or the full reservation estimate (flagged
  `cost_is_estimate`) if the provider reported none. Uncertain upstream outcomes (F1: a 5xx the
  provider may have billed) are still released until Phase 8 classifies them.
- **Crash between reserve and settle:** the sweeper returns the hold after
  `MC_BUDGET_RESERVATION_TTL_S` (360 s) and the spend is **not** recorded (undercharge).
- **Reservation TTL vs. streams:** no total deadline yet (F5), so a stream longer than the TTL gets
  its hold swept; settle still charges the actual cost afterwards, but the budget was briefly
  under-reserved.
- **Prices in `config/models.yaml` are unverified** (from memory); check before trusting costs.
- Every request has `max_tokens` injected/lowered to the model cap.
- Mid-month limit change: `set_budget.py` updates the current row; otherwise the row keeps the
  limit it was created with.
