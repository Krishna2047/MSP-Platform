"""
Cron-friendly billing automation runner for a low-cost EC2 Linux instance.

Examples:
  python scripts/billing_automation_runner.py daily-sync
  python scripts/billing_automation_runner.py preview --start-date 2026-05-01 --end-date 2026-05-31
  python scripts/billing_automation_runner.py generate-report --format xlsx --start-date 2026-05-01 --end-date 2026-05-31
  python scripts/billing_automation_runner.py scheduled-report --type forecast-report --format pdf --email finance@example.com
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.services.billing_automation_service import get_billing_automation_service


async def main():
    parser = argparse.ArgumentParser(description="Billing automation EC2 runner")
    parser.add_argument("command", choices=["daily-sync", "preview", "generate-report", "scheduled-report", "report-history", "schedule-config", "render-crontab"])
    parser.add_argument("--date")
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument("--format", default="xlsx")
    parser.add_argument("--name", default="AWS Billing Automation Report")
    parser.add_argument("--type", default="executive-summary")
    parser.add_argument("--accounts")
    parser.add_argument("--services")
    parser.add_argument("--cron")
    parser.add_argument("--email")
    parser.add_argument("--channel", action="append")
    parser.add_argument("--install-root", default="/opt/msp-assistant")
    parser.add_argument("--python-bin", default="/opt/msp-assistant/.venv/bin/python")
    args = parser.parse_args()

    service = get_billing_automation_service()
    account_values = [item.strip() for item in (args.accounts or "").split(",") if item.strip()] or None
    service_values = [item.strip() for item in (args.services or "").split(",") if item.strip()] or None

    if args.command == "daily-sync":
        result = await service.sync_daily(run_date=args.date, account_ids=account_values, services=service_values)
    elif args.command == "preview":
        result = await service.get_preview(start_date=args.start_date, end_date=args.end_date, accounts=account_values, services=service_values)
    elif args.command == "generate-report":
        result = await service.create_report(
            report_name=args.name,
            output_format=args.format,
            start_date=args.start_date,
            end_date=args.end_date,
            accounts=account_values,
            services=service_values,
        )
    elif args.command == "scheduled-report":
        from app.services.cost_report_service import get_cost_report_service

        result = await get_cost_report_service().create_report(
            report_name=args.name,
            report_type=args.type,
            output_format=args.format,
            filters={
                "start_date": args.start_date,
                "end_date": args.end_date,
                "accounts": account_values,
                "services": service_values,
            },
            schedule={"cron": args.cron} if args.cron else {},
            delivery={
                "channels": args.channel or (["email"] if args.email else []),
                "email": args.email,
                "to": args.email,
            },
        )
    elif args.command == "report-history":
        from app.services.cost_report_service import get_cost_report_service

        result = await get_cost_report_service().list_reports()
    elif args.command == "render-crontab":
        schedules = await service.get_schedule_config()
        install_root = args.install_root.rstrip("/")
        python_bin = args.python_bin
        entries = [
            f"{schedules.get('daily_sync_cron', '0 2 * * *')} cd {install_root} && {python_bin} scripts/billing_automation_runner.py daily-sync >> /var/log/msp-billing-sync.log 2>&1",
            f"{schedules.get('midmonth_consolidation_cron', '10 2 14 * *')} cd {install_root} && {python_bin} scripts/billing_automation_runner.py generate-report --format xlsx --name \"Mid-Month AWS Billing Report\" >> /var/log/msp-billing-report.log 2>&1",
            f"{schedules.get('month_end_consolidation_cron', '20 2 28-31 * *')} cd {install_root} && {python_bin} scripts/billing_automation_runner.py generate-report --format xlsx --name \"Month-End AWS Billing Report\" >> /var/log/msp-billing-report.log 2>&1",
            f"{schedules.get('report_generation_cron', '30 2 * * 1')} cd {install_root} && {python_bin} scripts/billing_automation_runner.py generate-report --format xlsx --name \"Scheduled AWS Billing Report\" >> /var/log/msp-billing-report.log 2>&1",
        ]
        result = {"entries": entries}
    else:
        result = await service.get_schedule_config()

    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
