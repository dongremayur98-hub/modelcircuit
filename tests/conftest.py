from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import respx
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI

from modelcircuit.auth.api_keys import create_tenant_with_key
from modelcircuit.config import Settings
from modelcircuit.db.models import Base
from modelcircuit.main import create_app

ROOT = Path(__file__).resolve().parent.parent
OPENAI_URL = "https://openai.test/v1"
GEMINI_URL = "https://gemini.test/v1beta"


@dataclass
class Gateway:
    app: FastAPI
    client: httpx.AsyncClient
    key: str
    redis: FakeAsyncRedis

    def auth(self, key: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {key or self.key}"}

    async def drain_usage(self) -> None:
        await self.app.state.recorder.drain()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        models_config_path=ROOT / "config" / "models.yaml",
        openai_api_key="sk-test",
        openai_base_url=OPENAI_URL,
        gemini_api_key="gm-test",
        gemini_base_url=GEMINI_URL,
        upstream_retry_base_delay_s=0.0,
        log_json=False,
        log_level="WARNING",
    )


@pytest.fixture
def upstream() -> AsyncIterator[respx.MockRouter]:
    # Only upstream hosts are mocked; the in-process ASGI transport is untouched.
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def gw(settings: Settings, upstream: respx.MockRouter) -> AsyncIterator[Gateway]:
    redis = FakeAsyncRedis(decode_responses=True)
    app = create_app(settings, redis_client=redis)
    async with app.router.lifespan_context(app):
        async with app.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with app.state.sessionmaker() as session:
            _, key = await create_tenant_with_key(session, "acme", rpm_limit=5)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
            yield Gateway(app=app, client=client, key=key, redis=redis)
    await redis.aclose()


def chat_body(model: str = "gpt-4o-mini", **extra: object) -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}


def sse(*events: str) -> bytes:
    return "".join(f"data: {e}\n\n" for e in events).encode()


def parse_sse(text: str) -> list[str]:
    return [line[6:] for line in text.splitlines() if line.startswith("data: ")]
