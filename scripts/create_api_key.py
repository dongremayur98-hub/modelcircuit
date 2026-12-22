"""Create a tenant and its first API key. The key is printed once and never stored.

Usage: uv run python scripts/create_api_key.py <tenant-name> [--rpm 60] [--budget-usd 50]
"""

import argparse
import asyncio
from decimal import Decimal

from modelcircuit.auth.api_keys import create_tenant_with_key
from modelcircuit.config import get_settings
from modelcircuit.db.session import create_engine, create_sessionmaker


async def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("--rpm", type=int, default=60, help="requests per minute, 0 = unlimited")
    parser.add_argument(
        "--budget-usd",
        type=Decimal,
        default=None,
        help="monthly spend cap in USD (default: MC_DEFAULT_MONTHLY_BUDGET_USD)",
    )
    args = parser.parse_args()
    usd = args.budget_usd if args.budget_usd is not None else settings.default_monthly_budget_usd
    budget = int(usd * 1_000_000)

    engine = create_engine(settings.database_url)
    try:
        async with create_sessionmaker(engine)() as session:
            tenant, key = await create_tenant_with_key(
                session, args.tenant, rpm_limit=args.rpm, monthly_budget_micros=budget
            )
    finally:
        await engine.dispose()
    print(f"tenant: {tenant.name} ({tenant.id}), rpm_limit={tenant.rpm_limit}, budget={usd} USD")
    print(f"api key (shown once): {key}")


if __name__ == "__main__":
    asyncio.run(main())
