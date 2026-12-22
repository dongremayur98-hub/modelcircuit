"""Set a tenant's monthly budget (USD), including the current month's budget row.

Usage: uv run python scripts/set_budget.py <tenant-name> <usd | none>

Auth results are cached in Redis for up to MC_AUTH_CACHE_TTL_S seconds, so a changed limit
reaches the gateway within that time.
"""

import argparse
import asyncio
from decimal import Decimal

from sqlalchemy import select, update

from modelcircuit.budget.service import current_period
from modelcircuit.config import get_settings
from modelcircuit.db.models import Budget, Tenant
from modelcircuit.db.session import create_engine, create_sessionmaker


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("usd", help="monthly limit in USD, or 'none' to remove the budget")
    args = parser.parse_args()
    micros = None if args.usd == "none" else int(Decimal(args.usd) * 1_000_000)

    engine = create_engine(get_settings().database_url)
    try:
        async with create_sessionmaker(engine)() as session, session.begin():
            tenant = (
                await session.execute(select(Tenant).where(Tenant.name == args.tenant))
            ).scalar_one_or_none()
            if tenant is None:
                raise SystemExit(f"no such tenant: {args.tenant}")
            tenant.monthly_budget_micros = micros
            if micros is not None:
                await session.execute(
                    update(Budget)
                    .where(Budget.tenant_id == tenant.id, Budget.period_start == current_period())
                    .values(limit_micros=micros)
                )
    finally:
        await engine.dispose()
    print(f"{args.tenant}: monthly budget = {args.usd}" + (" USD" if micros is not None else ""))


if __name__ == "__main__":
    asyncio.run(main())
