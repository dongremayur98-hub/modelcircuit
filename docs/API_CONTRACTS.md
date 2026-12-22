# API Contracts

Status: **Draft for review**. Each item is marked **[built]** (exists in `c3bc194`) or
**[planned]** (with its phase).

## 1. Conventions

- **Base URL:** `http://<host>:8000`. Public LLM endpoints live under `/v1` so OpenAI SDKs work
  with `base_url="http://<host>:8000/v1"`.
- **Content type:** `application/json` for requests and non-streamed responses;
  `text/event-stream` for streamed responses.
- **Authentication:** `Authorization: Bearer mc_<43 url-safe chars>` on every `/v1/*` endpoint.
  Health endpoints are unauthenticated.
- **Error format:** always OpenAI-shaped:

  ```json
  {"error": {"message": "…", "type": "invalid_request_error", "param": null, "code": "model_not_found"}}
  ```

### Common headers

| Header | Dir | Required | Meaning | Status |
|---|---|---|---|---|
| `Authorization` | req | yes (`/v1/*`) | `Bearer mc_…` gateway key (never a provider key) | built |
| `X-Request-ID` | req | no | Client correlation ID, `^[A-Za-z0-9._-]{1,128}$`; invalid values are replaced | built |
| `X-Request-ID` | resp | always | The request ID used in logs and `usage_records` | built |
| `Retry-After` | resp | on 429 | Seconds until the limit resets | built |
| `x-ratelimit-limit-requests`, `x-ratelimit-remaining-requests`, `x-ratelimit-reset-requests` | resp | `/v1/chat/completions` | OpenAI-style limit headers | planned (6) |
| `x-ratelimit-limit-tokens`, `x-ratelimit-remaining-tokens` | resp | same | TPM headers | planned (6) |
| `X-ModelCircuit-Provider` | resp | `/v1/chat/completions` | Provider that served the request (useful when fallback happens) | planned (8) |
| `Idempotency-Key` | req | no | Replays a stored non-streamed response for 24 h | postponed |

## 2. Error codes

| HTTP | `type` | `code` | When | Status |
|---|---|---|---|---|
| 400 | `invalid_request_error` | `null` | Body fails validation (message is `"<field>: <reason>"`) | built |
| 400 | `invalid_request_error` | `upstream_bad_request` | Provider rejected the request (400/413/422) | built |
| 400 | `invalid_request_error` | `unsupported_for_provider` | Feature not supported by the routed provider (e.g. tools on Gemini) | built |
| 401 | `invalid_request_error` | `invalid_api_key` | Missing, malformed, unknown, revoked key or inactive tenant | built |
| 402 | `insufficient_quota` | `budget_exceeded` | Tenant budget cannot cover the reservation. 402 rather than OpenAI's 429, so SDKs don't auto-retry it (documented difference) | built (7) |
| 403 | `permission_error` | `model_not_permitted` | Tenant isn't allowed to use this model alias | planned (6) |
| 404 | `invalid_request_error` | `model_not_found` | Unknown model alias | built |
| 413 | `invalid_request_error` | `request_too_large` | Body over the configured size limit | planned (6) |
| 429 | `rate_limit_error` | `rate_limit_exceeded` | Tenant RPM exceeded | built |
| 429 | `rate_limit_error` | `tokens_per_minute_exceeded` | Tenant TPM exceeded | planned (6) |
| 429 | `rate_limit_error` | `concurrency_limit_exceeded` | Too many in-flight requests | planned (6) |
| 429 | `rate_limit_error` | `upstream_rate_limited` | Provider returned 429 after retries | built |
| 500 | `server_error` | `null` | Unhandled gateway bug | built |
| 502 | `upstream_error` | `upstream_unavailable` | Connection failed / 5xx after retries | built |
| 502 | `upstream_error` | `upstream_auth_failed` | Gateway's provider credentials rejected | built |
| 502 | `upstream_error` | `upstream_not_found` | Provider says the upstream model doesn't exist | built |
| 502 | `upstream_error` | `upstream_stream_error` | Stream broke or sent invalid data | built |
| 503 | `server_error` | `provider_not_configured` | No credentials configured for the routed provider | built |
| 503 | `server_error` | `policy_unavailable` | Auth/budget/limit store unreachable → fail closed | built for budgets (7); auth/limits planned (5–6) |
| 503 | `upstream_error` | `circuit_open` | All candidate providers have open circuit breakers | planned (8) |
| 504 | `upstream_error` | `upstream_timeout` | Provider timed out | built |

`499 client_disconnected` is never sent; it is only recorded in `usage_records` when a client
drops a stream.

## 3. `POST /v1/chat/completions` [built]

**Auth:** required. **Purpose:** OpenAI-compatible chat completion, streamed or not.

### Request body

| Field | Type | Req | Rules | Notes |
|---|---|---|---|---|
| `model` | string | yes | length ≥ 1; must be a known alias | Gateway alias, not necessarily the upstream ID |
| `messages` | array | yes | ≥ 1 item | Each: `role` ∈ `system, developer, user, assistant, tool`; `content` string \| array of parts \| null; `name` optional |
| `stream` | bool | no | default `false` | |
| `stream_options.include_usage` | bool | no | default `false` | When true, a final chunk with `usage` and empty `choices` is sent |
| `temperature` | number | no | 0–2 | |
| `top_p` | number | no | 0–1 | |
| `max_tokens` | int | no | ≥ 1 | |
| `max_completion_tokens` | int | no | ≥ 1 | Wins over `max_tokens` for Gemini |
| `stop` | string \| string[] | no | | |
| `n` | int | no | must be 1 | Multiple choices not supported (documented difference) |
| `user` | string | no | | Forwarded to OpenAI |
| *any other field* | any | no | | Passed through to OpenAI untouched; for Gemini see compatibility notes |

**Built (7), budgeted tenants only:** if neither `max_tokens` nor `max_completion_tokens` is sent, the gateway sets
`max_tokens` to the model's configured cap so the budget reservation has an upper bound.

### Example: non-streamed

```http
POST /v1/chat/completions
Authorization: Bearer mc_xxx
Content-Type: application/json

{"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 50}
```

```http
200 OK
X-Request-ID: 6f1c…

{
  "id": "chatcmpl-…", "object": "chat.completion", "created": 1766100000, "model": "gpt-4o-mini",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}
}
```

For OpenAI the upstream body is returned as is (only `model` in the request is rewritten). For
Gemini the response is built by the gateway; `model` is the alias the client sent.

### Streaming behaviour

- The gateway waits for the **first upstream chunk** before sending `200`. Any failure before
  that (auth, 5xx after retries, timeout) is returned as a normal JSON error with the right status.
- After `200`: each event is `data: <chat.completion.chunk JSON>\n\n`; the stream ends with
  `data: [DONE]\n\n`.
- A failure **after** the first byte is sent as one `data: {"error": {…}}\n\n` event, then the
  stream closes **without** `[DONE]`. No retry happens after the first byte.
- Usage is always requested from the provider (for accounting) and stripped unless the client
  set `stream_options.include_usage`.
- Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`,
  `X-Accel-Buffering: no`.

### Timeout behaviour

| Timeout | Current | Planned |
|---|---|---|
| Connect | 5 s (`MC_UPSTREAM_CONNECT_TIMEOUT_S`), retried | same |
| Read (between bytes) | 120 s (`MC_UPSTREAM_READ_TIMEOUT_S`), **not** retried → 504 | same |
| Write / pool | 10 s / 5 s | same |
| Time to first token | none | per model, default 60 s (8) |
| Total request deadline | none (F5) | per model, default 300 s (8) |

### OpenAI compatibility notes

| Area | Behaviour |
|---|---|
| `n > 1` | Rejected (400) |
| Gemini + `tools`, `tool_choice`, `functions`, `function_call`, `logprobs`, tool messages, non-text content parts | Rejected with `unsupported_for_provider` |
| Gemini + `response_format: {"type":"json_object"}` | Mapped to `responseMimeType: application/json` |
| Gemini + `seed`, `presence_penalty`, `frequency_penalty`, others | Currently ignored silently (F11); plan is to reject |
| Gemini `system`/`developer` messages | Merged into `systemInstruction` |
| Gemini consecutive same-role messages | Merged into one turn |
| Gemini `finish_reason` | `STOP→stop`, `MAX_TOKENS→length`, safety reasons → `content_filter` |
| Budget errors | 402, not 429 (planned) |

## 4. `GET /v1/models` [built]

**Auth:** required. Returns aliases whose provider has credentials configured.
**Planned (6):** filtered by `tenant_model_permissions`.

```json
{"object": "list", "data": [{"id": "gpt-4o-mini", "object": "model", "created": 0, "owned_by": "openai"}]}
```

Errors: 401.

## 5. `GET /health` and `GET /ready`

Served as `/health` and `/ready`; `/healthz` and `/readyz` are aliases (D1). No auth. Not under `/v1`.

| Endpoint | Meaning | 200 body | Failure |
|---|---|---|---|
| `/health` | Process is alive. Never touches dependencies | `{"status":"ok"}` | — |
| `/ready` | Postgres and Redis reachable; safe to receive traffic | `{"status":"ok","checks":{"database":"ok","redis":"ok"}}` | `503` with `"unavailable"` per failed check |

Readiness does **not** call LLM providers (a provider outage must not take every replica out of
the load balancer).

## 6. Internal interfaces

Design-level Python `Protocol`s. Built ones match the code; planned ones may change during their
phase.

### ProviderAdapter [built as `Provider`, `providers/base.py`]

```python
class ProviderAdapter(Protocol):
    name: str  # "openai", "gemini"

    async def chat(self, req: ChatCompletionRequest, upstream_model: str) -> dict[str, Any]:
        """Returns an OpenAI-format chat.completion dict. Raises GatewayError."""

    def stream_chat(
        self, req: ChatCompletionRequest, upstream_model: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Yields OpenAI chat.completion.chunk dicts; last chunk carries usage, empty choices.
        Errors before the first chunk are raised from the first __anext__."""

    # planned (8): raise GatewayError carrying an Outcome (definite_failure | uncertain)
```

### RoutingEngine [built as `ModelRouter`, minimal]

```python
@dataclass(frozen=True)
class Route:
    public_model: str
    provider: str
    upstream_model: str
    # planned (6): model_id, price, max_output_tokens


class RoutingEngine(Protocol):
    def resolve(self, alias: str) -> Route: ...  # built
    def candidates(self, alias: str, tenant_id: str) -> list[Route]:  # planned (6/8)
        """Ordered by priority, skipping disabled models and open circuits."""
```

### AuthenticationService [built as `ApiKeyAuthenticator`]

```python
@dataclass(frozen=True)
class AuthContext:
    tenant_id: str
    api_key_id: str
    rpm_limit: int
    # planned (6): tpm_limit, max_concurrency


class AuthenticationService(Protocol):
    async def authenticate(self, raw_key: str) -> AuthContext: ...  # 401 or 503 (fail closed)
    async def revoke(
        self, api_key_id: str
    ) -> None: ...  # planned (5): sets revoked_at + cache invalidation
```

### PolicyEngine [planned (6)]

```python
class PolicyEngine(Protocol):
    async def admit(self, auth: AuthContext, route: Route, est_tokens: int) -> Admission:
        """Checks model permission, RPM, TPM, concurrency. Raises 403/429/503."""

    async def release(self, admission: Admission, actual_tokens: int) -> None:
        """Frees the concurrency slot and corrects the TPM counter."""
```

### BudgetService [built (7), `budget/service.py`]

```python
class BudgetService(Protocol):
    async def reserve(self, tenant_id: str, request_id: str, est_micros: int) -> Reservation:
        """Atomically reserves; raises 402 if it would exceed the limit, 503 if unverifiable."""

    async def settle(self, reservation: Reservation, actual_micros: int) -> None:
        """Moves the reservation into spent; idempotent."""

    async def release(self, reservation: Reservation) -> None:
        """Returns the whole reservation (definite failure before any billing)."""
```

### UsageRecorder [built, minimal]

```python
class UsageRecorder(Protocol):
    def record_nowait(self, event: UsageEvent) -> None: ...  # built: one row per request
    async def drain(self) -> None: ...  # built: on shutdown

    # planned (7): one row per provider attempt, with cost and outcome; bounded queue
```
