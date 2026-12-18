"""Provider interface and shared upstream HTTP helpers (retries, error mapping, SSE)."""

import asyncio
import random
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import structlog

from modelcircuit.errors import GatewayError
from modelcircuit.schemas.openai import ChatCompletionRequest

log = structlog.get_logger(__name__)

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# Errors raised before the upstream has seen the request, so a retry cannot double-bill.
RETRYABLE_EXCEPTIONS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError)


class Provider(Protocol):
    name: str

    async def chat(self, req: ChatCompletionRequest, upstream_model: str) -> dict[str, Any]:
        """Returns an OpenAI-format chat.completion dict."""
        ...

    def stream_chat(
        self, req: ChatCompletionRequest, upstream_model: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Yields OpenAI-format chat.completion.chunk dicts.

        The final chunk carries `usage` with empty `choices`. Errors before the first chunk
        raise GatewayError from the first `__anext__`, so callers can still return an HTTP error.
        """
        ...


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2
    base_delay_s: float = 0.25

    def delay(self, attempt: int) -> float:
        return self.base_delay_s * (2.0**attempt) * random.uniform(0.5, 1.5)


async def send_with_retry(
    client: httpx.AsyncClient,
    build_request: Callable[[], httpx.Request],
    *,
    provider: str,
    policy: RetryPolicy,
    stream: bool,
) -> httpx.Response:
    """Sends a request, retrying connect failures and retryable statuses.

    Only the send is retried, before any response body reaches the client.
    """
    attempt = 0
    while True:
        try:
            resp = await client.send(build_request(), stream=stream)
        except RETRYABLE_EXCEPTIONS as exc:
            if attempt >= policy.max_retries:
                raise GatewayError(
                    502,
                    f"{provider}: upstream connection failed",
                    "upstream_error",
                    "upstream_unavailable",
                ) from exc
            log.warning(
                "upstream_retry", provider=provider, attempt=attempt + 1, reason=type(exc).__name__
            )
        except httpx.TimeoutException as exc:
            raise upstream_timeout(provider) from exc
        except httpx.HTTPError as exc:
            raise GatewayError(
                502,
                f"{provider}: upstream request failed",
                "upstream_error",
                "upstream_unavailable",
            ) from exc
        else:
            if resp.status_code not in RETRYABLE_STATUS or attempt >= policy.max_retries:
                return resp
            await resp.aclose()
            log.warning(
                "upstream_retry", provider=provider, attempt=attempt + 1, reason=resp.status_code
            )
        await asyncio.sleep(policy.delay(attempt))
        attempt += 1


def upstream_timeout(provider: str) -> GatewayError:
    return GatewayError(
        504, f"{provider}: upstream timed out", "upstream_error", "upstream_timeout"
    )


async def upstream_error(resp: httpx.Response, provider: str) -> GatewayError:
    """Maps a non-2xx upstream response to a client-facing GatewayError."""
    await resp.aread()
    message: str
    try:
        err = resp.json().get("error", {})
        message = err.get("message", "") if isinstance(err, dict) else str(err)
    except ValueError:
        message = resp.text[:500]
    status = resp.status_code
    log.warning("upstream_error", provider=provider, status=status, message=message[:500])

    if status in (400, 413, 422):
        return GatewayError(
            400, f"{provider}: {message}", "invalid_request_error", "upstream_bad_request"
        )
    if status in (401, 403):
        # The gateway's own provider credentials failed; never present that as the client's fault.
        return GatewayError(
            502,
            f"{provider}: upstream authentication failed",
            "upstream_error",
            "upstream_auth_failed",
        )
    if status == 429:
        return GatewayError(
            429,
            f"{provider}: upstream rate limit exceeded",
            "rate_limit_error",
            "upstream_rate_limited",
        )
    if status == 404:
        return GatewayError(502, f"{provider}: {message}", "upstream_error", "upstream_not_found")
    return GatewayError(
        502, f"{provider}: upstream returned {status}", "upstream_error", "upstream_unavailable"
    )


async def iter_sse_data(resp: httpx.Response, provider: str) -> AsyncIterator[str]:
    """Yields the payload of each `data:` line of a server-sent event stream."""
    try:
        async for line in resp.aiter_lines():
            if line.startswith("data:"):
                yield line[5:].strip()
    except httpx.TimeoutException as exc:
        raise upstream_timeout(provider) from exc
    except httpx.HTTPError as exc:
        raise GatewayError(
            502,
            f"{provider}: upstream stream interrupted",
            "upstream_error",
            "upstream_stream_error",
        ) from exc
