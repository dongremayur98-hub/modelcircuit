import json

import httpx
import respx
from sqlalchemy import select

from modelcircuit.db.models import UsageRecord
from tests.conftest import OPENAI_URL, Gateway, chat_body, parse_sse, sse

URL = f"{OPENAI_URL}/chat/completions"

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-4o-mini-2024-07-18",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
    "system_fingerprint": "fp_x",
}


def _chunk(content: str | None = None, finish: str | None = None) -> str:
    delta = {"content": content} if content is not None else {}
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
    )


USAGE_CHUNK = json.dumps(
    {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
    }
)


async def _usage_rows(gw: Gateway) -> list[UsageRecord]:
    await gw.drain_usage()
    async with gw.app.state.sessionmaker() as session:
        return list((await session.execute(select(UsageRecord))).scalars())


async def test_non_stream_passthrough(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).respond(200, json=COMPLETION)
    resp = await gw.client.post(
        "/v1/chat/completions",
        json=chat_body(temperature=0.2, seed=7, stream_options={"include_usage": True}),
        headers=gw.auth(),
    )
    assert resp.status_code == 200
    assert resp.json() == COMPLETION  # upstream fields are not dropped

    sent = json.loads(route.calls.last.request.content)
    assert route.calls.last.request.headers["authorization"] == "Bearer sk-test"
    assert sent["model"] == "gpt-4o-mini"
    assert sent["temperature"] == 0.2
    assert sent["seed"] == 7  # unknown OpenAI params pass through
    assert sent["stream"] is False
    assert "stream_options" not in sent

    [row] = await _usage_rows(gw)
    assert (row.provider, row.model, row.status_code, row.stream) == (
        "openai",
        "gpt-4o-mini",
        200,
        False,
    )
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (9, 3, 12)


async def test_stream_passthrough_strips_unrequested_usage(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    route = upstream.post(URL).respond(
        200,
        content=sse(_chunk("Hel"), _chunk("lo", "stop"), USAGE_CHUNK, "[DONE]"),
        headers={"content-type": "text/event-stream"},
    )
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(stream=True), headers=gw.auth()
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    assert events[-1] == "[DONE]"
    chunks = [json.loads(e) for e in events[:-1]]
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == "Hello"
    assert all("usage" not in c for c in chunks)

    sent = json.loads(route.calls.last.request.content)
    assert sent["stream_options"] == {"include_usage": True}

    [row] = await _usage_rows(gw)
    assert (row.stream, row.status_code, row.total_tokens) == (True, 200, 11)


async def test_stream_includes_usage_when_requested(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    upstream.post(URL).respond(200, content=sse(_chunk("x", "stop"), USAGE_CHUNK, "[DONE]"))
    resp = await gw.client.post(
        "/v1/chat/completions",
        json=chat_body(stream=True, stream_options={"include_usage": True}),
        headers=gw.auth(),
    )
    events = parse_sse(resp.text)
    assert json.loads(events[-2])["usage"]["total_tokens"] == 11


async def test_upstream_400_maps_to_400(gw: Gateway, upstream: respx.MockRouter) -> None:
    upstream.post(URL).respond(400, json={"error": {"message": "bad temperature"}})
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 400
    assert "bad temperature" in resp.json()["error"]["message"]
    [row] = await _usage_rows(gw)
    assert (row.status_code, row.error_type) == (400, "upstream_bad_request")


async def test_upstream_401_is_not_blamed_on_client(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    upstream.post(URL).respond(401, json={"error": {"message": "bad key"}})
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(stream=True), headers=gw.auth()
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_auth_failed"


async def test_mid_stream_failure_emits_error_event(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield sse(_chunk("partial"))
            raise httpx.ReadError("connection reset")

    upstream.post(URL).respond(200, stream=Broken())
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(stream=True), headers=gw.auth()
    )
    assert resp.status_code == 200  # headers were already sent
    events = parse_sse(resp.text)
    assert json.loads(events[0])["choices"][0]["delta"]["content"] == "partial"
    assert json.loads(events[-1])["error"]["code"] == "upstream_stream_error"
    [row] = await _usage_rows(gw)
    assert row.status_code == 502
