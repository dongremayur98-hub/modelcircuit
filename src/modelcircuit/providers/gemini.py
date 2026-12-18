"""Google Gemini provider: translates OpenAI chat format to and from the native Gemini API."""

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from modelcircuit.errors import GatewayError
from modelcircuit.providers.base import RetryPolicy, iter_sse_data, send_with_retry, upstream_error
from modelcircuit.schemas.openai import ChatCompletionRequest, ChatMessage

FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}

# OpenAI fields that would silently change behaviour if ignored.
_UNSUPPORTED_FIELDS = ("tools", "tool_choice", "functions", "function_call", "logprobs")


def _unsupported(message: str) -> GatewayError:
    return GatewayError(400, message, "invalid_request_error", "unsupported_for_provider")


def _parts(msg: ChatMessage) -> list[dict[str, Any]]:
    if msg.content is None:
        return []
    if isinstance(msg.content, str):
        return [{"text": msg.content}]
    parts = []
    for part in msg.content:
        if part.get("type") != "text":
            raise _unsupported(
                f"content part type '{part.get('type')}' is not supported for Gemini models yet"
            )
        parts.append({"text": part.get("text", "")})
    return parts


def to_gemini_request(req: ChatCompletionRequest) -> dict[str, Any]:
    extra = req.model_extra or {}
    for field in _UNSUPPORTED_FIELDS:
        if extra.get(field) is not None:
            raise _unsupported(f"'{field}' is not supported for Gemini models yet")

    system_parts: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    for msg in req.messages:
        if msg.role == "tool" or (msg.model_extra or {}).get("tool_calls"):
            raise _unsupported("tool messages are not supported for Gemini models yet")
        parts = _parts(msg)
        if msg.role in ("system", "developer"):
            system_parts.extend(parts)
            continue
        role = "model" if msg.role == "assistant" else "user"
        # Gemini expects alternating turns; merge consecutive messages from the same side.
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    if not contents:
        raise GatewayError(400, "messages must include at least one user or assistant message")

    body: dict[str, Any] = {"contents": contents}
    if system_parts:
        body["systemInstruction"] = {"parts": system_parts}

    config: dict[str, Any] = {}
    if req.temperature is not None:
        config["temperature"] = req.temperature
    if req.top_p is not None:
        config["topP"] = req.top_p
    max_tokens = req.max_completion_tokens or req.max_tokens
    if max_tokens is not None:
        config["maxOutputTokens"] = max_tokens
    if req.stop is not None:
        config["stopSequences"] = [req.stop] if isinstance(req.stop, str) else req.stop
    response_format = extra.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") == "json_object":
        config["responseMimeType"] = "application/json"
    if config:
        body["generationConfig"] = config
    return body


def _usage(meta: dict[str, Any] | None) -> dict[str, int] | None:
    if not meta:
        return None
    prompt = int(meta.get("promptTokenCount", 0))
    completion = int(meta.get("candidatesTokenCount", 0))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": int(meta.get("totalTokenCount", prompt + completion)),
    }


def _candidate(data: dict[str, Any]) -> tuple[str, str | None]:
    """Returns (text, openai_finish_reason) for the first candidate."""
    candidates = data.get("candidates") or []
    if not candidates:
        blocked = bool((data.get("promptFeedback") or {}).get("blockReason"))
        return "", "content_filter" if blocked else None
    cand = candidates[0]
    text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
    raw_reason = cand.get("finishReason")
    reason = FINISH_REASONS.get(raw_reason, "stop") if raw_reason else None
    return text, reason


def from_gemini_response(data: dict[str, Any], model: str) -> dict[str, Any]:
    text, reason = _candidate(data)
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": reason or "stop",
            }
        ],
        "usage": _usage(data.get("usageMetadata")),
    }


class GeminiStreamTranslator:
    """Turns Gemini stream events into OpenAI chat.completion.chunk dicts."""

    def __init__(self, model: str) -> None:
        self.id = f"chatcmpl-{uuid.uuid4().hex}"
        self.created = int(time.time())
        self.model = model
        self._sent_role = False
        self._usage: dict[str, int] | None = None

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None) -> dict[str, Any]:
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    def translate(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        # usageMetadata is cumulative; keep the latest.
        self._usage = _usage(event.get("usageMetadata")) or self._usage
        text, reason = _candidate(event)
        if not text and reason is None:
            return []
        delta: dict[str, Any] = {}
        if not self._sent_role:
            delta["role"] = "assistant"
            self._sent_role = True
        if text:
            delta["content"] = text
        return [self._chunk(delta, reason)]

    def usage_chunk(self) -> dict[str, Any] | None:
        if self._usage is None:
            return None
        return {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [],
            "usage": self._usage,
        }


class GeminiProvider:
    name = "gemini"

    def __init__(
        self, client: httpx.AsyncClient, api_key: str, base_url: str, policy: RetryPolicy
    ) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._headers = {"x-goog-api-key": api_key}
        self._policy = policy

    def _request(self, url: str, body: dict[str, Any]) -> httpx.Request:
        return self._client.build_request("POST", url, json=body, headers=self._headers)

    async def chat(self, req: ChatCompletionRequest, upstream_model: str) -> dict[str, Any]:
        body = to_gemini_request(req)
        url = f"{self._base}/models/{upstream_model}:generateContent"
        resp = await send_with_retry(
            self._client,
            lambda: self._request(url, body),
            provider=self.name,
            policy=self._policy,
            stream=False,
        )
        if resp.status_code != 200:
            raise await upstream_error(resp, self.name)
        try:
            data = resp.json()
        except ValueError as exc:
            raise GatewayError(502, "gemini: invalid JSON response", "upstream_error") from exc
        return from_gemini_response(data, req.model)

    async def stream_chat(
        self, req: ChatCompletionRequest, upstream_model: str
    ) -> AsyncIterator[dict[str, Any]]:
        body = to_gemini_request(req)
        url = f"{self._base}/models/{upstream_model}:streamGenerateContent?alt=sse"
        resp = await send_with_retry(
            self._client,
            lambda: self._request(url, body),
            provider=self.name,
            policy=self._policy,
            stream=True,
        )
        translator = GeminiStreamTranslator(req.model)
        try:
            if resp.status_code != 200:
                raise await upstream_error(resp, self.name)
            async for data in iter_sse_data(resp, self.name):
                if not data:
                    continue
                try:
                    event = json.loads(data)
                except ValueError as exc:
                    raise GatewayError(
                        502,
                        "gemini: invalid stream chunk",
                        "upstream_error",
                        "upstream_stream_error",
                    ) from exc
                for chunk in translator.translate(event):
                    yield chunk
            usage = translator.usage_chunk()
            if usage is not None:
                yield usage
        finally:
            await resp.aclose()
