"""API key generation and authentication (Bearer key -> tenant)."""

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from modelcircuit.db.models import ApiKey, Tenant
from modelcircuit.errors import GatewayError

KEY_PREFIX = "mc_"
_CACHE_PREFIX = "mc:auth:"
DEFAULT_MONTHLY_BUDGET_MICROS = 10_000_000  # $10; callers normally pass the configured default

log = structlog.get_logger(__name__)


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()


@dataclass(frozen=True)
class AuthContext:
    tenant_id: str
    api_key_id: str
    rpm_limit: int
    # Monthly spend cap in micro-USD.
    monthly_budget_micros: int


def invalid_key_error() -> GatewayError:
    return GatewayError(401, "Invalid API key", "invalid_request_error", "invalid_api_key")


class ApiKeyAuthenticator:
    """Looks up keys in Postgres and caches hits in Redis for `cache_ttl_s` seconds.

    Revoking a key therefore takes effect within one TTL unless `invalidate` is called.
    If Redis is unavailable, lookups go straight to the database.
    """

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], redis: Redis, cache_ttl_s: int
    ) -> None:
        self._sessionmaker = sessionmaker
        self._redis = redis
        self._ttl = cache_ttl_s

    async def authenticate(self, raw_key: str) -> AuthContext:
        if not raw_key.startswith(KEY_PREFIX):
            raise invalid_key_error()
        key_hash = hash_api_key(raw_key)

        cached = await self._cache_get(key_hash)
        if cached is not None:
            return cached

        async with self._sessionmaker() as session:
            row = (
                await session.execute(
                    select(ApiKey.id, Tenant.id, Tenant.rpm_limit, Tenant.monthly_budget_micros)
                    .join(Tenant, ApiKey.tenant_id == Tenant.id)
                    .where(
                        ApiKey.key_hash == key_hash,
                        ApiKey.revoked_at.is_(None),
                        Tenant.is_active.is_(True),
                    )
                )
            ).first()
        if row is None:
            raise invalid_key_error()

        ctx = AuthContext(
            tenant_id=str(row[1]),
            api_key_id=str(row[0]),
            rpm_limit=row[2],
            monthly_budget_micros=row[3],
        )
        await self._cache_set(key_hash, ctx)
        return ctx

    async def invalidate(self, raw_key: str) -> None:
        try:
            await self._redis.delete(_CACHE_PREFIX + hash_api_key(raw_key))
        except RedisError:
            log.warning("auth_cache_unavailable", op="delete")

    async def _cache_get(self, key_hash: str) -> AuthContext | None:
        try:
            raw = await self._redis.get(_CACHE_PREFIX + key_hash)
        except RedisError:
            log.warning("auth_cache_unavailable", op="get")
            return None
        if not raw:
            return None
        try:
            return AuthContext(**json.loads(raw))
        except (TypeError, ValueError):  # entry written by an older version: treat as a miss
            return None

    async def _cache_set(self, key_hash: str, ctx: AuthContext) -> None:
        try:
            await self._redis.set(_CACHE_PREFIX + key_hash, json.dumps(asdict(ctx)), ex=self._ttl)
        except RedisError:
            log.warning("auth_cache_unavailable", op="set")


async def create_tenant_with_key(
    session: AsyncSession,
    tenant_name: str,
    rpm_limit: int = 60,
    key_name: str | None = None,
    monthly_budget_micros: int = DEFAULT_MONTHLY_BUDGET_MICROS,
) -> tuple[Tenant, str]:
    """Creates a tenant and its first API key. Returns the raw key, which is not stored."""
    tenant = Tenant(
        name=tenant_name, rpm_limit=rpm_limit, monthly_budget_micros=monthly_budget_micros
    )
    raw_key = generate_api_key()
    session.add(tenant)
    await session.flush()
    session.add(
        ApiKey(
            tenant_id=tenant.id,
            key_hash=hash_api_key(raw_key),
            prefix=raw_key[:10],
            name=key_name,
        )
    )
    await session.commit()
    return tenant, raw_key
