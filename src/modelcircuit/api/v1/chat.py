"""POST /v1/chat/completions: OpenAI-compatible, streaming and non-streaming."""

import json
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from modelcircuit.api.deps import require_api_key
from modelcircuit.auth.api_keys import AuthContext
from modelcircuit.errors import GatewayError, error_body
from modelcircuit.logging import get_request_id
from modelcircuit.providers.base import Provider
from modelcircuit.schemas.openai import ChatCompletionRequest
from modelcircuit.usage.recorder import UsageEvent, UsageRecorder

router = APIRouter(tags=["chat"])
log = structlog.get_logger(__name__)


def _sse(payload: dict[str, Any] | str) -> str:
    data = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    return f"data: {data}\n\n"


@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    auth: Annotated[AuthContext, Depends(require_api_key)],
) -> JSONResponse | StreamingResponse:
    state = request.app.state
    await state.rate_limiter.check(auth.tenant_id, auth.rpm_limit)
    route = state.model_router.resolve(body.model)
    provider: Provider | None = state.providers.get(route.provider)
    if provider is None:
        raise GatewayError(
            503,
            f"Provider '{route.provider}' is not configured",
            "server_error",
            "provider_not_configured",
        )

    recorder: UsageRecorder = state.recorder
    event = UsageEvent(
        request_id=get_request_id(),
        tenant_id=auth.tenant_id,
        api_key_id=auth.api_key_id,
        model=route.public_model,
        provider=route.provider,
        upstream_model=route.upstream_model,
        stream=body.stream,
    )
    start = time.perf_counter()

    def finish(status: int, error_type: str | None = None) -> None:
        event.status_code = status
        event.error_type = error_type
        event.latency_ms = int((time.perf_counter() - start) * 1000)
        recorder.record_nowait(event)

    if not body.stream:
        try:
            data = await provider.chat(body, route.upstream_model)
        except GatewayError as exc:
            finish(exc.status_code, exc.code or exc.type)
            raise
        except Exception:
            finish(500, "internal_error")
            raise
        event.set_usage(data.get("usage"))
        finish(200)
        return JSONResponse(data)

    # Pull the first chunk before answering, so failures before any output
    # (bad credentials, upstream 5xx after retries) still become a proper HTTP error.
    chunks = provider.stream_chat(body, route.upstream_model)
    try:
        first: dict[str, Any] | None = await anext(chunks)
    except StopAsyncIteration:
        first = None
    except GatewayError as exc:
        finish(exc.status_code, exc.code or exc.type)
        raise
    except Exception:
        finish(500, "internal_error")
        raise

    return StreamingResponse(
        _stream(first, chunks, event, body.wants_stream_usage, finish),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _stream(
    first: dict[str, Any] | None,
    chunks: AsyncIterator[dict[str, Any]],
    event: UsageEvent,
    include_usage: bool,
    finish: Any,
) -> AsyncIterator[str]:
    status: int = 499
    error_type: str | None = "client_disconnected"  # until the stream completes
    try:
        pending = [first] if first is not None else []

        async def all_chunks() -> AsyncIterator[dict[str, Any]]:
            for c in pending:
                yield c
            async for c in chunks:
                yield c

        async for chunk in all_chunks():
            usage = chunk.get("usage")
            if usage:
                event.set_usage(usage)
                if not chunk.get("choices") and not include_usage:
                    continue  # usage-only chunk the client did not ask for
            yield _sse(chunk)
        yield _sse("[DONE]")
        status, error_type = 200, None
    except GatewayError as exc:
        status, error_type = exc.status_code, exc.code or exc.type
        yield _sse(exc.body())
    except Exception:
        log.exception("stream_failed")
        status, error_type = 500, "internal_error"
        yield _sse(error_body("internal server error", "server_error"))
    finally:
        await chunks.aclose()  # type: ignore[attr-defined]
        finish(status, error_type)
