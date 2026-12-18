import json

import pytest
import respx

from modelcircuit.errors import GatewayError
from modelcircuit.providers.gemini import (
    GeminiStreamTranslator,
    from_gemini_response,
    to_gemini_request,
)
from modelcircuit.schemas.openai import ChatCompletionRequest
from tests.conftest import GEMINI_URL, Gateway, chat_body, parse_sse, sse

MODEL = "gemini-2.0-flash"
GEN_URL = f"{GEMINI_URL}/models/{MODEL}:generateContent"
STREAM_URL = f"{GEMINI_URL}/models/{MODEL}:streamGenerateContent"


def _req(**kw: object) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate({"model": MODEL, **kw})


def _event(text: str, finish: str | None = None, usage: dict[str, int] | None = None) -> str:
    cand: dict[str, object] = {"content": {"role": "model", "parts": [{"text": text}]}}
    if finish:
        cand["finishReason"] = finish
    data: dict[str, object] = {"candidates": [cand]}
    if usage:
        data["usageMetadata"] = usage
    return json.dumps(data)


# --- translation units -----------------------------------------------------------------


def test_request_translation() -> None:
    body = to_gemini_request(
        _req(
            messages=[
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "a"},
                {"role": "user", "content": [{"type": "text", "text": "b"}]},
                {"role": "assistant", "content": "c"},
                {"role": "user", "content": "d"},
            ],
            temperature=0.5,
            top_p=0.9,
            max_tokens=100,
            stop="END",
            response_format={"type": "json_object"},
        )
    )
    assert body["systemInstruction"] == {"parts": [{"text": "be brief"}]}
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "a"}, {"text": "b"}]},
        {"role": "model", "parts": [{"text": "c"}]},
        {"role": "user", "parts": [{"text": "d"}]},
    ]
    assert body["generationConfig"] == {
        "temperature": 0.5,
        "topP": 0.9,
        "maxOutputTokens": 100,
        "stopSequences": ["END"],
        "responseMimeType": "application/json",
    }


@pytest.mark.parametrize(
    "kw",
    [
        {"messages": [{"role": "user", "content": "x"}], "tools": [{"type": "function"}]},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
        {"messages": [{"role": "tool", "content": "x"}]},
        {"messages": [{"role": "system", "content": "only system"}]},
    ],
)
def test_unsupported_requests_are_rejected(kw: dict[str, object]) -> None:
    with pytest.raises(GatewayError) as exc:
        to_gemini_request(_req(**kw))
    assert exc.value.status_code == 400


def test_response_translation() -> None:
    out = from_gemini_response(
        {
            "candidates": [
                {
                    "content": {"parts": [{"text": "Hi"}, {"text": "!"}]},
                    "finishReason": "MAX_TOKENS",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 4,
                "candidatesTokenCount": 2,
                "totalTokenCount": 6,
            },
        },
        MODEL,
    )
    assert out["object"] == "chat.completion"
    assert out["model"] == MODEL
    assert out["choices"][0]["message"] == {"role": "assistant", "content": "Hi!"}
    assert out["choices"][0]["finish_reason"] == "length"
    assert out["usage"] == {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}


def test_blocked_prompt_is_content_filter() -> None:
    out = from_gemini_response({"promptFeedback": {"blockReason": "SAFETY"}}, MODEL)
    assert out["choices"][0]["finish_reason"] == "content_filter"


def test_stream_translator() -> None:
    t = GeminiStreamTranslator(MODEL)
    first = t.translate(json.loads(_event("Hel")))
    second = t.translate(
        json.loads(_event("lo", "STOP", {"promptTokenCount": 3, "candidatesTokenCount": 2}))
    )
    assert first[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Hel"}
    assert second[0]["choices"][0] == {
        "index": 0,
        "delta": {"content": "lo"},
        "finish_reason": "stop",
    }
    assert first[0]["id"] == second[0]["id"]
    usage = t.usage_chunk()
    assert usage is not None
    assert usage["choices"] == []
    assert usage["usage"]["total_tokens"] == 5


# --- through the API ---------------------------------------------------------------------


async def test_non_stream(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(GEN_URL).respond(
        200,
        json=json.loads(
            _event(
                "Hello",
                "STOP",
                {"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 6},
            )
        ),
    )
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(MODEL), headers=gw.auth())
    assert resp.status_code == 200
    data = resp.json()
    assert data["choices"][0]["message"]["content"] == "Hello"
    assert data["usage"]["total_tokens"] == 6
    assert route.calls.last.request.headers["x-goog-api-key"] == "gm-test"


async def test_stream(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(STREAM_URL).respond(
        200,
        content=sse(
            _event("Hel"),
            _event("lo", "STOP", {"promptTokenCount": 5, "candidatesTokenCount": 2}),
        ),
    )
    resp = await gw.client.post(
        "/v1/chat/completions",
        json=chat_body(MODEL, stream=True, stream_options={"include_usage": True}),
        headers=gw.auth(),
    )
    assert resp.status_code == 200
    assert route.calls.last.request.url.params["alt"] == "sse"
    events = parse_sse(resp.text)
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert text == "Hello"
    assert chunks[-1]["usage"]["total_tokens"] == 7


async def test_unsupported_feature_returns_400(gw: Gateway, upstream: respx.MockRouter) -> None:
    resp = await gw.client.post(
        "/v1/chat/completions",
        json=chat_body(MODEL, tools=[{"type": "function", "function": {"name": "f"}}]),
        headers=gw.auth(),
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "unsupported_for_provider"
    assert not upstream.calls
