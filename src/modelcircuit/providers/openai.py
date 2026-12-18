"""OpenAI provider: the wire format is already OpenAI's, so requests pass through."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from modelcircuit.errors import GatewayError
from modelcircuit.providers.base import RetryPolicy, iter_sse_data, send_with_retry, upstream_error
from modelcircuit.schemas.openai import ChatCompletionRequest


class OpenAIProvider:
    name = "openai"

    def __init__(
        self, client: httpx.AsyncClient, api_key: str, base_url: str, policy: RetryPolicy
    ) -> None:
        self._client = client
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._policy = policy

    def _payload(
        self, req: ChatCompletionRequest, upstream_model: str, stream: bool
    ) -> dict[str, Any]:
        payload = req.model_dump(exclude_none=True)
        payload["model"] = upstream_model
        payload["stream"] = stream
        if stream:
            # Always ask for usage so it can be recorded; the endpoint strips it if unrequested.
            payload["stream_options"] = {**payload.get("stream_options", {}), "include_usage": True}
        else:
            payload.pop("stream_options", None)
        return payload

    def _request(self, payload: dict[str, Any]) -> httpx.Request:
        return self._client.build_request("POST", self._url, json=payload, headers=self._headers)

    async def chat(self, req: ChatCompletionRequest, upstream_model: str) -> dict[str, Any]:
        payload = self._payload(req, upstream_model, stream=False)
        resp = await send_with_retry(
            self._client,
            lambda: self._request(payload),
            provider=self.name,
            policy=self._policy,
            stream=False,
        )
        if resp.status_code != 200:
            raise await upstream_error(resp, self.name)
        try:
            data: dict[str, Any] = resp.json()
        except ValueError as exc:
            raise GatewayError(502, "openai: invalid JSON response", "upstream_error") from exc
        return data

    async def stream_chat(
        self, req: ChatCompletionRequest, upstream_model: str
    ) -> AsyncIterator[dict[str, Any]]:
        payload = self._payload(req, upstream_model, stream=True)
        resp = await send_with_retry(
            self._client,
            lambda: self._request(payload),
            provider=self.name,
            policy=self._policy,
            stream=True,
        )
        try:
            if resp.status_code != 200:
                raise await upstream_error(resp, self.name)
            async for data in iter_sse_data(resp, self.name):
                if data == "[DONE]":
                    break
                if not data:
                    continue
                try:
                    yield json.loads(data)
                except ValueError as exc:
                    raise GatewayError(
                        502,
                        "openai: invalid stream chunk",
                        "upstream_error",
                        "upstream_stream_error",
                    ) from exc
        finally:
            await resp.aclose()
