"""App factory. Run with: uvicorn --factory modelcircuit.main:create_app"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import structlog
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from redis.asyncio import Redis

from modelcircuit import __version__
from modelcircuit.api import health
from modelcircuit.api import v1 as api_v1
from modelcircuit.auth.api_keys import ApiKeyAuthenticator
from modelcircuit.budget.service import BudgetService
from modelcircuit.config import Settings, get_settings
from modelcircuit.db.session import create_engine, create_sessionmaker
from modelcircuit.errors import (
    GatewayError,
    gateway_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from modelcircuit.logging import RequestContextMiddleware, configure_logging
from modelcircuit.providers import GeminiProvider, OpenAIProvider, Provider
from modelcircuit.providers.base import RetryPolicy
from modelcircuit.ratelimit.redis_limiter import RedisRateLimiter
from modelcircuit.routing.router import ModelRouter
from modelcircuit.usage.recorder import UsageRecorder

log = structlog.get_logger(__name__)


def build_providers(settings: Settings, client: httpx.AsyncClient) -> dict[str, Provider]:
    """Only providers with an API key configured are enabled."""
    policy = RetryPolicy(settings.upstream_max_retries, settings.upstream_retry_base_delay_s)
    providers: dict[str, Provider] = {}
    if settings.openai_api_key:
        providers["openai"] = OpenAIProvider(
            client, settings.openai_api_key, settings.openai_base_url, policy
        )
    if settings.gemini_api_key:
        providers["gemini"] = GeminiProvider(
            client, settings.gemini_api_key, settings.gemini_base_url, policy
        )
    return providers


async def _sweep_loop(budgets: BudgetService, interval_s: float) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            swept = await budgets.sweep_expired()
            if swept:
                log.warning("budget_reservations_expired", count=swept)
        except Exception:
            log.exception("budget_sweep_failed")


def create_app(settings: Settings | None = None, *, redis_client: Redis | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        http = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.upstream_connect_timeout_s,
                read=settings.upstream_read_timeout_s,
                write=10.0,
                pool=5.0,
            ),
            limits=httpx.Limits(
                max_connections=settings.upstream_max_connections,
                max_keepalive_connections=settings.upstream_max_keepalive,
            ),
        )
        engine = create_engine(settings.database_url)
        sessionmaker = create_sessionmaker(engine)
        redis = redis_client or Redis.from_url(settings.redis_url, decode_responses=True)
        budgets = BudgetService(sessionmaker, settings.budget_reservation_ttl_s)
        recorder = UsageRecorder(sessionmaker, budgets)

        app.state.settings = settings
        app.state.engine = engine
        app.state.sessionmaker = sessionmaker
        app.state.redis = redis
        app.state.providers = build_providers(settings, http)
        app.state.model_router = ModelRouter.from_yaml(settings.models_config_path)
        app.state.authenticator = ApiKeyAuthenticator(
            sessionmaker, redis, settings.auth_cache_ttl_s
        )
        app.state.rate_limiter = RedisRateLimiter(
            redis, fail_open=settings.ratelimit_fail_mode == "open"
        )
        app.state.recorder = recorder
        app.state.budgets = budgets

        log.info("startup", version=__version__, providers=sorted(app.state.providers))
        sweeper = asyncio.create_task(
            _sweep_loop(budgets, settings.budget_sweep_interval_s), name="budget-sweeper"
        )
        try:
            yield
        finally:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
            await recorder.drain()
            await http.aclose()
            if redis_client is None:
                await redis.aclose()
            await engine.dispose()
            log.info("shutdown")

    app = FastAPI(title="ModelCircuit", version=__version__, lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    app.add_exception_handler(GatewayError, gateway_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
    app.include_router(health.router)
    app.include_router(api_v1.router)
    return app
