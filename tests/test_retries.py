import httpx
import respx

from tests.conftest import GEMINI_URL, OPENAI_URL, Gateway, chat_body, parse_sse, sse

URL = f"{OPENAI_URL}/chat/completions"
OK = {"id": "x", "object": "chat.completion", "choices": [], "usage": None}


async def test_retries_5xx_then_succeeds(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, json=OK)])
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 200
    assert route.call_count == 2


async def test_retries_connect_error(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).mock(
        side_effect=[httpx.ConnectError("refused"), httpx.Response(200, json=OK)]
    )
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 200
    assert route.call_count == 2


async def test_gives_up_after_max_retries(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).respond(429, json={"error": {"message": "slow down"}})
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "upstream_rate_limited"
    assert route.call_count == 3  # 1 attempt + 2 retries


async def test_connect_failure_exhausted_returns_502(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    upstream.post(URL).mock(side_effect=httpx.ConnectError("refused"))
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "upstream_unavailable"


async def test_read_timeout_is_not_retried(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 504
    assert route.call_count == 1  # the upstream may already be generating; don't double-bill


async def test_4xx_is_not_retried(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).respond(400, json={"error": {"message": "nope"}})
    await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert route.call_count == 1


async def test_stream_retries_before_first_byte(gw: Gateway, upstream: respx.MockRouter) -> None:
    event = '{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}'
    route = upstream.post(f"{GEMINI_URL}/models/gemini-2.0-flash:streamGenerateContent").mock(
        side_effect=[httpx.Response(500), httpx.Response(200, content=sse(event))]
    )
    resp = await gw.client.post(
        "/v1/chat/completions",
        json=chat_body("gemini-2.0-flash", stream=True),
        headers=gw.auth(),
    )
    assert resp.status_code == 200
    assert parse_sse(resp.text)[-1] == "[DONE]"
    assert route.call_count == 2
