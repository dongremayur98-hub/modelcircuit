from datetime import UTC, datetime

from sqlalchemy import update

from modelcircuit.db.models import ApiKey
from tests.conftest import Gateway, chat_body


async def test_missing_key_returns_401(gw: Gateway) -> None:
    resp = await gw.client.post("/v1/chat/completions", json=chat_body())
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_api_key"


async def test_unknown_key_returns_401(gw: Gateway) -> None:
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(), headers=gw.auth("mc_nope")
    )
    assert resp.status_code == 401
    body = resp.json()["error"]
    assert body["type"] == "invalid_request_error"
    assert body["param"] is None


async def test_revoked_key_returns_401(gw: Gateway) -> None:
    async with gw.app.state.sessionmaker() as session:
        await session.execute(update(ApiKey).values(revoked_at=datetime.now(UTC)))
        await session.commit()
    resp = await gw.client.get("/v1/models", headers=gw.auth())
    assert resp.status_code == 401


async def test_auth_result_is_cached(gw: Gateway) -> None:
    assert (await gw.client.get("/v1/models", headers=gw.auth())).status_code == 200
    assert any(k.startswith("mc:auth:") for k in await gw.redis.keys("*"))


async def test_unknown_model_returns_404(gw: Gateway) -> None:
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body("no-such-model"), headers=gw.auth()
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "model_not_found"


async def test_invalid_body_returns_400_openai_format(gw: Gateway) -> None:
    resp = await gw.client.post(
        "/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": []}, headers=gw.auth()
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["message"].startswith("messages")


async def test_list_models(gw: Gateway) -> None:
    resp = await gw.client.get("/v1/models", headers=gw.auth())
    ids = {m["id"]: m["owned_by"] for m in resp.json()["data"]}
    assert ids["gpt-4o-mini"] == "openai"
    assert ids["gemini-2.0-flash"] == "gemini"


async def test_request_id_is_echoed(gw: Gateway) -> None:
    resp = await gw.client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert resp.headers["x-request-id"] == "abc-123"
    resp = await gw.client.get("/healthz", headers={"X-Request-ID": "bad id!"})  # z alias
    assert resp.headers["x-request-id"] != "bad id!"


async def test_readyz(gw: Gateway) -> None:
    resp = await gw.client.get("/ready")
    assert resp.status_code == 200
    resp = await gw.client.get("/readyz")  # z alias
    assert resp.status_code == 200
    assert resp.json()["checks"] == {"database": "ok", "redis": "ok"}
