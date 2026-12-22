import pytest
import respx
from redis.exceptions import ConnectionError as RedisConnectionError

from modelcircuit.errors import GatewayError
from modelcircuit.ratelimit.redis_limiter import RedisRateLimiter
from tests.conftest import OPENAI_URL, Gateway, chat_body

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


async def test_over_limit_returns_429_with_retry_after(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    upstream.post(f"{OPENAI_URL}/chat/completions").respond(200, json=COMPLETION)
    for _ in range(5):  # tenant rpm_limit is 5
        resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
        assert resp.status_code == 200
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limit_exceeded"
    assert 1 <= int(resp.headers["retry-after"]) <= 60


async def test_zero_limit_is_unlimited() -> None:
    class Boom:
        def pipeline(self, **_: object) -> None:
            raise AssertionError("redis should not be called")

    await RedisRateLimiter(Boom()).check("t", 0)  # type: ignore[arg-type]


class _Down:
    def pipeline(self, **_: object) -> None:
        raise RedisConnectionError("down")


async def test_fails_open_when_configured() -> None:
    await RedisRateLimiter(_Down(), fail_open=True).check("t", 1)  # type: ignore[arg-type]


async def test_fails_closed_by_default_when_redis_is_down() -> None:
    with pytest.raises(GatewayError) as exc:
        await RedisRateLimiter(_Down()).check("t", 1)  # type: ignore[arg-type]
    assert exc.value.status_code == 503 and exc.value.code == "policy_unavailable"


async def test_limiter_counts_per_tenant(gw: Gateway) -> None:
    limiter = RedisRateLimiter(gw.redis)
    await limiter.check("a", 1)
    await limiter.check("b", 1)
    with pytest.raises(GatewayError) as exc:
        await limiter.check("a", 1)
    assert exc.value.status_code == 429
