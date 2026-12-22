"""Budget reservations: reserve before the provider call, settle after.

See docs/DATABASE.md §5. Overspending is prevented by one conditional UPDATE: Postgres locks the
budget row for the duration of the statement, so concurrent reservations for a tenant are
serialized and each sees the previous one's result. No SELECT-then-UPDATE race exists.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from modelcircuit.db.models import Budget, BudgetReservation
from modelcircuit.errors import GatewayError

log = structlog.get_logger(__name__)

ACTIVE, SETTLED, RELEASED, EXPIRED = "active", "settled", "released", "expired"


@dataclass(frozen=True)
class Reservation:
    id: uuid.UUID
    estimated_micros: int


def current_period(now: datetime | None = None) -> date:
    now = now or datetime.now(UTC)
    return date(now.year, now.month, 1)


def policy_unavailable() -> GatewayError:
    return GatewayError(
        503,
        "Budget could not be verified; request rejected.",
        "server_error",
        "policy_unavailable",
    )


class BudgetService:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], reservation_ttl_s: int
    ) -> None:
        self._sessionmaker = sessionmaker
        self._ttl = timedelta(seconds=reservation_ttl_s)

    async def reserve(
        self, tenant_id: str, request_id: str, est_micros: int, limit_micros: int
    ) -> Reservation:
        """Atomically holds `est_micros`. Raises 402 if over budget, 503 if unverifiable."""
        try:
            return await self._reserve(uuid.UUID(tenant_id), request_id, est_micros, limit_micros)
        except GatewayError:
            raise
        except (SQLAlchemyError, OSError):
            log.exception("budget_reserve_failed", request_id=request_id)
            raise policy_unavailable() from None

    async def _reserve(
        self, tenant: uuid.UUID, request_id: str, est: int, limit: int
    ) -> Reservation:
        period = current_period()
        async with self._sessionmaker() as session, session.begin():
            budget_id = await self._budget_id(session, tenant, period, limit)
            held = await session.execute(
                update(Budget)
                .where(
                    Budget.id == budget_id,
                    Budget.spent_micros + Budget.reserved_micros + est <= Budget.limit_micros,
                )
                .values(reserved_micros=Budget.reserved_micros + est)
            )
            if held.rowcount == 0:  # type: ignore[attr-defined]
                raise GatewayError(
                    402,
                    "Monthly budget exceeded.",
                    "insufficient_quota",
                    "budget_exceeded",
                )
            reservation = BudgetReservation(
                budget_id=budget_id,
                tenant_id=tenant,
                request_id=request_id,
                estimated_micros=est,
                status=ACTIVE,
                expires_at=datetime.now(UTC) + self._ttl,
            )
            session.add(reservation)
            await session.flush()
            return Reservation(id=reservation.id, estimated_micros=est)

    @staticmethod
    async def _budget_id(
        session: AsyncSession, tenant: uuid.UUID, period: date, limit: int
    ) -> uuid.UUID:
        find = select(Budget.id).where(Budget.tenant_id == tenant, Budget.period_start == period)
        found = (await session.execute(find)).scalar_one_or_none()
        if found is not None:
            return found
        try:  # first request of the month; a concurrent request may win the insert
            async with session.begin_nested():
                budget = Budget(tenant_id=tenant, period_start=period, limit_micros=limit)
                session.add(budget)
            return budget.id
        except IntegrityError:
            return (await session.execute(find)).scalar_one()

    async def settle(self, reservation: Reservation, actual_micros: int) -> None:
        """Turns the reservation into spend. Idempotent."""
        await self._close(reservation, SETTLED, actual_micros)

    async def release(self, reservation: Reservation) -> None:
        """Returns the whole reservation, charging nothing. Idempotent."""
        await self._close(reservation, RELEASED, None)

    async def _close(self, reservation: Reservation, new_status: str, actual: int | None) -> None:
        for _ in range(3):  # retry if the sweeper expires the reservation between read and write
            async with self._sessionmaker() as session, session.begin():
                row = (
                    await session.execute(
                        select(BudgetReservation.status, BudgetReservation.budget_id).where(
                            BudgetReservation.id == reservation.id
                        )
                    )
                ).first()
                if row is None or row.status in (SETTLED, RELEASED):
                    return
                prior = row.status
                changed = await session.execute(
                    update(BudgetReservation)
                    .where(
                        BudgetReservation.id == reservation.id, BudgetReservation.status == prior
                    )
                    .values(status=new_status, actual_micros=actual, settled_at=datetime.now(UTC))
                )
                if changed.rowcount == 0:  # type: ignore[attr-defined]
                    continue
                spend = actual or 0
                # An expired reservation was already returned to the budget by the sweeper.
                held = reservation.estimated_micros if prior == ACTIVE else 0
                await session.execute(
                    update(Budget)
                    .where(Budget.id == row.budget_id)
                    .values(
                        spent_micros=Budget.spent_micros + spend,
                        reserved_micros=Budget.reserved_micros - held,
                    )
                )
                return
        log.error("budget_close_gave_up", reservation_id=str(reservation.id))

    async def sweep_expired(self, limit: int = 200) -> int:
        """Returns the money held by reservations whose request never finished (crashed replica)."""
        swept = 0
        async with self._sessionmaker() as session, session.begin():
            rows = (
                await session.execute(
                    select(
                        BudgetReservation.id,
                        BudgetReservation.budget_id,
                        BudgetReservation.estimated_micros,
                    )
                    .where(
                        BudgetReservation.status == ACTIVE,
                        BudgetReservation.expires_at < datetime.now(UTC),
                    )
                    .limit(limit)
                )
            ).all()
            for rid, budget_id, est in rows:
                flipped = await session.execute(
                    update(BudgetReservation)
                    .where(BudgetReservation.id == rid, BudgetReservation.status == ACTIVE)
                    .values(status=EXPIRED)
                )
                if flipped.rowcount:  # type: ignore[attr-defined]
                    await session.execute(
                        update(Budget)
                        .where(Budget.id == budget_id)
                        .values(reserved_micros=Budget.reserved_micros - est)
                    )
                    swept += 1
        return swept
