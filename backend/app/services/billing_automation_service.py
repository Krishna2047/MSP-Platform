"""
Billing automation service for daily AWS account-wise sync and bi-monthly exports.

This service is designed for low-cost EC2 + cron execution:
- sync daily spend per linked account and service from Cost Explorer
- retain historical daily records locally
- compute 1-14 / 15-end consolidated month totals
- generate Excel / CSV / PDF / JSON reports with enterprise formatting
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import boto3
from collections import defaultdict
from copy import copy
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from threading import Thread
from typing import Any, Dict, Iterable, List, Optional
from uuid import uuid4

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.services.cost_explorer_service import REPORTS_DIR
from app.core.secrets_credential_manager import get_current_msp_account_id, get_secrets_credential_manager

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "billing_automation"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_PATH = DATA_DIR / "billing_store.json"
JOBS_PATH = DATA_DIR / "billing_jobs.json"
SCHEDULES_PATH = DATA_DIR / "billing_schedules.json"
TEMPLATE_HINT_PATHS = [
    Path(r"C:\Users\Krish\Downloads\AWS - Weekly billing (2).xlsx"),
    Path(r"C:\Users\Krish\Downloads\AWS - Weekly billing (1).xlsx"),
]

DEFAULT_STORE = {
    "daily_records": {},
    "daily_account_totals": {},
    "sync_runs": [],
    "consolidation_runs": [],
}

DEFAULT_JOBS: List[Dict[str, Any]] = []

DEFAULT_SCHEDULES = {
    "daily_sync_cron": "0 2 * * *",
    "midmonth_consolidation_cron": "10 2 14 * *",
    "month_end_consolidation_cron": "20 2 28-31 * *",
    "report_generation_cron": "30 2 * * 1",
}

NEGATIVE_BILLING_RECORD_TYPES = {"credit", "refund"}
EXCLUDED_GROSS_RECORD_TYPES = ["Credit", "Refund"]


class BillingAutomationService:
    def __init__(self):
        self._lock = Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._metadata_migrated = False
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        self._ensure_store()

    def _ensure_store(self):
        if not STORE_PATH.exists():
            STORE_PATH.write_text(json.dumps(DEFAULT_STORE, indent=2), encoding="utf-8")
        if not JOBS_PATH.exists():
            JOBS_PATH.write_text(json.dumps(DEFAULT_JOBS, indent=2), encoding="utf-8")
        if not SCHEDULES_PATH.exists():
            SCHEDULES_PATH.write_text(json.dumps(DEFAULT_SCHEDULES, indent=2), encoding="utf-8")
        if not self._metadata_migrated:
            self._migrate_legacy_metadata()
            self._metadata_migrated = True

    def _migrate_legacy_metadata(self):
        try:
            payload = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        jobs_missing = not JOBS_PATH.exists() or not JOBS_PATH.read_text(encoding="utf-8").strip()
        schedules_missing = not SCHEDULES_PATH.exists() or not SCHEDULES_PATH.read_text(encoding="utf-8").strip()

        if jobs_missing and isinstance(payload.get("jobs"), list):
            JOBS_PATH.write_text(json.dumps(payload.get("jobs", DEFAULT_JOBS), indent=2), encoding="utf-8")
        if schedules_missing and isinstance(payload.get("schedules"), dict):
            merged = {**DEFAULT_SCHEDULES, **payload.get("schedules", {})}
            SCHEDULES_PATH.write_text(json.dumps(merged, indent=2), encoding="utf-8")

    def _load_store(self) -> Dict[str, Any]:
        self._ensure_store()
        payload = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        for key, default in DEFAULT_STORE.items():
            payload.setdefault(key, copy(default))
        payload["jobs"] = self._load_jobs()
        payload["schedules"] = self._load_schedules()
        return payload

    def _save_store(self, payload: Dict[str, Any]):
        data_payload = {key: payload.get(key, copy(default)) for key, default in DEFAULT_STORE.items()}
        STORE_PATH.write_text(json.dumps(data_payload, indent=2), encoding="utf-8")

    def _load_jobs(self) -> List[Dict[str, Any]]:
        if not JOBS_PATH.exists():
            JOBS_PATH.write_text(json.dumps(DEFAULT_JOBS, indent=2), encoding="utf-8")
        try:
            payload = json.loads(JOBS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return copy(DEFAULT_JOBS)
        return payload if isinstance(payload, list) else copy(DEFAULT_JOBS)

    def _save_jobs(self, jobs: List[Dict[str, Any]]):
        JOBS_PATH.write_text(json.dumps(jobs, indent=2), encoding="utf-8")

    def _load_schedules(self) -> Dict[str, str]:
        if not SCHEDULES_PATH.exists():
            SCHEDULES_PATH.write_text(json.dumps(DEFAULT_SCHEDULES, indent=2), encoding="utf-8")
        try:
            payload = json.loads(SCHEDULES_PATH.read_text(encoding="utf-8"))
        except Exception:
            return copy(DEFAULT_SCHEDULES)
        merged = {**DEFAULT_SCHEDULES}
        if isinstance(payload, dict):
            merged.update(payload)
        return merged

    def _save_schedules(self, schedules: Dict[str, str]):
        merged = {**DEFAULT_SCHEDULES, **schedules}
        SCHEDULES_PATH.write_text(json.dumps(merged, indent=2), encoding="utf-8")

    def _persist_jobs(self):
        self._save_jobs([self._serialize_job(value) for value in self._jobs.values()])

    def _reconcile_stale_jobs(self):
        stale_cutoff = datetime.utcnow() - timedelta(minutes=45)
        changed = False
        for job in self._jobs.values():
            if job.get("status") not in {"queued", "running"}:
                continue
            started_at = job.get("started_at") or job.get("created_at")
            if not started_at:
                continue
            try:
                started_dt = datetime.fromisoformat(started_at)
            except Exception:
                continue
            if started_dt < stale_cutoff:
                job["status"] = "failed"
                job["error"] = "Background report worker timed out or stopped before completing the workbook."
                job["completed_at"] = datetime.utcnow().isoformat()
                job["updated_at"] = job["completed_at"]
                changed = True
        if changed:
            self._persist_jobs()

    def _job_payload(self, report_id: str) -> Dict[str, Any]:
        job = self._jobs.get(report_id)
        if not job:
            raise KeyError(f"Unknown report {report_id}")
        return job

    def _daterange(self, start: date, end: date) -> Iterable[date]:
        cursor = start
        while cursor <= end:
            yield cursor
            cursor += timedelta(days=1)

    def _msp_ce_client(self):
        # Billing exports must always run from the MSP/payer account context so
        # consolidated linked-account billing is consistent regardless of the
        # account selected in the UI sidebar.
        return boto3.Session().client("ce", region_name="us-east-1")

    def _customer_ce_client(self, account_name: str):
        secrets_manager = get_secrets_credential_manager()
        credentials = secrets_manager.get_customer_credentials(account_name)
        if not credentials:
            return None
        session = boto3.Session(
            aws_access_key_id=credentials["aws_access_key_id"],
            aws_secret_access_key=credentials["aws_secret_access_key"],
            aws_session_token=credentials["aws_session_token"],
        )
        return session.client("ce", region_name="us-east-1")

    def _normalize_dates(
        self,
        start_date: Optional[str],
        end_date: Optional[str],
        default_days: int = 120,
    ) -> tuple[date, date]:
        end = date.fromisoformat(end_date) if end_date else date.today() - timedelta(days=1)
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days)
        if start > end:
            raise ValueError("start_date must be earlier than or equal to end_date")
        return start, end

    def _month_end(self, value: date) -> date:
        next_month = value.replace(day=28) + timedelta(days=4)
        return next_month - timedelta(days=next_month.day)

    def _latest_billable_date(self) -> date:
        # Daily AWS billing data normally settles with a one-day lag.
        return date.today() - timedelta(days=1)

    def _ordinal_day(self, day: int) -> str:
        if 10 <= day % 100 <= 20:
            suffix = "th"
        else:
            suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
        return f"{day}{suffix}"

    async def _configured_accounts(self) -> Dict[str, Dict[str, Any]]:
        """Resolve report scope from stored onboarding secrets, not live sidebar/runtime context."""
        mapping: Dict[str, Dict[str, Any]] = {}
        try:
            msp_account_id = str(get_current_msp_account_id() or "").strip()
            if len(msp_account_id) == 12 and msp_account_id.isdigit():
                mapping[msp_account_id] = {
                    "id": "default",
                    "name": "Customer-POC",
                    "account_id": msp_account_id,
                    "role_name": None,
                    "status": "active",
                }
        except Exception as exc:
            logger.warning("Failed to resolve MSP account metadata for billing scope: %s", exc)

        try:
            secrets_manager = get_secrets_credential_manager()
            secrets_client = boto3.client("secretsmanager")
            for account_name in secrets_manager.list_stored_accounts():
                try:
                    response = secrets_client.get_secret_value(SecretId=f"msp-credentials/{account_name}")
                    secret_data = json.loads(response["SecretString"])
                except Exception as exc:
                    logger.warning("Billing scope skipped unreadable account secret %s: %s", account_name, exc)
                    continue

                account_id = str(secret_data.get("account_id") or "").strip()
                if len(account_id) != 12 or not account_id.isdigit():
                    continue
                mapping[account_id] = {
                    "id": account_name,
                    "name": secret_data.get("customer_name") or account_name,
                    "account_id": account_id,
                    "role_name": secret_data.get("role_name"),
                    "status": secret_data.get("status"),
                }
        except Exception as exc:
            logger.warning("Failed to resolve configured billing accounts from Secrets Manager: %s", exc)
        return mapping

    async def _report_scope_account_ids(self) -> List[str]:
        """Return the full all-account billing scope for exports.

        Report generation must always use the MSP consolidated payer view across
        every configured account, regardless of the current left-sidebar account.
        """
        configured_accounts = await self._configured_accounts()
        ordered_ids: List[str] = []
        try:
            msp_account_id = str(get_current_msp_account_id() or "").strip()
        except Exception:
            msp_account_id = ""
        if msp_account_id:
            ordered_ids.append(msp_account_id)
        ordered_ids.extend(configured_accounts.keys())

        deduped: List[str] = []
        seen: set[str] = set()
        for account_id in ordered_ids:
            normalized = str(account_id or "").strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            deduped.append(normalized)
        return deduped

    def _cost_filter_expression(
        self,
        account_ids: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        expressions: List[Dict[str, Any]] = []
        if account_ids:
            expressions.append({"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": account_ids}})
        if services:
            expressions.append({"Dimensions": {"Key": "SERVICE", "Values": services}})
        if not expressions:
            return None
        if len(expressions) == 1:
            return expressions[0]
        return {"And": expressions}

    def _gross_service_filter_expression(
        self,
        account_ids: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        base_expression = self._cost_filter_expression(account_ids=account_ids, services=services)
        record_type_exclusion = {
            "Not": {
                "Dimensions": {
                    "Key": "RECORD_TYPE",
                    "Values": EXCLUDED_GROSS_RECORD_TYPES,
                }
            }
        }
        if not base_expression:
            return record_type_exclusion
        return {"And": [base_expression, record_type_exclusion]}

    async def sync_daily(
        self,
        run_date: Optional[str] = None,
        force: bool = False,
        account_ids: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        target_date = date.fromisoformat(run_date) if run_date else date.today() - timedelta(days=1)
        next_day = target_date + timedelta(days=1)
        configured_accounts = await self._configured_accounts()
        store = self._load_store()
        billing_unit = "USD"

        updated = 0
        inserted = 0
        touched_accounts: set[str] = set()
        total_service_groups = 0
        account_day_totals: Dict[str, Dict[str, Any]] = {}

        requested_account_ids = [str(account_id) for account_id in (account_ids or configured_accounts.keys())]
        for account_id in requested_account_ids:
            account_meta = configured_accounts.get(account_id)
            if not account_meta:
                continue

            account_name = account_meta.get("name") or account_meta.get("id") or account_id
            account_ref = str(account_meta.get("id") or "").strip()
            is_msp_account = account_ref == "default"
            ce = self._msp_ce_client() if is_msp_account else self._customer_ce_client(account_ref)
            fallback_to_linked_scope = ce is None
            if fallback_to_linked_scope:
                ce = self._msp_ce_client()
                logger.warning(
                    "Billing sync falling back to MSP linked-account scope for %s (%s) because no live customer credentials are available",
                    account_name,
                    account_id,
                )

            params: Dict[str, Any] = {
                "TimePeriod": {"Start": target_date.isoformat(), "End": next_day.isoformat()},
                "Granularity": "DAILY",
                "Metrics": ["UnblendedCost"],
                "GroupBy": [
                    {"Type": "DIMENSION", "Key": "SERVICE"},
                ],
            }
            gross_expression = self._gross_service_filter_expression(
                account_ids=[account_id] if fallback_to_linked_scope and not is_msp_account else None,
                services=services,
            )
            if gross_expression:
                params["Filter"] = gross_expression

            response = ce.get_cost_and_usage(**params)
            groups = response.get("ResultsByTime", [{}])[0].get("Groups", [])
            total_service_groups += len(groups)
            for group in groups:
                keys = group.get("Keys", [])
                if not keys:
                    continue
                service_name = keys[0]
                metric = group["Metrics"]["UnblendedCost"]
                amount = float(Decimal(metric["Amount"]))
                billing_unit = metric.get("Unit", billing_unit)
                if amount == 0:
                    continue

                record_key = f"{target_date.isoformat()}|{account_id}|{service_name}"
                record = {
                    "date": target_date.isoformat(),
                    "account_id": account_id,
                    "account_name": account_name,
                    "service": service_name,
                    "record_type": "Usage",
                    "daily_cost": round(amount, 2),
                    "currency": billing_unit,
                    "month": target_date.strftime("%B %Y"),
                    "notes": "",
                    "updated_at": datetime.utcnow().isoformat(),
                }
                if record_key in store["daily_records"]:
                    updated += 1
                else:
                    inserted += 1
                store["daily_records"][record_key] = record
                touched_accounts.add(account_name)

            summary_params: Dict[str, Any] = {
                "TimePeriod": {"Start": target_date.isoformat(), "End": next_day.isoformat()},
                "Granularity": "DAILY",
                "Metrics": ["UnblendedCost"],
                "GroupBy": [
                    {"Type": "DIMENSION", "Key": "RECORD_TYPE"},
                ],
            }
            summary_expression = self._cost_filter_expression(
                account_ids=[account_id] if fallback_to_linked_scope and not is_msp_account else None,
                services=services,
            )
            if summary_expression:
                summary_params["Filter"] = summary_expression

            summary_response = ce.get_cost_and_usage(**summary_params)
            for group in summary_response.get("ResultsByTime", [{}])[0].get("Groups", []):
                keys = group.get("Keys", [])
                if not keys:
                    continue
                record_type = keys[0]
                metric = group["Metrics"]["UnblendedCost"]
                amount = float(Decimal(metric["Amount"]))
                billing_unit = metric.get("Unit", billing_unit)
                summary = account_day_totals.setdefault(
                    account_id,
                    {
                        "date": target_date.isoformat(),
                        "account_id": account_id,
                        "account_name": account_name,
                        "gross_cost": 0.0,
                        "net_cost": 0.0,
                        "credits": 0.0,
                        "refunds": 0.0,
                        "currency": billing_unit,
                        "month": target_date.strftime("%B %Y"),
                        "updated_at": datetime.utcnow().isoformat(),
                    },
                )
                summary["net_cost"] += amount
                normalized_type = str(record_type or "").strip().lower()
                if normalized_type in NEGATIVE_BILLING_RECORD_TYPES:
                    summary[f"{normalized_type}s"] += abs(amount)
                else:
                    summary["gross_cost"] += amount

        for account_id, summary in account_day_totals.items():
            total_credits = round(summary["credits"] + summary["refunds"], 2)
            summary["gross_cost"] = round(summary["gross_cost"], 2)
            summary["credits"] = total_credits
            summary["refunds"] = round(summary["refunds"], 2)
            summary["net_cost"] = round(summary["net_cost"], 2)
            summary["notes"] = "Credits/refunds applied" if total_credits else ""
            record_key = f"{target_date.isoformat()}|{account_id}"
            store["daily_account_totals"][record_key] = summary

        run = {
            "id": uuid4().hex,
            "type": "daily_sync",
            "run_date": target_date.isoformat(),
            "status": "completed",
            "inserted_records": inserted,
            "updated_records": updated,
            "account_count": len(touched_accounts),
            "service_count": total_service_groups,
            "completed_at": datetime.utcnow().isoformat(),
        }
        store["sync_runs"].insert(0, run)
        store["sync_runs"] = store["sync_runs"][:250]
        self._save_store(store)
        return run

    async def sync_range(
        self,
        start_date: str,
        end_date: str,
        force: bool = False,
        account_ids: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
        progress_callback=None,
    ) -> Dict[str, Any]:
        start, end = self._normalize_dates(start_date, end_date, default_days=0)
        results = []
        total_days = max(1, (end - start).days + 1)
        for index, day in enumerate(self._daterange(start, end), start=1):
            results.append(
                await self.sync_daily(
                    run_date=day.isoformat(),
                    force=force,
                    account_ids=account_ids,
                    services=services,
                )
            )
            if progress_callback:
                progress_callback(index, total_days, day)
        return {
            "from": start.isoformat(),
            "to": end.isoformat(),
            "days_processed": len(results),
            "runs": results,
        }

    def _filtered_records(
        self,
        store: Dict[str, Any],
        start: date,
        end: date,
        accounts: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        account_set = set(accounts or [])
        service_set = set(services or [])
        rows = []
        for record in store["daily_records"].values():
            record_date = date.fromisoformat(record["date"])
            if record_date < start or record_date > end:
                continue
            if account_set and record["account_name"] not in account_set and record["account_id"] not in account_set:
                continue
            if service_set and record["service"] not in service_set:
                continue
            rows.append(record)
        rows.sort(key=lambda item: (item["date"], item["account_name"], item["service"]))
        return rows

    def _filtered_account_totals(
        self,
        store: Dict[str, Any],
        start: date,
        end: date,
        accounts: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        account_set = set(accounts or [])
        rows = []
        for record in store.get("daily_account_totals", {}).values():
            record_date = date.fromisoformat(record["date"])
            if record_date < start or record_date > end:
                continue
            if account_set and record["account_name"] not in account_set and record["account_id"] not in account_set:
                continue
            rows.append(record)
        rows.sort(key=lambda item: (item["date"], item["account_name"]))
        return rows

    def _build_consolidated_rows(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        buckets: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            dt = date.fromisoformat(row["date"])
            month_key = dt.strftime("%Y-%m")
            month_label = dt.strftime("%B %Y")
            month_end = self._month_end(dt)
            bucket = buckets.setdefault(
                month_key,
                {
                    "month": month_label,
                    "first_half_billing": 0.0,
                    "first_half_cutoff": dt.replace(day=min(14, month_end.day)).isoformat(),
                    "second_half_billing": 0.0,
                    "second_half_cutoff": month_end.isoformat(),
                    "credits": 0.0,
                    "net_total": 0.0,
                    "account_names": set(),
                },
            )
            bucket["account_names"].add(row["account_name"])
            if dt.day <= 14:
                bucket["first_half_billing"] += float(row.get("gross_cost", row.get("daily_cost", 0.0)))
            else:
                bucket["second_half_billing"] += float(row.get("gross_cost", row.get("daily_cost", 0.0)))
            bucket["credits"] += float(row.get("credits", 0.0))
            bucket["net_total"] += float(row.get("net_cost", row.get("daily_cost", 0.0)))

        consolidated = []
        for _, bucket in sorted(buckets.items()):
            consolidated.append(
                {
                    "month": bucket["month"],
                    "first_half_billing": round(bucket["first_half_billing"], 2),
                    "first_half_cutoff": bucket["first_half_cutoff"],
                    "second_half_billing": round(bucket["second_half_billing"], 2),
                    "second_half_cutoff": bucket["second_half_cutoff"],
                    "total": round(bucket["first_half_billing"] + bucket["second_half_billing"], 2),
                    "credits": round(bucket["credits"], 2),
                    "net_total": round(bucket["net_total"], 2),
                    "accounts_synced": len(bucket["account_names"]),
                }
            )
        return consolidated

    def _build_monthly_account_summary(
        self,
        rows: List[Dict[str, Any]],
        configured_accounts: Optional[Dict[str, Dict[str, Any]]] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        buckets: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
        for row in rows:
            dt = date.fromisoformat(row["date"])
            month_label = dt.strftime("%B %Y")
            month_end = self._month_end(dt)
            month_bucket = buckets[month_label]
            account_bucket = month_bucket.setdefault(
                row["account_id"],
                {
                    "account_id": row["account_id"],
                    "account_name": row["account_name"],
                    "month": month_label,
                    "month_end_day": month_end.day,
                    "forecast_seed_total": 0.0,
                    "forecast_seed_days": set(),
                    "first_half_billing": 0.0,
                    "second_half_billing": 0.0,
                    "credits": 0.0,
                    "gross_total": 0.0,
                    "net_total": 0.0,
                    "latest_observed_day": 0,
                    "latest_observed_date": None,
                },
            )
            gross_cost = float(row.get("gross_cost", row.get("daily_cost", 0.0)))
            credits = float(row.get("credits", 0.0))
            net_cost = float(row.get("net_cost", row.get("daily_cost", 0.0)))
            account_bucket["gross_total"] += gross_cost
            account_bucket["net_total"] += net_cost
            account_bucket["credits"] += credits
            if dt.day <= 14:
                account_bucket["first_half_billing"] += gross_cost
            else:
                account_bucket["second_half_billing"] += gross_cost
            if dt.day <= 7:
                account_bucket["forecast_seed_total"] += gross_cost
                account_bucket["forecast_seed_days"].add(dt.day)
            if dt.day > account_bucket["latest_observed_day"]:
                account_bucket["latest_observed_day"] = dt.day
                account_bucket["latest_observed_date"] = row["date"]

        configured_accounts = configured_accounts or {}
        month_labels: List[str] = []
        month_seen: set[str] = set()
        if start and end:
            cursor = start.replace(day=1)
            while cursor <= end:
                label = cursor.strftime("%B %Y")
                if label not in month_seen:
                    month_seen.add(label)
                    month_labels.append(label)
                cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            month_labels = sorted(buckets.keys(), key=lambda value: datetime.strptime(value, "%B %Y"))

        for month_label in month_labels:
            month_dt = datetime.strptime(month_label, "%B %Y").date()
            month_end = self._month_end(month_dt)
            month_bucket = buckets.setdefault(month_label, {})
            for account_id, account_meta in configured_accounts.items():
                month_bucket.setdefault(
                    account_id,
                    {
                        "account_id": account_id,
                        "account_name": account_meta.get("name") or account_meta.get("id") or account_id,
                        "month": month_label,
                        "month_end_day": month_end.day,
                        "forecast_seed_total": 0.0,
                        "forecast_seed_days": set(),
                        "first_half_billing": 0.0,
                        "second_half_billing": 0.0,
                        "credits": 0.0,
                        "gross_total": 0.0,
                        "net_total": 0.0,
                        "latest_observed_day": 0,
                        "latest_observed_date": None,
                    },
                )

        summaries: Dict[str, List[Dict[str, Any]]] = {}
        previous_month_totals: Dict[str, float] = {}
        sort_key = lambda value: datetime.strptime(value[0], "%B %Y")
        for month_label, account_map in sorted(buckets.items(), key=sort_key):
            month_rows = []
            for index, item in enumerate(sorted(account_map.values(), key=lambda value: value["account_name"].lower()), start=1):
                month_dt = datetime.strptime(month_label, "%B %Y").date()
                days_in_month = self._month_end(month_dt).day
                seeded_days = max(len(item["forecast_seed_days"]), 0)
                if seeded_days:
                    forecast_total = (item["forecast_seed_total"] / seeded_days) * days_in_month
                elif item["gross_total"]:
                    elapsed_days = max(1, min(days_in_month, 14 if item["first_half_billing"] else days_in_month))
                    forecast_total = (item["gross_total"] / elapsed_days) * days_in_month
                else:
                    forecast_total = previous_month_totals.get(item["account_id"], 0.0)
                month_rows.append(
                    {
                        "row_number": index,
                        "account_name": item["account_name"],
                        "account_id": item["account_id"],
                        "forecasted_billing": round(forecast_total, 2),
                        "first_half_billing": round(item["first_half_billing"], 2),
                        "second_half_billing": round(item["second_half_billing"], 2),
                        "total_bill": round(item["gross_total"], 2),
                        "credits": round(item["credits"], 2),
                        "month_end_day": item["month_end_day"],
                        "latest_observed_day": item["latest_observed_day"],
                        "latest_observed_date": item["latest_observed_date"],
                    }
                )
                previous_month_totals[item["account_id"]] = round(item["gross_total"], 2) or previous_month_totals.get(item["account_id"], 0.0)
            summaries[month_label] = month_rows
        return summaries

    def _build_account_rows(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Build truly account-wise daily rows from daily account totals.

        The report/export should show one daily row per account instead of
        repeating the same month total against every service line item.
        """
        monthly_running: Dict[tuple[str, str], float] = defaultdict(float)
        account_month_totals: Dict[tuple[str, str], float] = defaultdict(float)
        for row in rows:
            key = (row["month"], row["account_name"])
            account_month_totals[key] += float(row.get("gross_cost", row.get("daily_cost", 0.0)))

        account_rows: List[Dict[str, Any]] = []
        for row in rows:
            key = (row["month"], row["account_name"])
            gross_daily_cost = round(float(row.get("gross_cost", row.get("daily_cost", 0.0))), 2)
            monthly_running[key] += gross_daily_cost
            credits = round(float(row.get("credits", 0.0)), 2)
            net_cost = round(float(row.get("net_cost", gross_daily_cost)), 2)
            note_parts: List[str] = []
            if credits:
                note_parts.append(f"Credits/refunds ${credits:.2f}")
            note_parts.append(f"Net billed ${net_cost:.2f}")
            account_rows.append(
                {
                    "date": row["date"],
                    "month": row["month"],
                    "account_name": row["account_name"],
                    "account_id": row["account_id"],
                    "aws_service": "All Services",
                    "record_type": "Daily account total",
                    "daily_cost": gross_daily_cost,
                    "month_total": round(account_month_totals[key], 2),
                    "running_total": round(monthly_running[key], 2),
                    "notes": " | ".join(note_parts),
                }
            )
        return account_rows

    def _build_service_breakdowns_by_account(
        self,
        rows: List[Dict[str, Any]],
        start: date,
        end: date,
        configured_accounts: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        month_order: List[str] = []
        month_seen: set[str] = set()
        for cursor in self._daterange(start.replace(day=1), end):
            month_label = cursor.strftime("%B %Y")
            if month_label not in month_seen:
                month_seen.add(month_label)
                month_order.append(month_label)

        configured_accounts = configured_accounts or {}
        accounts: Dict[str, Dict[str, Any]] = {
            (meta.get("name") or meta.get("id") or account_id): {
                "account_name": meta.get("name") or meta.get("id") or account_id,
                "account_id": account_id,
                "services": {},
            }
            for account_id, meta in configured_accounts.items()
        }
        for row in rows:
            account_key = row["account_name"]
            account_bucket = accounts.setdefault(
                account_key,
                {
                    "account_name": row["account_name"],
                    "account_id": row["account_id"],
                    "services": {},
                },
            )
            service_bucket = account_bucket["services"].setdefault(
                row["service"],
                {
                    "service": row["service"],
                    "monthly_totals": defaultdict(float),
                    "months_present": set(),
                    "overall_total": 0.0,
                },
            )
            amount = float(row.get("daily_cost", 0.0))
            service_bucket["monthly_totals"][row["month"]] += amount
            service_bucket["months_present"].add(row["month"])
            service_bucket["overall_total"] += amount

        breakdowns: Dict[str, Dict[str, Any]] = {}
        for account_name, account_bucket in sorted(accounts.items(), key=lambda item: item[0].lower()):
            service_rows = []
            for index, service_bucket in enumerate(
                sorted(account_bucket["services"].values(), key=lambda item: item["service"].lower()),
                start=1,
            ):
                month_totals = {
                    month_label: (
                        round(service_bucket["monthly_totals"].get(month_label, 0.0), 2)
                        if month_label in service_bucket.get("months_present", set())
                        else None
                    )
                    for month_label in month_order
                }
                service_rows.append(
                    {
                        "row_number": index,
                        "service": service_bucket["service"],
                        "monthly_totals": month_totals,
                        "overall_total": round(service_bucket["overall_total"], 2),
                    }
                )
            breakdowns[account_name] = {
                "account_name": account_bucket["account_name"],
                "account_id": account_bucket["account_id"],
                "month_order": month_order,
                "rows": service_rows,
                "period_label": f"{start.strftime('%d-%b-%Y')} to {end.strftime('%d-%b-%Y')}",
                "data_available_through": min(end, self._latest_billable_date()).isoformat(),
            }
        return breakdowns

    async def get_preview(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        accounts: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
        sync_missing: bool = True,
    ) -> Dict[str, Any]:
        requested_start, requested_end = self._normalize_dates(start_date, end_date, default_days=120)
        start, end = requested_start, requested_end
        data_end = min(requested_end, self._latest_billable_date())
        data_start = requested_start if requested_start <= data_end else data_end.replace(day=1)
        configured_accounts = await self._configured_accounts()
        if not accounts:
            accounts = list(configured_accounts.keys())
        store = self._load_store()
        if sync_missing:
            requested_account_ids = [str(account_id) for account_id in (accounts or configured_accounts.keys())]
            existing_account_dates = {
                (record["date"], str(record["account_id"]))
                for record in store.get("daily_account_totals", {}).values()
            }
            missing_dates: List[str] = []
            for day in self._daterange(data_start, data_end):
                day_key = day.isoformat()
                if any((day_key, account_id) not in existing_account_dates for account_id in requested_account_ids):
                    missing_dates.append(day_key)
            for missing_date in missing_dates:
                try:
                    await self.sync_daily(run_date=missing_date, account_ids=accounts, services=services)
                except Exception as exc:
                    logger.warning("Billing sync for %s failed during preview: %s", missing_date, exc)
            store = self._load_store()

        filtered = self._filtered_records(store, data_start, data_end, accounts=accounts, services=services)
        filtered_account_totals = self._filtered_account_totals(store, data_start, data_end, accounts=accounts)
        consolidated = self._build_consolidated_rows(filtered_account_totals or filtered)
        account_rows = self._build_account_rows(filtered_account_totals or [])
        monthly_account_summaries = self._build_monthly_account_summary(
            filtered_account_totals or [],
            configured_accounts=configured_accounts,
            start=data_start,
            end=requested_end,
        )
        service_breakdowns_by_account = self._build_service_breakdowns_by_account(
            filtered,
            data_start,
            requested_end,
            configured_accounts=configured_accounts,
        )
        summary_total = round(sum(float(row["daily_cost"]) for row in filtered), 2)
        summary_net_total = round(sum(float(row.get("net_cost", 0.0)) for row in filtered_account_totals), 2)
        summary_credits = round(sum(float(row.get("credits", 0.0)) for row in filtered_account_totals), 2)
        by_account: Dict[str, float] = defaultdict(float)
        for row in filtered_account_totals:
            by_account[row["account_name"]] += float(row.get("gross_cost", row.get("daily_cost", 0.0)))
        for account_meta in configured_accounts.values():
            by_account.setdefault(account_meta.get("name") or account_meta.get("id") or "", 0.0)

        return {
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "data_available_through": data_end.isoformat(),
            "summary": {
                "total_cost": summary_total,
                "net_total_cost": summary_net_total,
                "credits": summary_credits,
                "account_count": len(accounts or []),
                "service_count": len({row["service"] for row in filtered}),
                "record_count": len(filtered),
            },
            "consolidated_rows": consolidated,
            "account_rows": account_rows,
            "monthly_account_summaries": monthly_account_summaries,
            "service_breakdowns_by_account": service_breakdowns_by_account,
            "account_totals": [
                {"account_name": name, "total": round(total, 2)}
                for name, total in sorted(by_account.items(), key=lambda item: item[1], reverse=True)
            ],
            "sync_runs": store["sync_runs"][:15],
            "schedules": store["schedules"],
        }

    def _load_template(self):
        for template_path in TEMPLATE_HINT_PATHS:
            if template_path.exists():
                try:
                    return load_workbook(template_path)
                except Exception as exc:
                    logger.warning("Failed to load billing template workbook %s: %s", template_path, exc)
        return None

    def _apply_template_header_style(self, ws, template_ws):
        if not template_ws:
            return
        for src_col, dest_col in ((1, 1), (2, 2), (3, 3), (4, 4), (5, 5), (6, 6)):
            src = template_ws.cell(4, src_col)
            dest = ws.cell(3, dest_col)
            if src.has_style:
                dest._style = copy(src._style)
            if src.font:
                dest.font = copy(src.font)
            if src.fill:
                dest.fill = copy(src.fill)
            if src.border:
                dest.border = copy(src.border)
            if src.alignment:
                dest.alignment = copy(src.alignment)

    def _style_headers(self, ws, title: str, subtitle: str, columns: List[str], template_ws=None):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
        ws["A1"] = title
        ws["A2"] = subtitle
        ws["A1"].font = Font(bold=True, size=14, color="FFFFFF")
        ws["A1"].fill = PatternFill("solid", fgColor="1F4E78")
        ws["A1"].alignment = Alignment(horizontal="center")
        ws["A2"].font = Font(italic=True, color="4F4F4F")
        thin = Side(style="thin", color="B8C2CC")
        for index, header in enumerate(columns, start=1):
            cell = ws.cell(3, index, header)
            if template_ws:
                self._apply_template_header_style(ws, template_ws)
            else:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="4F81BD")
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def _style_table_header(self, ws, row_index: int, columns: List[str]):
        thin = Side(style="thin", color="B8C2CC")
        for index, header in enumerate(columns, start=1):
            cell = ws.cell(row_index, index, header)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="2F75B5")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def _style_title_band(self, ws, title: str, end_column: int):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=end_column)
        title_cell = ws.cell(1, 1, title)
        title_cell.font = Font(bold=True, size=14, color="FFFFFF")
        title_cell.fill = PatternFill("solid", fgColor="1F4E78")
        title_cell.alignment = Alignment(horizontal="center")

    def _style_total_row(self, ws, row_index: int, end_column: int):
        fill = PatternFill("solid", fgColor="D9EAF7")
        for col in range(1, end_column + 1):
            cell = ws.cell(row_index, col)
            cell.font = Font(bold=True)
            cell.fill = fill

    def _format_currency(self, cell):
        cell.number_format = '$#,##0.00'

    def _write_monthly_account_sheet(self, ws, month: str, rows: List[Dict[str, Any]]):
        month_date = datetime.strptime(month, "%B %Y").date()
        month_name = month_date.strftime("%B")
        month_end_day = self._month_end(month_date).day
        columns = [
            "#",
            "Account Name",
            "Account Number",
            "Forecasted Billing ($)\nEnd of 1st week",
            f"{month_name} 1 to 14 Billing\n{self._ordinal_day(14)} date",
            f"{month_name} 15 to {month_name} {month_end_day}\n{self._ordinal_day(month_end_day)} date",
            "Total Bill for Month",
            "Credits",
        ]
        self._style_title_band(ws, f"AWS Billing - {month}", len(columns))
        latest_available = max(
            (
                datetime.fromisoformat(str(row["latest_observed_date"])).date()
                for row in rows
                if row.get("latest_observed_date")
            ),
            default=None,
        )
        subtitle = "Monthly consolidated billing across all configured AWS accounts"
        if latest_available:
            subtitle = f"{subtitle} • Data available through {latest_available.isoformat()}"
        ws.cell(2, 1, subtitle)
        ws.cell(2, 1).font = Font(italic=True, color="4F4F4F")
        self._style_table_header(ws, 3, columns)
        ws.freeze_panes = "A4"
        for idx, row in enumerate(rows, start=4):
            has_any_data = row.get("latest_observed_day", 0) >= 1
            first_half_value = row["first_half_billing"] if has_any_data else None
            second_half_value = row["second_half_billing"] if row.get("latest_observed_day", 0) >= 15 else None
            forecast_value = row["forecasted_billing"] if has_any_data else None
            total_value = row["total_bill"] if has_any_data else None
            credits_value = row["credits"] if has_any_data else None
            ws.cell(idx, 1, row["row_number"])
            ws.cell(idx, 2, row["account_name"])
            ws.cell(idx, 3, row["account_id"])
            ws.cell(idx, 4, forecast_value)
            ws.cell(idx, 5, first_half_value)
            ws.cell(idx, 6, second_half_value)
            ws.cell(idx, 7, total_value)
            ws.cell(idx, 8, credits_value)
            for col in (4, 5, 6, 7, 8):
                if ws.cell(idx, col).value is not None:
                    self._format_currency(ws.cell(idx, col))

        total_row = max(4, len(rows) + 4)
        ws.cell(total_row, 1, "TOTAL")
        for col in (4, 5, 6, 7, 8):
            column_letter = get_column_letter(col)
            ws.cell(total_row, col, f"=SUM({column_letter}4:{column_letter}{total_row - 1})")
            self._format_currency(ws.cell(total_row, col))
        self._style_total_row(ws, total_row, len(columns))
        self._autowidth(ws)

    def _autowidth(self, ws):
        for index, column_cells in enumerate(ws.iter_cols(1, ws.max_column), start=1):
            length = 0
            letter = get_column_letter(index)
            for cell in column_cells:
                try:
                    value = str(cell.value) if cell.value is not None else ""
                except Exception:
                    value = ""
                length = max(length, len(value))
            ws.column_dimensions[letter].width = min(max(length + 2, 14), 36)

    def _safe_sheet_name(self, workbook: Workbook, base_name: str) -> str:
        cleaned = "".join(ch for ch in base_name if ch not in '[]:*?/\\').strip() or "Account"
        candidate = cleaned[:31]
        if candidate not in workbook.sheetnames:
            return candidate
        suffix = 2
        while True:
            suffix_text = f" {suffix}"
            trimmed = cleaned[: max(1, 31 - len(suffix_text))]
            candidate = f"{trimmed}{suffix_text}"
            if candidate not in workbook.sheetnames:
                return candidate
            suffix += 1

    def _write_account_service_sheet(self, ws, account_payload: Dict[str, Any]):
        month_columns = account_payload["month_order"]
        columns = ["#", "AWS Service", *month_columns, "Total (USD)"]
        self._style_title_band(ws, f"{account_payload['account_name']} Service Billing", len(columns))
        data_available_through = account_payload.get("data_available_through")
        availability_suffix = f" • Data available through {data_available_through}" if data_available_through else ""
        ws.cell(
            2,
            1,
            f"Service-wise billing for {account_payload['account_name']} ({account_payload['account_id']}) across {account_payload['period_label']}{availability_suffix}",
        )
        ws.cell(2, 1).font = Font(italic=True, color="4F4F4F")
        self._style_table_header(ws, 3, columns)
        ws.freeze_panes = "A4"

        currency_columns = list(range(3, len(columns) + 1))
        for idx, row in enumerate(account_payload["rows"], start=4):
            ws.cell(idx, 1, row["row_number"])
            ws.cell(idx, 2, row["service"])
            for month_index, month_label in enumerate(month_columns, start=3):
                ws.cell(idx, month_index, row["monthly_totals"].get(month_label))
            ws.cell(idx, len(columns), row["overall_total"])
            for col in currency_columns:
                if ws.cell(idx, col).value is not None:
                    self._format_currency(ws.cell(idx, col))

        total_row = max(4, len(account_payload["rows"]) + 4)
        ws.cell(total_row, 1, "TOTAL")
        for col in currency_columns:
            letter = get_column_letter(col)
            ws.cell(total_row, col, f"=SUM({letter}4:{letter}{total_row - 1})")
            self._format_currency(ws.cell(total_row, col))
        self._style_total_row(ws, total_row, len(columns))
        self._autowidth(ws)

    def _write_excel(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.xlsx"
        workbook = Workbook()
        monthly_summaries = payload["preview"].get("monthly_account_summaries", {})
        if monthly_summaries:
            first_month, first_rows = next(iter(monthly_summaries.items()))
            first_ws = workbook.active
            first_ws.title = first_month
            self._write_monthly_account_sheet(first_ws, first_month, first_rows)
            for month, rows in list(monthly_summaries.items())[1:]:
                ws = workbook.create_sheet(month)
                self._write_monthly_account_sheet(ws, month, rows)
        if not monthly_summaries:
            workbook.remove(workbook.active)

        for account_payload in payload["preview"].get("service_breakdowns_by_account", {}).values():
            sheet_name = self._safe_sheet_name(workbook, account_payload["account_name"])
            ws = workbook.create_sheet(sheet_name)
            self._write_account_service_sheet(ws, account_payload)

        workbook.save(path)
        return path

    def _write_csv(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            for month, rows in payload["preview"].get("monthly_account_summaries", {}).items():
                writer.writerow([month])
                writer.writerow(["#", "Account Name", "Account Number", "Forecasted Billing ($)", "1 to 14 Billing", "15 to Month End Billing", "Total Bill for Month", "Credits", "Net Bill"])
                for row in rows:
                    writer.writerow([
                        row["row_number"],
                        row["account_name"],
                        row["account_id"],
                        row["forecasted_billing"],
                        row["first_half_billing"],
                        row["second_half_billing"],
                        row["total_bill"],
                        row["credits"],
                        row["net_total"],
                    ])
                writer.writerow([])
            writer.writerow(["Consolidated Monthly Billing Data"])
            writer.writerow(["Month", "1 to 14 Billing", "14th Date", "15 to Month End Billing", "Month End Date", "Total", "Credits", "Net Billed", "Accounts Synced"])
            for row in payload["preview"]["consolidated_rows"]:
                writer.writerow([
                    row["month"],
                    row["first_half_billing"],
                    row["first_half_cutoff"],
                    row["second_half_billing"],
                    row["second_half_cutoff"],
                    row["total"],
                    row.get("credits", 0.0),
                    row.get("net_total", 0.0),
                    row["accounts_synced"],
                ])
            writer.writerow([])
            writer.writerow(["Account Wise Billing"])
            writer.writerow(["Date", "Month", "Account Name", "Account Number", "AWS Service", "Record Type", "Daily Cost", "Month Total", "Running Total", "Notes"])
            for row in payload["preview"]["account_rows"]:
                writer.writerow([
                    row["date"],
                    row["month"],
                    row["account_name"],
                    row["account_id"],
                    row["aws_service"],
                    row.get("record_type", "Usage"),
                    row["daily_cost"],
                    row["month_total"],
                    row["running_total"],
                    row["notes"],
                ])
        return path

    def _write_json(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def _write_pdf(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.pdf"
        lines = [
            "AWS Billing Automation Report",
            f"Generated: {payload['report']['generated_at']}",
            f"Period: {payload['preview']['period']['start']} to {payload['preview']['period']['end']}",
            f"Total cost: ${payload['preview']['summary']['total_cost']:.2f}",
            "",
            "Consolidated Monthly Billing Data",
        ]
        for row in payload["preview"]["consolidated_rows"]:
            lines.append(
                f"{row['month']}: ${row['first_half_billing']:.2f} + ${row['second_half_billing']:.2f} = ${row['total']:.2f}"
            )
        lines.extend(["", "Top Accounts"])
        for row in payload["preview"]["account_totals"][:8]:
            lines.append(f"{row['account_name']}: ${row['total']:.2f}")
        path.write_bytes(self._minimal_pdf(lines))
        return path

    def _minimal_pdf(self, lines: List[str]) -> bytes:
        body = ["BT", "/F1 11 Tf", "40 780 Td"]
        first = True
        for line in lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if first:
                body.append(f"({escaped}) Tj")
                first = False
            else:
                body.append("0 -16 Td")
                body.append(f"({escaped}) Tj")
        body.append("ET")
        stream = "\n".join(body).encode("latin-1", errors="replace")
        objects = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
            b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            f"5 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1") + stream + b"\nendstream endobj\n",
        ]
        pdf = bytearray(b"%PDF-1.4\n")
        offsets = [0]
        for obj in objects:
            offsets.append(len(pdf))
            pdf.extend(obj)
        xref = len(pdf)
        pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
        pdf.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            pdf.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
        pdf.extend((f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF").encode("latin-1"))
        return bytes(pdf)

    async def create_report(
        self,
        report_name: str,
        output_format: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        accounts: Optional[List[str]] = None,
        services: Optional[List[str]] = None,
        schedule: Optional[Dict[str, Any]] = None,
        delivery: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        report_id = uuid4().hex
        created_at = datetime.utcnow().isoformat()
        job = {
            "id": report_id,
            "name": report_name,
            "type": "billing_automation",
            "format": output_format.lower(),
            "status": "queued",
            "created_at": created_at,
            "updated_at": created_at,
            "progress_pct": 0,
            "status_message": "Queued for background billing worker",
            "estimated_completion_at": None,
            "filters": {
                "start_date": start_date,
                "end_date": end_date,
                "accounts": [],
                "services": services or [],
            },
            "schedule": schedule or {},
            "delivery": delivery or {},
            "file_path": None,
            "error": None,
            "scope_mode": "all_configured_accounts",
        }
        self._jobs[report_id] = job
        self._persist_jobs()
        Thread(
            target=self._run_report_generation_job,
            args=(report_id,),
            name=f"billing-report-{report_id[:8]}",
            daemon=True,
        ).start()
        return job

    def _run_report_generation_job(self, report_id: str):
        try:
            asyncio.run(self._generate_report(report_id))
        except Exception as exc:
            logger.error("Billing report worker bootstrap failed: %s", exc, exc_info=True)
            job = self._jobs.get(report_id)
            if not job:
                return
            job["status"] = "failed"
            job["error"] = str(exc)
            job["completed_at"] = datetime.utcnow().isoformat()
            job["updated_at"] = job["completed_at"]
            self._persist_jobs()

    def _set_job_progress(
        self,
        job: Dict[str, Any],
        *,
        progress_pct: int,
        status_message: str,
        estimated_completion_at: Optional[str] = None,
    ) -> None:
        job["progress_pct"] = max(0, min(100, int(progress_pct)))
        job["status_message"] = status_message
        job["estimated_completion_at"] = estimated_completion_at
        job["updated_at"] = datetime.utcnow().isoformat()
        self._persist_jobs()

    async def _generate_report(self, report_id: str):
        job = self._job_payload(report_id)
        job["status"] = "running"
        job["started_at"] = datetime.utcnow().isoformat()
        job["updated_at"] = job["started_at"]
        job["progress_pct"] = 5
        job["status_message"] = "Preparing background workbook generation"
        self._persist_jobs()
        try:
            start, end = self._normalize_dates(
                job["filters"].get("start_date"),
                job["filters"].get("end_date"),
                default_days=120,
            )
            scope_account_ids = await self._report_scope_account_ids()
            self._set_job_progress(
                job,
                progress_pct=10,
                status_message=f"Resolved billing scope for {len(scope_account_ids)} configured account(s)",
            )

            sync_started_at = datetime.utcnow()

            def on_sync_progress(processed_days: int, total_days: int, _day: date):
                elapsed_seconds = max((datetime.utcnow() - sync_started_at).total_seconds(), 1)
                progress_pct = 15 + int((processed_days / max(total_days, 1)) * 60)
                eta_seconds = int((elapsed_seconds / processed_days) * max(total_days - processed_days, 0)) if processed_days else None
                estimated_completion = (
                    datetime.utcnow() + timedelta(seconds=eta_seconds)
                ).isoformat() if eta_seconds else None
                self._set_job_progress(
                    job,
                    progress_pct=progress_pct,
                    status_message=f"Syncing billing data: {processed_days}/{total_days} day(s) processed",
                    estimated_completion_at=estimated_completion,
                )

            await self.sync_range(
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                force=True,
                account_ids=scope_account_ids,
                services=job["filters"].get("services"),
                progress_callback=on_sync_progress,
            )
            self._set_job_progress(
                job,
                progress_pct=80,
                status_message="Building consolidated billing preview",
            )
            preview = await self.get_preview(
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                accounts=scope_account_ids,
                services=job["filters"].get("services"),
                sync_missing=False,
            )
            payload = {
                "report": {
                    "id": report_id,
                    "name": job["name"],
                    "generated_at": datetime.utcnow().isoformat(),
                },
                "preview": preview,
            }
            self._set_job_progress(
                job,
                progress_pct=92,
                status_message=f"Writing {job['format'].upper()} workbook",
            )
            fmt = job["format"]
            if fmt == "xlsx" or fmt == "excel":
                path = self._write_excel(report_id, payload)
            elif fmt == "csv":
                path = self._write_csv(report_id, payload)
            elif fmt == "pdf":
                path = self._write_pdf(report_id, payload)
            elif fmt == "json":
                path = self._write_json(report_id, payload)
            else:
                raise ValueError(f"Unsupported output format: {fmt}")

            job["status"] = "completed"
            job["file_path"] = str(path)
            job["size_bytes"] = path.stat().st_size
            job["completed_at"] = datetime.utcnow().isoformat()
            job["updated_at"] = job["completed_at"]
            job["progress_pct"] = 100
            job["status_message"] = "Workbook ready to download"
            job["estimated_completion_at"] = job["completed_at"]
            self._persist_jobs()
        except Exception as exc:
            logger.error("Billing report generation failed: %s", exc, exc_info=True)
            job["status"] = "failed"
            job["error"] = str(exc)
            job["completed_at"] = datetime.utcnow().isoformat()
            job["updated_at"] = job["completed_at"]
            job["status_message"] = "Workbook generation failed"
            self._persist_jobs()

    def _serialize_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            key: value
            for key, value in job.items()
            if key in {
                "id",
                "name",
                "type",
                "format",
                "status",
                "created_at",
                "started_at",
                "updated_at",
                "completed_at",
                "filters",
                "schedule",
                "delivery",
                "file_path",
                "size_bytes",
                "error",
                "progress_pct",
                "status_message",
                "estimated_completion_at",
                "scope_mode",
            }
        }

    async def list_reports(self) -> Dict[str, Any]:
        self._reconcile_stale_jobs()
        persisted = {item["id"]: item for item in self._load_jobs()}
        for report_id, job in self._jobs.items():
            persisted[report_id] = self._serialize_job(job)
        reports = sorted(persisted.values(), key=lambda item: item["created_at"], reverse=True)
        return {"reports": reports}

    async def get_report(self, report_id: str) -> Dict[str, Any]:
        self._reconcile_stale_jobs()
        if report_id in self._jobs:
            return self._jobs[report_id]
        for item in self._load_jobs():
            if item["id"] == report_id:
                return item
        raise KeyError("Report not found")

    async def get_schedule_config(self) -> Dict[str, Any]:
        return self._load_schedules()

    async def update_schedule_config(self, schedules: Dict[str, str]) -> Dict[str, Any]:
        current = self._load_schedules()
        current.update(schedules)
        self._save_schedules(current)
        return current


_billing_automation_service: Optional[BillingAutomationService] = None


def get_billing_automation_service() -> BillingAutomationService:
    global _billing_automation_service
    if _billing_automation_service is None:
        _billing_automation_service = BillingAutomationService()
    return _billing_automation_service
