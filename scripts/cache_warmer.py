"""
Cron-friendly cache warmer for centralized query serving.

Examples:
  python scripts/cache_warmer.py warm-defaults
  python scripts/cache_warmer.py warm-account --account default
  python scripts/cache_warmer.py status
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "backend"
for candidate in (ROOT, BACKEND_ROOT):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

os.environ.setdefault("PYTHONUNBUFFERED", "1")

from app.core.workspace_context import get_workspace_context  # noqa: E402
from app.services.account_service import get_account_service  # noqa: E402
from app.services.cache_service import get_cache_service  # noqa: E402
from app.services.cost_explorer_service import get_cost_explorer_service  # noqa: E402


async def _warm_cost_queries() -> dict:
    service = get_cost_explorer_service()
    await service.get_filter_options(None, None)
    await service.get_dashboard_data()
    await service.get_forecast(horizon_days=30)
    await service.get_forecast(horizon_days=90)
    await service.get_forecast(horizon_days=30, group_by="service")
    await service.get_anomalies()
    await service.get_comparison(compare_by="service")
    await service.get_drilldown(path="service,account,region")
    return {"success": True}


async def warm_account(account_name: str) -> dict:
    workspace = get_workspace_context()
    if account_name == "default":
        workspace.clear_context()
    else:
        workspace.set_current_account(account_name)
    result = await _warm_cost_queries()
    return {"account": account_name, **result}


async def warm_defaults() -> dict:
    account_service = get_account_service()
    listing = await account_service.list_accounts()
    account_names = ["default"]
    if listing.get("success"):
        account_names.extend(
            item["id"]
            for item in listing.get("accounts", [])
            if item.get("status") in {"active", "pending", "expired"} and item.get("id")
        )

    warmed = []
    for account_name in account_names:
        warmed.append(await warm_account(account_name))
    return {"success": True, "accounts_warmed": warmed}


def main() -> None:
    parser = argparse.ArgumentParser(description="Shared cache warmer for cost analytics")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("warm-defaults")
    warm_account_parser = sub.add_parser("warm-account")
    warm_account_parser.add_argument("--account", required=True)
    sub.add_parser("status")
    args = parser.parse_args()

    if args.command == "warm-defaults":
        print(asyncio.run(warm_defaults()))
    elif args.command == "warm-account":
        print(asyncio.run(warm_account(args.account)))
    else:
        print(get_cache_service().status())


if __name__ == "__main__":
    main()
