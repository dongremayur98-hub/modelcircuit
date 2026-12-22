"""Per-tenant requests-per-minute limit using a Redis fixed window."""

import math
import time

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from modelcircuit.errors import GatewayError

log = structlog.get_logger(__name__)

WINDOW_S = 60


class RedisRateLimiter:
    """One counter per tenant per minute, `mc:rl:{tenant}:{window}`, incremented atomically.

    If Redis is unreachable: `fail_open=False` (default) rejects with 503 `policy_unavailable`;
    `fail_open=True` allows the request, so a Redis outage does not take the gateway down but
    limits are not enforced meanwhile.
    """

    def __init__(self, redis: Redis, *, fail_open: bool = False) -> None:
        self._redis = redis
        self._fail_open = fail_open

    async def check(self, tenant_id: str, rpm_limit: int) -> None:
        if rpm_limit <= 0:
            return
        now = time.time()
        window = int(now // WINDOW_S)
        key = f"mc:rl:{tenant_id}:{window}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, WINDOW_S * 2)
                count, _ = await pipe.execute()
        except RedisError:
            log.warning("rate_limiter_unavailable", tenant_id=tenant_id, fail_open=self._fail_open)
            if self._fail_open:
                return
            raise GatewayError(
                503,
                "Rate limit could not be verified; request rejected.",
                "server_error",
                "policy_unavailable",
            ) from None
        if int(count) > rpm_limit:
            retry_after = max(1, math.ceil((window + 1) * WINDOW_S - now))
            raise GatewayError(
                429,
                f"Rate limit of {rpm_limit} requests per minute exceeded",
                "rate_limit_error",
                "rate_limit_exceeded",
                headers={"Retry-After": str(retry_after)},
            )
