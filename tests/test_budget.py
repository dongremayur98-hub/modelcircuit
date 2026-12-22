import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import respx
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from modelcircuit.budget.pricing import apply_output_cap, cost_micros, estimate_prompt_tokens
from modelcircuit.budget.service import BudgetService
from modelcircuit.db.models import Budget, BudgetReservation, Tenant, UsageRecord
from modelcircuit.schemas.openai import ChatCompletionRequest
from tests.conftest import OPENAI_URL, Gateway, chat_body, sse

URL = f"{OPENAI_URL}/chat/completions"
# gpt-4o-mini: $0.15 in / $0.60 out per 1M tokens, max_output_tokens 16384.
COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
}
ACTUAL_COST = 150 + 300  # 1000 * 0.15 + 500 * 0.60 micro-USD


async def set_budget(gw: Gateway, micros: int | None) -> None:
    async with gw.app.state.sessionmaker() as session:
        await session.execute(update(Tenant).values(monthly_budget_micros=micros))
        await session.commit()


async def budget_row(gw: Gateway) -> Budget:
    await gw.drain_usage()
    async with gw.app.state.sessionmaker() as session:
        return (await session.execute(select(Budget))).scalar_one()


def make_request(**extra: object) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(chat_body(**extra))


# --- pure helpers -------------------------------------------------------------------------


def test_cost_rounds_up() -> None:
    assert cost_micros(1, 150_000) == 1  # 0.15 micro-USD is charged as 1, never 0
    assert cost_micros(1_000_000, 150_000) == 150_000
    assert cost_micros(0, 150_000) == 0


def test_output_cap_injected_and_lowered() -> None:
    body = make_request()
    assert apply_output_cap(body, 100) == 100 and body.max_tokens == 100
    body = make_request(max_tokens=5000)
    assert apply_output_cap(body, 100) == 100 and body.max_tokens == 100
    body = make_request(max_tokens=50, max_completion_tokens=70)
    assert apply_output_cap(body, 100) == 70


def test_prompt_estimate_is_pessimistic() -> None:
    body = make_request()
    body.messages[0].content = "x" * 3000  # ~1000 real tokens at 3 chars/token
    assert estimate_prompt_tokens(body) >= 1200


# --- BudgetService ------------------------------------------------------------------------


async def test_concurrent_reservations_never_overspend(gw: Gateway) -> None:
    budgets: BudgetService = gw.app.state.budgets
    async with gw.app.state.sessionmaker() as session:
        tenant_id = str((await session.execute(select(Tenant.id))).scalar_one())

    async def attempt(i: int) -> str:
        try:
            await budgets.reserve(tenant_id, f"req-{i}", est_micros=1_000, limit_micros=10_000)
            return "ok"
        except Exception as exc:
            return getattr(exc, "code", type(exc).__name__)

    results = await asyncio.gather(*(attempt(i) for i in range(30)))
    assert results.count("ok") == 10
    assert results.count("budget_exceeded") == 20
    row = await budget_row(gw)
    assert row.reserved_micros == 10_000 and row.spent_micros == 0


async def test_settle_and_release_are_idempotent(gw: Gateway) -> None:
    budgets: BudgetService = gw.app.state.budgets
    async with gw.app.state.sessionmaker() as session:
        tenant_id = str((await session.execute(select(Tenant.id))).scalar_one())
    a = await budgets.reserve(tenant_id, "a", 1_000, 10_000)
    b = await budgets.reserve(tenant_id, "b", 2_000, 10_000)
    await budgets.settle(a, 700)
    await budgets.settle(a, 700)  # second call must not double count
    await budgets.release(a)  # nor can a settled reservation be released
    await budgets.release(b)
    await budgets.release(b)
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (700, 0)


async def test_sweeper_returns_expired_hold_and_late_settle_charges_once(gw: Gateway) -> None:
    budgets: BudgetService = gw.app.state.budgets
    async with gw.app.state.sessionmaker() as session:
        tenant_id = str((await session.execute(select(Tenant.id))).scalar_one())
    res = await budgets.reserve(tenant_id, "slow", 1_000, 10_000)
    async with gw.app.state.sessionmaker() as session:
        await session.execute(
            update(BudgetReservation).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()
    assert await budgets.sweep_expired() == 1
    assert await budgets.sweep_expired() == 0
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (0, 0)
    await budgets.settle(res, 900)  # the request finished after all: spend counts, hold is not
    row = await budget_row(gw)  # returned twice
    assert (row.spent_micros, row.reserved_micros) == (900, 0)


# --- through the HTTP API -----------------------------------------------------------------


async def test_non_budgeted_tenant_is_untouched(gw: Gateway, upstream: respx.MockRouter) -> None:
    route = upstream.post(URL).respond(200, json=COMPLETION)
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 200
    assert "max_tokens" not in route.calls.last.request.content.decode()
    await gw.drain_usage()
    async with gw.app.state.sessionmaker() as session:
        row = (await session.execute(select(UsageRecord))).scalar_one()
        assert row.cost_micros == ACTUAL_COST and not row.cost_is_estimate
        assert (await session.execute(select(Budget))).first() is None


async def test_success_settles_actual_cost(gw: Gateway, upstream: respx.MockRouter) -> None:
    await set_budget(gw, 1_000_000)
    route = upstream.post(URL).respond(200, json=COMPLETION)
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 200
    assert b'"max_tokens":16384' in route.calls.last.request.content  # cap injected
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (ACTUAL_COST, 0)


async def test_over_budget_is_402_and_never_reaches_provider(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    await set_budget(gw, 100)  # worst case for one request is far more than 100 micro-USD
    route = upstream.post(URL).respond(200, json=COMPLETION)
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 402
    assert resp.json()["error"]["code"] == "budget_exceeded"
    assert route.call_count == 0
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (0, 0)


async def test_failed_request_releases_the_hold(gw: Gateway, upstream: respx.MockRouter) -> None:
    await set_budget(gw, 1_000_000)
    upstream.post(URL).respond(400, json={"error": {"message": "bad", "type": "x"}})
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 400
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (0, 0)


async def test_missing_usage_charges_the_estimate(gw: Gateway, upstream: respx.MockRouter) -> None:
    await set_budget(gw, 1_000_000)
    upstream.post(URL).respond(200, json={**COMPLETION, "usage": None})
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(max_tokens=100), headers=gw.auth()
    )
    assert resp.status_code == 200
    row = await budget_row(gw)
    assert row.spent_micros > 0 and row.reserved_micros == 0
    async with gw.app.state.sessionmaker() as session:
        usage = (await session.execute(select(UsageRecord))).scalar_one()
        assert usage.cost_is_estimate and usage.cost_micros == row.spent_micros


async def test_stream_settles_from_final_usage_chunk(
    gw: Gateway, upstream: respx.MockRouter
) -> None:
    await set_budget(gw, 1_000_000)
    events = [
        '{"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"a"}}]}',
        '{"id":"c","object":"chat.completion.chunk","choices":[],'
        '"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}',
        "[DONE]",
    ]
    upstream.post(URL).mock(
        return_value=httpx.Response(
            200, content=sse(*events), headers={"content-type": "text/event-stream"}
        )
    )
    resp = await gw.client.post(
        "/v1/chat/completions", json=chat_body(stream=True), headers=gw.auth()
    )
    assert resp.status_code == 200
    row = await budget_row(gw)
    assert (row.spent_micros, row.reserved_micros) == (ACTUAL_COST, 0)


async def test_budget_store_down_fails_closed_with_503(
    gw: Gateway, upstream: respx.MockRouter, monkeypatch: object
) -> None:
    await set_budget(gw, 1_000_000)
    route = upstream.post(URL).respond(200, json=COMPLETION)

    async def boom(*_: object, **__: object) -> None:
        raise OperationalError("stmt", {}, Exception("db down"))

    monkeypatch.setattr(gw.app.state.budgets, "_reserve", boom)  # type: ignore[attr-defined]
    resp = await gw.client.post("/v1/chat/completions", json=chat_body(), headers=gw.auth())
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "policy_unavailable"
    assert route.call_count == 0
