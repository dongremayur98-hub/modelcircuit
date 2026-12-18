"""Records per-request token usage and latency without blocking the response."""

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from modelcircuit.db.models import UsageRecord

log = structlog.get_logger(__name__)


@dataclass
class UsageEvent:
    request_id: str
    tenant_id: str
    api_key_id: str
    model: str
    provider: str
    upstream_model: str
    stream: bool
    status_code: int = 200
    error_type: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0

    def set_usage(self, usage: Mapping[str, Any] | None) -> None:
        if not usage:
            return
        self.prompt_tokens = int(usage.get("prompt_tokens") or 0)
        self.completion_tokens = int(usage.get("completion_tokens") or 0)
        self.total_tokens = int(
            usage.get("total_tokens") or self.prompt_tokens + self.completion_tokens
        )


class UsageRecorder:
    """Writes one row per request in a background task.

    A row per request is fine for the MVP. At high volume this should move to batched
    inserts behind a bounded queue.
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker
        self._tasks: set[asyncio.Task[None]] = set()

    def record_nowait(self, event: UsageEvent) -> None:
        task = asyncio.create_task(self._write(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _write(self, event: UsageEvent) -> None:
        try:
            async with self._sessionmaker() as session:
                session.add(
                    UsageRecord(
                        request_id=event.request_id,
                        tenant_id=uuid.UUID(event.tenant_id),
                        api_key_id=uuid.UUID(event.api_key_id),
                        model=event.model,
                        provider=event.provider,
                        upstream_model=event.upstream_model,
                        stream=event.stream,
                        status_code=event.status_code,
                        error_type=event.error_type,
                        prompt_tokens=event.prompt_tokens,
                        completion_tokens=event.completion_tokens,
                        total_tokens=event.total_tokens,
                        latency_ms=event.latency_ms,
                    )
                )
                await session.commit()
        except Exception:
            log.exception("usage_record_failed", request_id=event.request_id)
