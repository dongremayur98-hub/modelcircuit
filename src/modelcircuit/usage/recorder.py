"""Records per-request token usage and latency without blocking the response."""

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from modelcircuit.budget.pricing import cost_micros
from modelcircuit.budget.service import BudgetService, Reservation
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
    cost_micros: int = 0
    cost_is_estimate: bool = False
    # Pricing for this request's model, micro-USD per 1M tokens.
    input_price_per_mtok: int = 0
    output_price_per_mtok: int = 0
    # Budget hold, if the tenant has a budget. `billable` is False when the request failed before
    # any output, so the whole hold is returned instead of charged.
    reservation: Reservation | None = None
    billable: bool = True
    has_usage: bool = False

    def set_usage(self, usage: Mapping[str, Any] | None) -> None:
        if not usage:
            return
        self.has_usage = True
        self.prompt_tokens = int(usage.get("prompt_tokens") or 0)
        self.completion_tokens = int(usage.get("completion_tokens") or 0)
        self.total_tokens = int(
            usage.get("total_tokens") or self.prompt_tokens + self.completion_tokens
        )

    def price(self) -> None:
        """Fills cost_micros. Without provider usage on a billable request, charges the
        reservation estimate (an upper bound) rather than nothing."""
        if not self.billable:
            self.cost_micros, self.cost_is_estimate = 0, False
        elif self.has_usage:
            self.cost_micros = cost_micros(
                self.prompt_tokens, self.input_price_per_mtok
            ) + cost_micros(self.completion_tokens, self.output_price_per_mtok)
            self.cost_is_estimate = False
        else:
            self.cost_micros = self.reservation.estimated_micros if self.reservation else 0
            self.cost_is_estimate = True


class UsageRecorder:
    """Writes one row per request in a background task.

    A row per request is fine for the MVP. At high volume this should move to batched
    inserts behind a bounded queue.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        budgets: BudgetService | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._budgets = budgets
        self._tasks: set[asyncio.Task[None]] = set()

    def record_nowait(self, event: UsageEvent) -> None:
        task = asyncio.create_task(self._write(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _write(self, event: UsageEvent) -> None:
        event.price()
        # Settle first and independently: money must be accounted for even if the row fails.
        if event.reservation is not None and self._budgets is not None:
            try:
                if event.billable:
                    await self._budgets.settle(event.reservation, event.cost_micros)
                else:
                    await self._budgets.release(event.reservation)
            except Exception:
                # The sweeper returns the hold when it expires; the spend is not recorded.
                log.exception("budget_settle_failed", request_id=event.request_id)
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
                        cost_micros=event.cost_micros,
                        cost_is_estimate=event.cost_is_estimate,
                    )
                )
                await session.commit()
        except Exception:
            log.exception("usage_record_failed", request_id=event.request_id)
