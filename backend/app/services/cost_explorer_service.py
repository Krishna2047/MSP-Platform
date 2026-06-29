"""
Enterprise AWS cost intelligence service.

This service is intentionally built around real AWS billing APIs:
- Cost Explorer for historical spend, grouped analytics, tags, and forecasts
- AWS Budgets for budget-overrun projections
- STS for account metadata

It avoids placeholder analytics. If AWS billing APIs are unavailable for the
active account context, methods raise so the frontend can surface a truthful
error state instead of fabricated data.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import mean, median, pstdev
from typing import Any, Dict, Iterable, List, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

from app.core.config import settings
from app.core.secrets_credential_manager import get_current_msp_account_id, get_secrets_credential_manager
from app.core.workspace_context import get_workspace_context
from app.services.cache_service import get_cache_service

logger = logging.getLogger(__name__)


SUPPORTED_GROUP_BYS = {
    "service": ("DIMENSION", "SERVICE"),
    "account": ("DIMENSION", "LINKED_ACCOUNT"),
    "region": ("DIMENSION", "REGION"),
    "usage_type": ("DIMENSION", "USAGE_TYPE"),
    "record_type": ("DIMENSION", "RECORD_TYPE"),
}

TAG_DIMENSIONS = {
    "project": "Project",
    "environment": "Environment",
    "ownership": "Ownership",
    "type": "Type",
    "team": "Team",
    "cost_center": "CostCenter",
}

TAG_KEY_ALIASES = {
    "Project": ["Project", "project", "ProjectName", "project_name"],
    "Environment": ["Environment", "environment", "Env", "env"],
    "Ownership": ["Ownership", "ownership", "Owner", "owner"],
    "Type": ["Type", "type"],
    "Team": ["Team", "team"],
    "CostCenter": ["CostCenter", "costcenter", "Cost Center", "cost_center"],
}

DRILLDOWN_DIMENSIONS = {
    "service": {"type": "DIMENSION", "key": "SERVICE"},
    "account": {"type": "DIMENSION", "key": "LINKED_ACCOUNT"},
    "region": {"type": "DIMENSION", "key": "REGION"},
    "usage_type": {"type": "DIMENSION", "key": "USAGE_TYPE"},
    "record_type": {"type": "DIMENSION", "key": "RECORD_TYPE"},
    "project": {"type": "TAG", "key": "Project"},
    "environment": {"type": "TAG", "key": "Environment"},
    "ownership": {"type": "TAG", "key": "Ownership"},
    "type": {"type": "TAG", "key": "Type"},
    "team": {"type": "TAG", "key": "Team"},
    "cost_center": {"type": "TAG", "key": "CostCenter"},
}

REPORTS_DIR = Path(__file__).resolve().parents[2] / "generated_reports"


@dataclass
class FilterSet:
    start_date: str
    end_date: str
    display_end_date: Optional[str] = None
    granularity: str = "DAILY"
    accounts: Optional[List[str]] = None
    regions: Optional[List[str]] = None
    services: Optional[List[str]] = None
    usage_types: Optional[List[str]] = None
    record_types: Optional[List[str]] = None
    tags: Optional[Dict[str, List[str]]] = None


class CostExplorerService:
    def __init__(self, region: str = "us-east-1", cache_minutes: int = 60):
        self.region = region
        self.cache_minutes = cache_minutes
        self._cache = get_cache_service()
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    def _client(self, service_name: str, region_name: Optional[str] = None):
        try:
            workspace = get_workspace_context()
            current_account = workspace.get_current_account()
            current_session = workspace.get_current_session()

            # Cost pages should read from the selected configured account when a
            # live cross-account session exists, so account-local cost and tag
            # data matches the sidebar selection exactly.
            if current_account and current_account != "default" and current_session:
                return current_session.client(service_name, region_name=region_name or self.region)

            return boto3.Session().client(service_name, region_name=region_name or self.region)
        except Exception as e:
            logger.error(f"Failed to create AWS client for {service_name}: {e}")
            raise

    def _configured_account_map(self) -> Dict[str, str]:
        account_map: Dict[str, str] = {}
        try:
            msp_account_id = get_current_msp_account_id()
            account_map[msp_account_id] = f"Default MSP ({msp_account_id})"
        except Exception as exc:
            logger.warning("Failed to resolve MSP account ID for cost labels: %s", exc)

        try:
            secrets_manager = get_secrets_credential_manager()
            for account_name in secrets_manager.list_stored_accounts():
                secret_name = f"msp-credentials/{account_name}"
                response = secrets_manager._secrets_client.get_secret_value(SecretId=secret_name)
                secret_data = json.loads(response["SecretString"])
                account_id = str(secret_data.get("account_id") or "").strip()
                if not account_id:
                    continue
                display_name = str(secret_data.get("customer_name") or account_name).strip() or account_name
                account_map[account_id] = f"{display_name} ({account_id})"
        except Exception as exc:
            logger.warning("Failed to build configured account map for costs: %s", exc)
        return account_map

    def _label_account_id(self, account_id: str, account_map: Optional[Dict[str, str]] = None) -> str:
        mapping = account_map or self._configured_account_map()
        return mapping.get(account_id, account_id)

    def _cache_scope(self) -> Dict[str, str]:
        workspace = get_workspace_context()
        account_name, account_id = self._selected_account_scope()
        return {
            "scope_account_name": account_name,
            "scope_account_id": account_id,
        }

    def _cache_key(self, **kwargs) -> str:
        scoped_kwargs = {
            **self._cache_scope(),
            **kwargs,
        }
        raw = json.dumps(scoped_kwargs, sort_keys=True, default=str)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def _cache_ttl_seconds(self, func_name: str) -> int:
        if func_name in {"dashboard", "forecast", "anomalies", "drilldown", "comparison", "filter_options"}:
            return int(settings.COST_QUERY_CACHE_TTL_SECONDS or settings.CACHE_DEFAULT_TTL_SECONDS or 3600)
        return int(settings.CACHE_DEFAULT_TTL_SECONDS or 3600)

    def _get_cached_or_fetch(self, key: str, fetcher, func_name: str):
        return self._cache.get_or_set(
            "cost-explorer",
            key,
            fetcher,
            ttl_seconds=self._cache_ttl_seconds(func_name),
        )

    async def _get_cached_or_fetch_async(self, key: str, fetcher, func_name: str):
        return await asyncio.to_thread(self._get_cached_or_fetch, key, fetcher, func_name)

    def _normalize_dates(self, start_date: Optional[str], end_date: Optional[str], default_days: int = 90) -> Tuple[str, str]:
        inclusive_end = date.fromisoformat(end_date) if end_date else date.today()
        start = date.fromisoformat(start_date) if start_date else inclusive_end - timedelta(days=default_days)
        if start > inclusive_end:
            raise ValueError("start_date must be earlier than end_date")
        exclusive_end = inclusive_end + timedelta(days=1)
        return start.isoformat(), exclusive_end.isoformat()

    def _parse_list(self, value: Optional[str | List[str]]) -> Optional[List[str]]:
        if value is None:
            return None
        if isinstance(value, list):
            clean = [item.strip() for item in value if item and str(item).strip()]
            return clean or None
        clean = [part.strip() for part in value.split(",") if part.strip()]
        return clean or None

    def _selected_account_scope(self) -> Tuple[str, str]:
        workspace = get_workspace_context()
        selected_account_name = workspace.get_current_account()
        if not selected_account_name:
            return "default", "msp"

        selected_account_id = workspace.get_current_account_id()
        if selected_account_id:
            return selected_account_name, str(selected_account_id)

        try:
            secrets_manager = get_secrets_credential_manager()
            response = secrets_manager._secrets_client.get_secret_value(
                SecretId=f"msp-credentials/{selected_account_name}"
            )
            secret_data = json.loads(response["SecretString"])
            secret_account_id = str(secret_data.get("account_id") or "").strip()
            if secret_account_id:
                return selected_account_name, secret_account_id
        except Exception as exc:
            logger.warning(
                "Failed to resolve selected cost scope account ID for %s: %s",
                selected_account_name,
                exc,
            )

        return selected_account_name, "msp"

    def _implicit_scope_accounts(self) -> Optional[List[str]]:
        workspace = get_workspace_context()
        selected_account_name = workspace.get_current_account()
        if not selected_account_name or selected_account_name == "default":
            return None

        # When we have a live customer session, Cost Explorer is already scoped
        # to that exact AWS account. Adding a LINKED_ACCOUNT filter here can
        # incorrectly zero out results for standalone/customer accounts.
        if workspace.get_current_session():
            return None

        _, selected_account_id = self._selected_account_scope()
        if selected_account_id == "msp":
            return None
        return [str(selected_account_id)]

    def _parse_filters(self, start_date: Optional[str] = None, end_date: Optional[str] = None, granularity: str = "DAILY", **filter_kwargs) -> FilterSet:
        start, end = self._normalize_dates(start_date, end_date, default_days=filter_kwargs.pop("default_days", 180))
        account_filters = self._parse_list(filter_kwargs.get("accounts"))
        implicit_scope_accounts = self._implicit_scope_accounts()
        return FilterSet(
            start_date=start,
            end_date=end,
            display_end_date=end_date or (date.fromisoformat(end) - timedelta(days=1)).isoformat(),
            granularity=granularity,
            accounts=account_filters or implicit_scope_accounts,
            regions=self._parse_list(filter_kwargs.get("regions")),
            services=self._parse_list(filter_kwargs.get("services")),
            usage_types=self._parse_list(filter_kwargs.get("usage_types")),
            record_types=self._parse_list(filter_kwargs.get("record_types")),
            tags={
                "Project": self._parse_list(filter_kwargs.get("project")) or [],
                "Environment": self._parse_list(filter_kwargs.get("environment")) or [],
                "Ownership": self._parse_list(filter_kwargs.get("ownership")) or [],
                "Type": self._parse_list(filter_kwargs.get("type")) or [],
                "Team": self._parse_list(filter_kwargs.get("team")) or [],
                "CostCenter": self._parse_list(filter_kwargs.get("cost_center")) or [],
            },
        )

    def _build_filter_expression(self, filters: FilterSet) -> Optional[Dict[str, Any]]:
        expressions: List[Dict[str, Any]] = []

        def add_dimension(key: str, values: Optional[List[str]]):
            if values:
                expressions.append({"Dimensions": {"Key": key, "Values": values}})

        add_dimension("LINKED_ACCOUNT", filters.accounts)
        add_dimension("REGION", filters.regions)
        add_dimension("SERVICE", filters.services)
        add_dimension("USAGE_TYPE", filters.usage_types)
        add_dimension("RECORD_TYPE", filters.record_types)

        for tag_key, tag_values in (filters.tags or {}).items():
            if tag_values:
                expressions.append({"Tags": {"Key": tag_key, "Values": tag_values, "MatchOptions": ["EQUALS"]}})

        if not expressions:
            return None
        if len(expressions) == 1:
            return expressions[0]
        return {"And": expressions}

    def _time_period(self, filters: FilterSet) -> Dict[str, str]:
        return {"Start": filters.start_date, "End": filters.end_date}

    def _future_time_period(self, from_end_date: str, horizon_days: int) -> Dict[str, str]:
        start_dt = date.fromisoformat(from_end_date)
        end_dt = start_dt + timedelta(days=max(horizon_days, 1))
        return {"Start": start_dt.isoformat(), "End": end_dt.isoformat()}

    def _paginate_cost_and_usage(self, **kwargs) -> List[Dict[str, Any]]:
        client = self._client("ce", region_name="us-east-1")
        token = None
        results: List[Dict[str, Any]] = []
        while True:
            params = dict(kwargs)
            if token:
                params["NextPageToken"] = token
            response = client.get_cost_and_usage(**params)
            results.extend(response.get("ResultsByTime", []))
            token = response.get("NextPageToken")
            if not token:
                return results

    def _paginate_dimension_values(
        self,
        dimension: str,
        start_date: str,
        end_date: str,
        filter_expression: Optional[Dict[str, Any]] = None,
        client=None,
    ) -> List[str]:
        client = client or self._client("ce", region_name="us-east-1")
        token = None
        values: List[str] = []
        while True:
            params: Dict[str, Any] = {
                "TimePeriod": {"Start": start_date, "End": end_date},
                "Dimension": dimension,
                "SearchString": "",
            }
            if filter_expression:
                params["Filter"] = filter_expression
            if token:
                params["NextPageToken"] = token
            response = client.get_dimension_values(**params)
            values.extend([item["Value"] for item in response.get("DimensionValues", []) if item.get("Value")])
            token = response.get("NextPageToken")
            if not token:
                return sorted(set(values))

    def _get_tag_values(
        self,
        tag_key: str,
        start_date: str,
        end_date: str,
        filter_expression: Optional[Dict[str, Any]] = None,
        client=None,
    ) -> List[str]:
        client = client or self._client("ce", region_name="us-east-1")
        token = None
        values: List[str] = []
        while True:
            params: Dict[str, Any] = {
                "TimePeriod": {"Start": start_date, "End": end_date},
                "TagKey": tag_key,
                "SearchString": "",
            }
            if filter_expression:
                params["Filter"] = filter_expression
            if token:
                params["NextPageToken"] = token
            response = client.get_tags(**params)
            values.extend([item for item in response.get("Tags", []) if item])
            token = response.get("NextPageToken")
            if not token:
                return sorted(set(values))

    def _group_by_clause(self, group_by: Optional[str]) -> Optional[List[Dict[str, str]]]:
        if not group_by:
            return None
        if group_by in SUPPORTED_GROUP_BYS:
            kind, key = SUPPORTED_GROUP_BYS[group_by]
            return [{"Type": kind, "Key": key}]
        if group_by in TAG_DIMENSIONS:
            return [{"Type": "TAG", "Key": TAG_DIMENSIONS[group_by]}]
        raise ValueError(f"Unsupported group_by: {group_by}")

    def _value_from_metric(self, metric_block: Dict[str, Any], key: str = "UnblendedCost") -> float:
        block = metric_block.get(key, {})
        return float(Decimal(block.get("Amount", "0")))

    def _series_rows(self, raw_results: List[Dict[str, Any]], group_by: Optional[str] = None) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        account_map = self._configured_account_map() if group_by == "account" else None
        for entry in raw_results:
            point_date = entry["TimePeriod"]["Start"]
            if group_by:
                for group in entry.get("Groups", []):
                    metrics = group.get("Metrics", {})
                    group_value = group["Keys"][0] if group.get("Keys") else "Unspecified"
                    if group_by == "account" and group_value:
                        group_value = self._label_account_id(group_value, account_map)
                    rows.append(
                        {
                            "date": point_date,
                            "group": group_value,
                            "cost": self._value_from_metric(metrics),
                            "net_cost": self._value_from_metric(metrics, "NetUnblendedCost"),
                            "usage_quantity": self._value_from_metric(metrics, "UsageQuantity"),
                        }
                    )
            else:
                total = entry.get("Total", {})
                if total:
                    rows.append(
                        {
                            "date": point_date,
                            "cost": self._value_from_metric(total),
                            "net_cost": self._value_from_metric(total, "NetUnblendedCost"),
                            "usage_quantity": self._value_from_metric(total, "UsageQuantity"),
                        }
                    )
        return rows

    def _historical_series(self, filters: FilterSet, group_by: Optional[str] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "TimePeriod": self._time_period(filters),
            "Granularity": filters.granularity,
            "Metrics": ["UnblendedCost", "NetUnblendedCost", "UsageQuantity"],
        }
        filter_expression = self._build_filter_expression(filters)
        if filter_expression:
            params["Filter"] = filter_expression
        clause = self._group_by_clause(group_by)
        if clause:
            params["GroupBy"] = clause
        return self._series_rows(self._paginate_cost_and_usage(**params), group_by=group_by)

    def _gross_daily_series(self, filters: FilterSet) -> List[Dict[str, Any]]:
        if filters.record_types:
            return self._historical_series(filters)

        record_type_rows = self._historical_series(filters, group_by="record_type")
        excluded_record_types = {"Credit", "Refund"}
        totals: Dict[str, Dict[str, float]] = defaultdict(lambda: {"cost": 0.0, "usage_quantity": 0.0})
        for row in record_type_rows:
            if row.get("group") in excluded_record_types:
                continue
            bucket = totals[row["date"]]
            bucket["cost"] += float(row.get("cost", 0.0))
            bucket["usage_quantity"] += float(row.get("usage_quantity", 0.0))
        return [
            {
                "date": point_date,
                "cost": round(values["cost"], 2),
                "usage_quantity": round(values["usage_quantity"], 2),
            }
            for point_date, values in sorted(totals.items())
        ]

    def _normalize_tag_key(self, value: str) -> str:
        return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())

    def _resource_tag_catalog(self) -> Dict[str, List[str]]:
        workspace = get_workspace_context()
        current_session = workspace.get_current_session()
        if not current_session:
            return {}

        normalized_alias_map = {
            self._normalize_tag_key(alias): canonical
            for canonical, aliases in TAG_KEY_ALIASES.items()
            for alias in aliases
        }
        values_by_key: Dict[str, set[str]] = {canonical: set() for canonical in TAG_KEY_ALIASES}

        try:
            client = current_session.client("resourcegroupstaggingapi", region_name=self.region)
            pagination_token = ""
            page_count = 0
            while True:
                params: Dict[str, Any] = {"ResourcesPerPage": 100}
                if pagination_token:
                    params["PaginationToken"] = pagination_token
                response = client.get_resources(**params)
                for mapping in response.get("ResourceTagMappingList", []):
                    for tag in mapping.get("Tags", []):
                        canonical = normalized_alias_map.get(self._normalize_tag_key(tag.get("Key", "")))
                        value = str(tag.get("Value") or "").strip()
                        if canonical and value:
                            values_by_key[canonical].add(value)
                pagination_token = response.get("PaginationToken") or ""
                page_count += 1
                if not pagination_token or page_count >= 20:
                    break
        except Exception as exc:
            logger.warning("Resource tag discovery fallback failed: %s", exc)
            return {}

        return {
            canonical: sorted(values)
            for canonical, values in values_by_key.items()
            if values
        }

    def _bucket_rows(self, rows: List[Dict[str, Any]], bucket: str = "month", limit: Optional[int] = None) -> List[Dict[str, Any]]:
        grouped: Dict[str, float] = defaultdict(float)
        usage_grouped: Dict[str, float] = defaultdict(float)
        for row in rows:
            dt = date.fromisoformat(row["date"])
            label = dt.strftime("%Y-%m") if bucket == "month" else row["date"]
            grouped[label] += row["cost"]
            usage_grouped[label] += row.get("usage_quantity", 0.0)
        items = [
            {
                "date": key,
                "cost": round(value, 2),
                "usage_quantity": round(usage_grouped[key], 2),
            }
            for key, value in sorted(grouped.items())
        ]
        return items[-limit:] if limit else items

    def _aggregate_groups(self, rows: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
        totals: Dict[str, float] = defaultdict(float)
        for row in rows:
            totals[row["group"]] += row["cost"]
        grand_total = sum(totals.values()) or 1.0
        return [
            {
                "name": name,
                "value": round(value, 2),
                "percentage": round(value / grand_total * 100.0, 2),
            }
            for name, value in sorted(totals.items(), key=lambda item: item[1], reverse=True)[:limit]
        ]

    def _linked_accounts_for_filters(self, start_date: str, end_date: str) -> List[str]:
        accounts = self._paginate_dimension_values("LINKED_ACCOUNT", start_date, end_date)
        if accounts:
            return accounts
        fallback_accounts: List[str] = []
        try:
            current_account = self._client("sts").get_caller_identity()["Account"]
            fallback_accounts.append(current_account)
        except Exception as exc:
            logger.warning("STS account lookup failed for filter options: %s", exc)
        try:
            org_accounts = self._client("organizations").list_accounts().get("Accounts", [])
            fallback_accounts.extend(
                account["Id"]
                for account in org_accounts
                if account.get("Status") == "ACTIVE" and account.get("Id")
            )
        except Exception as exc:
            logger.warning("Organizations account lookup failed for filter options: %s", exc)
        return sorted(set(fallback_accounts))

    def _account_filter_options(self, start_date: str, end_date: str) -> List[Dict[str, str]]:
        mapping = self._configured_account_map()
        configured_ids = list(mapping.keys())
        discovered_ids = self._linked_accounts_for_filters(start_date, end_date)
        combined_ids = []
        seen: set[str] = set()
        for account_id in configured_ids + discovered_ids:
            if account_id and account_id not in seen:
                combined_ids.append(account_id)
                seen.add(account_id)
        return [
            {
                "value": account_id,
                "label": self._label_account_id(account_id, mapping),
            }
            for account_id in combined_ids
        ]

    def _record_type_breakdown(self, rows: List[Dict[str, Any]]) -> Dict[str, float]:
        totals: Dict[str, float] = defaultdict(float)
        for row in rows:
            totals[row["group"]] += row["cost"]
        return totals

    def _gross_cost_from_record_types(self, totals: Dict[str, float]) -> float:
        excluded = {"Credit", "Refund"}
        gross = sum(value for name, value in totals.items() if name not in excluded)
        return round(gross, 2)

    def _group_timeseries(self, rows: List[Dict[str, Any]], top_groups: int = 6) -> List[Dict[str, Any]]:
        totals: Dict[str, float] = defaultdict(float)
        date_groups: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for row in rows:
            totals[row["group"]] += row["cost"]
            date_groups[row["date"]][row["group"]] += row["cost"]
        chosen = [name for name, _ in sorted(totals.items(), key=lambda item: item[1], reverse=True)[:top_groups]]
        items = []
        for point_date in sorted(date_groups):
            item: Dict[str, Any] = {"date": point_date}
            other = 0.0
            for group_name, value in date_groups[point_date].items():
                if group_name in chosen:
                    item[group_name] = round(value, 2)
                else:
                    other += value
            if other:
                item["Other"] = round(other, 2)
            items.append(item)
        return items

    def _compute_delta(self, current: float, previous: float) -> Dict[str, float | str]:
        absolute = current - previous
        percentage = (absolute / previous * 100.0) if previous else (100.0 if current else 0.0)
        direction = "up" if absolute > 0 else ("down" if absolute < 0 else "stable")
        return {
            "absolute": round(absolute, 2),
            "percentage": round(percentage, 2),
            "direction": direction,
        }

    def _budget_snapshot(self) -> Dict[str, Any]:
        try:
            account_id = self._client("sts").get_caller_identity()["Account"]
            budgets = self._client("budgets", region_name="us-east-1").describe_budgets(AccountId=account_id).get("Budgets", [])
            if not budgets:
                return {"configured": False}
            monthly = next((item for item in budgets if item.get("BudgetType") == "COST"), budgets[0])
            limit = monthly.get("BudgetLimit", {})
            spent = monthly.get("CalculatedSpend", {}).get("ActualSpend", {})
            forecasted = monthly.get("CalculatedSpend", {}).get("ForecastedSpend", {})
            amount = float(limit.get("Amount", 0.0))
            return {
                "configured": True,
                "name": monthly.get("BudgetName"),
                "amount": amount,
                "unit": limit.get("Unit", "USD"),
                "time_unit": monthly.get("TimeUnit", "MONTHLY"),
                "actual_spend": float(spent.get("Amount", 0.0)),
                "forecasted_spend": float(forecasted.get("Amount", 0.0)) if forecasted else None,
            }
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if error_code == "AccessDeniedException":
                logger.info("Budget lookup skipped due to missing budgets permissions for current scope")
                return {"configured": False, "error": "access_denied"}
            logger.warning("Budget lookup failed: %s", exc)
            return {"configured": False, "error": str(exc)}
        except Exception as exc:
            logger.warning("Budget lookup failed: %s", exc)
            return {"configured": False, "error": str(exc)}

    def _monthly_projection_windows(self, predicted_daily_total: float) -> Dict[str, Any]:
        return {
            "7d": round(predicted_daily_total * 7, 2),
            "30d": round(predicted_daily_total * 30, 2),
            "90d": round(predicted_daily_total * 90, 2),
            "yearly_projection": round(predicted_daily_total * 365, 2),
        }

    def _project_budget_risk(self, predicted_total: float, budget: Dict[str, Any]) -> Dict[str, Any]:
        if not budget.get("configured"):
            return {"configured": False}
        amount = float(budget.get("amount", 0.0))
        overrun = predicted_total - amount
        return {
            "configured": True,
            "budget_name": budget.get("name"),
            "budget_amount": amount,
            "predicted_total": round(predicted_total, 2),
            "overrun_amount": round(max(overrun, 0.0), 2),
            "overrun_risk": overrun > 0,
            "variance_percentage": round((overrun / amount * 100.0), 2) if amount else 0.0,
        }

    def _diagnostics(self, error: Optional[Exception] = None, source: str = "aws-cost-explorer") -> Dict[str, Any]:
        error_code = None
        if isinstance(error, ClientError):
            error_code = error.response.get("Error", {}).get("Code")
        return {
            "source": source,
            "degraded": error is not None,
            "message": self._public_error_message(error),
            "error_code": error_code,
            "generated_at": datetime.utcnow().isoformat() + "Z",
        }

    def _public_error_message(self, error: Optional[Exception]) -> Optional[str]:
        if error is None:
            return None
        if isinstance(error, ClientError):
            code = error.response.get("Error", {}).get("Code", "")
            if code == "AccessDeniedException":
                return "Billing data is temporarily unavailable because backend billing permissions are still being initialized."
            if code in {"DataUnavailableException", "BillExpirationException"}:
                return "Billing data is not available for the selected time range yet."
            return "The billing data service is temporarily unavailable."
        message = str(error).lower()
        if "no billing data returned" in message or "no historical billing data" in message:
            return "No billing data was returned for the selected filters."
        if "start_date must be earlier than end_date" in message:
            return "Please choose a valid date range where the start date is not later than the end date."
        if "at least 14 daily data points" in message:
            return "More historical billing data is needed before anomaly detection can run."
        if "unsupported" in message:
            return "One of the requested analytics options is not supported."
        return "Billing data is temporarily unavailable."

    def _empty_filter_options(self, error: Optional[Exception] = None) -> Dict[str, Any]:
        return {
            "accounts": [],
            "account_options": [],
            "regions": [],
            "services": [],
            "usage_types": [],
            "record_types": [],
            "project": [],
            "environment": [],
            "ownership": [],
            "type": [],
            "team": [],
            "cost_center": [],
            "presets": [
                {"id": "last-7", "label": "Last 7 days"},
                {"id": "last-30", "label": "Last 30 days"},
                {"id": "last-90", "label": "Last 90 days"},
                {"id": "month-to-date", "label": "Month to date"},
            ],
            "comparison_dimensions": list(SUPPORTED_GROUP_BYS.keys()),
            "drilldown_dimensions": list(DRILLDOWN_DIMENSIONS.keys()),
            "diagnostics": self._diagnostics(error, source="aws-cost-explorer-filter-options"),
        }

    def _empty_dashboard_data(self, start_date: Optional[str] = None, end_date: Optional[str] = None, error: Optional[Exception] = None) -> Dict[str, Any]:
        start, end = self._normalize_dates(start_date, end_date, default_days=180)
        diagnostics = self._diagnostics(error, source="aws-cost-explorer-dashboard")
        return {
            "summary": {
                "total_cost": 0.0,
                "net_cost": 0.0,
                "credits_applied": 0.0,
                "cost_basis": "gross-before-credits",
                "average_daily": 0.0,
                "change": {"absolute": 0.0, "percentage": 0.0, "direction": "stable"},
                "trend": "stable",
                "period": {"start": start, "end": end_date or (date.fromisoformat(end) - timedelta(days=1)).isoformat()},
                "budget": {"configured": False},
                "source": diagnostics["source"],
            },
            "timeseries": [],
            "monthly_timeseries": [],
            "stacked_timeseries": {"service": [], "account": [], "region": []},
            "by_service": [],
            "by_account": [],
            "by_region": [],
            "by_usage_type": [],
            "by_record_type": [],
            "by_environment": [],
            "by_team": [],
            "budget_vs_actual": {
                "budget_amount": None,
                "actual_total": 0.0,
                "net_total": 0.0,
                "credits_applied": 0.0,
                "forecasted_budget_spend": None,
                "variance": None,
            },
            "insights": [],
            "diagnostics": diagnostics,
        }

    def _empty_forecast(
        self,
        horizon_days: int,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        group_by: Optional[str] = None,
        error: Optional[Exception] = None,
    ) -> Dict[str, Any]:
        _, end = self._normalize_dates(start_date, end_date, default_days=180)
        forecast_dates = self._forecast_dates(end, horizon_days)
        diagnostics = self._diagnostics(error, source="aws-cost-explorer-forecast")
        base: Dict[str, Any] = {
            "source": diagnostics["source"],
            "forecast_horizon_days": horizon_days,
            "confidence_score": 0.0,
            "predicted_total": 0.0,
            "aws_total_forecast": None,
            "aws_forecast_meta": None,
            "projection_windows": {"7d": 0.0, "30d": 0.0, "90d": 0.0, "yearly_projection": 0.0},
            "model_metadata": {
                "method": "unavailable",
                "window_days": 0,
                "daily_average": 0.0,
                "trend_slope": 0.0,
                "weekly_seasonality_strength": 0.0,
                "mape": 0.0,
                "confidence_score": 0.0,
            },
            "budget_projection": {"configured": False},
            "diagnostics": diagnostics,
        }
        if group_by:
            base["group_by"] = group_by
            base["series"] = []
            return base
        base["points"] = [{"date": point_date, "forecast": 0.0, "lower": 0.0, "upper": 0.0} for point_date in forecast_dates]
        return base

    def _empty_anomalies(self, error: Optional[Exception] = None) -> Dict[str, Any]:
        return {
            "summary": {"count": 0, "critical": 0, "high": 0, "medium": 0, "baseline_average": 0.0},
            "timeline": [],
            "anomalies": [],
            "source": "aws-cost-explorer-anomalies",
            "diagnostics": self._diagnostics(error, source="aws-cost-explorer-anomalies"),
        }

    def _empty_drilldown(self, path: Optional[str] = None, error: Optional[Exception] = None) -> Dict[str, Any]:
        requested_path = [segment.strip() for segment in (path or "service,account,region").split(",") if segment.strip()]
        return {
            "path": requested_path,
            "nodes": [],
            "links": [],
            "treemap": [],
            "table": [],
            "breadcrumbs": [{"id": item, "label": item.replace("_", " ").title()} for item in requested_path],
            "diagnostics": self._diagnostics(error, source="aws-cost-explorer-drilldown"),
        }

    def _empty_comparison(
        self,
        compare_by: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        error: Optional[Exception] = None,
    ) -> Dict[str, Any]:
        start, end = self._normalize_dates(start_date, end_date, default_days=30)
        start_dt = date.fromisoformat(start)
        end_dt = date.fromisoformat(end)
        span_days = max(1, (end_dt - start_dt).days)
        previous_start = (start_dt - timedelta(days=span_days)).isoformat()
        return {
            "compare_by": compare_by,
            "current_period": {"start": start, "end": end_date or (end_dt - timedelta(days=1)).isoformat()},
            "previous_period": {"start": previous_start, "end": (start_dt - timedelta(days=1)).isoformat()},
            "items": [],
            "waterfall": [],
            "summary": {"current_total": 0.0, "previous_total": 0.0, "delta_total": 0.0},
            "diagnostics": self._diagnostics(error, source="aws-cost-explorer-comparison"),
        }

    def _ensemble_forecast(self, values: List[float], horizon: int) -> Tuple[List[float], List[Tuple[float, float]], Dict[str, Any]]:
        if not values:
            raise ValueError("Forecast requires historical values")

        usable = values[-min(len(values), 120):]
        window = min(max(7, len(usable) // 5), 21, len(usable))
        recent = usable[-window:]
        moving_average = mean(recent)
        x_vals = list(range(len(usable)))
        x_mean = mean(x_vals)
        y_mean = mean(usable)
        denominator = sum((x - x_mean) ** 2 for x in x_vals) or 1.0
        slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(x_vals, usable)) / denominator
        weekly_pattern = [mean(usable[idx::7]) for idx in range(min(7, len(usable)))]
        if len(weekly_pattern) < 7:
            weekly_pattern = [(usable[-1] if usable else 0.0)] * 7

        fitted: List[float] = []
        for idx, value in enumerate(usable):
            seasonal = weekly_pattern[idx % 7] - mean(weekly_pattern)
            trend_line = y_mean + slope * (idx - x_mean)
            fitted.append(max(trend_line * 0.55 + moving_average * 0.45 + seasonal * 0.35, 0.0))

        residuals = [actual - fit for actual, fit in zip(usable, fitted)]
        sigma = pstdev(residuals) if len(residuals) > 1 else max(moving_average * 0.08, 1.0)
        forecasts: List[float] = []
        bands: List[Tuple[float, float]] = []
        base_index = len(usable)
        seasonal_mean = mean(weekly_pattern)
        for step in range(1, horizon + 1):
            idx = base_index + step - 1
            seasonal = weekly_pattern[idx % 7] - seasonal_mean
            trend_line = y_mean + slope * (idx - x_mean)
            projected = max(trend_line * 0.55 + moving_average * 0.45 + seasonal * 0.35, 0.0)
            forecasts.append(round(projected, 2))
            interval = sigma * math.sqrt(step) * 1.28
            bands.append((round(max(projected - interval, 0.0), 2), round(projected + interval, 2)))

        mape_samples = []
        for actual, fit in zip(usable[-min(len(usable), 30):], fitted[-min(len(fitted), 30):]):
            if actual > 0:
                mape_samples.append(abs(actual - fit) / actual)
        mape = mean(mape_samples) if mape_samples else 0.25
        confidence_score = max(0.3, min(0.97, 1 - mape))
        metadata = {
            "method": "ensemble-trend-seasonality",
            "window_days": window,
            "daily_average": round(moving_average, 2),
            "trend_slope": round(slope, 4),
            "weekly_seasonality_strength": round(max(weekly_pattern) - min(weekly_pattern), 2),
            "mape": round(mape, 4),
            "confidence_score": round(confidence_score, 2),
        }
        return forecasts, bands, metadata

    def _forecast_dates(self, start_from: str, horizon: int) -> List[str]:
        first = date.fromisoformat(start_from)
        return [(first + timedelta(days=offset)).isoformat() for offset in range(1, horizon + 1)]

    def _comparison_waterfall(self, items: List[Dict[str, Any]], limit: int = 10) -> List[Dict[str, Any]]:
        running = 0.0
        waterfall = []
        for item in items[:limit]:
            start_value = running
            running += item["delta"]
            waterfall.append(
                {
                    "name": item["name"],
                    "baseline": round(start_value, 2),
                    "delta": round(item["delta"], 2),
                    "total": round(running, 2),
                    "direction": item["direction"],
                }
            )
        return waterfall

    def _periodic_baselines(self, rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
        baselines: Dict[str, Dict[str, float]] = {}
        for idx, row in enumerate(rows):
            dt = date.fromisoformat(row["date"])
            lookback = rows[max(0, idx - 28):idx]
            weekday_values = [item["cost"] for item in lookback if date.fromisoformat(item["date"]).weekday() == dt.weekday()]
            cohort = weekday_values or [item["cost"] for item in lookback] or [row["cost"]]
            med = median(cohort)
            mad = median([abs(value - med) for value in cohort]) if cohort else 0.0
            sigma = pstdev(cohort) if len(cohort) > 1 else max(med * 0.08, 1.0)
            baselines[row["date"]] = {
                "median": med,
                "mad": max(mad, 1.0),
                "sigma": max(sigma, 1.0),
                "sample_size": len(cohort),
            }
        return baselines

    def _rank_root_causes(self, grouped_rows: List[Dict[str, Any]], point_date: str, label: str) -> List[Dict[str, Any]]:
        grouped: Dict[str, float] = defaultdict(float)
        for row in grouped_rows:
            if row["date"] == point_date:
                grouped[row["group"]] += row["cost"]
        return [
            {"name": name, "cost": round(value, 2), "dimension": label}
            for name, value in sorted(grouped.items(), key=lambda item: item[1], reverse=True)[:3]
        ]

    async def get_filter_options(self, start_date: Optional[str], end_date: Optional[str], **filter_kwargs) -> Dict[str, Any]:
        try:
            start, end = self._normalize_dates(start_date, end_date, default_days=180)
            scoped_filters = self._parse_filters(
                start_date=start_date,
                end_date=end_date,
                default_days=180,
                **filter_kwargs,
            )
            cache_key = self._cache_key(
                func="filter_options",
                start=start,
                end=end,
                granularity=scoped_filters.granularity,
                accounts=scoped_filters.accounts,
                regions=scoped_filters.regions,
                services=scoped_filters.services,
                usage_types=scoped_filters.usage_types,
                record_types=scoped_filters.record_types,
                tags=scoped_filters.tags,
            )
            filter_expression = self._build_filter_expression(scoped_filters)

            def fetch():
                diagnostics = self._diagnostics(source="aws-cost-explorer-filter-options")
                account_options = self._account_filter_options(start, end)
                workspace = get_workspace_context()
                using_selected_customer_session = bool(workspace.get_current_account_id())
                ce_client = self._client("ce", region_name="us-east-1")
                fetchers = {
                    "regions": lambda: self._paginate_dimension_values("REGION", start, end, filter_expression, client=ce_client),
                    "services": lambda: self._paginate_dimension_values("SERVICE", start, end, filter_expression, client=ce_client),
                    "usage_types": lambda: self._paginate_dimension_values("USAGE_TYPE", start, end, filter_expression, client=ce_client),
                    "record_types": lambda: self._paginate_dimension_values("RECORD_TYPE", start, end, filter_expression, client=ce_client),
                    "project": lambda: self._get_tag_values("Project", start, end, filter_expression, client=ce_client),
                    "environment": lambda: self._get_tag_values("Environment", start, end, filter_expression, client=ce_client),
                    "ownership": lambda: self._get_tag_values("Ownership", start, end, filter_expression, client=ce_client),
                    "type": lambda: self._get_tag_values("Type", start, end, filter_expression, client=ce_client),
                    "team": lambda: self._get_tag_values("Team", start, end, filter_expression, client=ce_client),
                    "cost_center": lambda: self._get_tag_values("CostCenter", start, end, filter_expression, client=ce_client),
                }
                results: Dict[str, Any] = {}
                max_workers = min(len(fetchers), 8)
                with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = {name: executor.submit(fetcher) for name, fetcher in fetchers.items()}
                    for name, future in futures.items():
                        results[name] = future.result()

                resource_tag_catalog = self._resource_tag_catalog()
                tag_field_map = {
                    "project": "Project",
                    "environment": "Environment",
                    "ownership": "Ownership",
                    "type": "Type",
                    "team": "Team",
                    "cost_center": "CostCenter",
                }
                for result_key, canonical_key in tag_field_map.items():
                    resource_values = resource_tag_catalog.get(canonical_key, [])
                    ce_values = results.get(result_key, []) or []
                    merged_values = sorted(set(ce_values) | set(resource_values))
                    if merged_values:
                        results[result_key] = merged_values

                logger.info(
                    "Cost filter options resolved for scope=%s selected_session=%s tags=%s",
                    self._selected_account_scope(),
                    using_selected_customer_session,
                    {
                        "project": len(results.get("project", []) or []),
                        "environment": len(results.get("environment", []) or []),
                        "ownership": len(results.get("ownership", []) or []),
                        "type": len(results.get("type", []) or []),
                        "team": len(results.get("team", []) or []),
                        "cost_center": len(results.get("cost_center", []) or []),
                    },
                )
                return {
                    "accounts": [item["value"] for item in account_options],
                    "account_options": account_options,
                    **results,
                    "presets": [
                        {"id": "last-7", "label": "Last 7 days"},
                        {"id": "last-30", "label": "Last 30 days"},
                        {"id": "last-90", "label": "Last 90 days"},
                        {"id": "month-to-date", "label": "Month to date"},
                    ],
                    "comparison_dimensions": list(SUPPORTED_GROUP_BYS.keys()),
                    "drilldown_dimensions": list(DRILLDOWN_DIMENSIONS.keys()),
                    "diagnostics": diagnostics,
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "filter_options")
        except Exception as e:
            logger.warning("AWS filter options API failed: %s", e)
            return self._empty_filter_options(e)

    async def prewarm_default_views(self, start_date: Optional[str] = None, end_date: Optional[str] = None, **filter_kwargs) -> None:
        try:
            await asyncio.gather(
                self.get_filter_options(start_date, end_date, accounts=filter_kwargs.get("accounts")),
                self.get_forecast(7, start_date=start_date, end_date=end_date, **filter_kwargs),
                self.get_forecast(30, start_date=start_date, end_date=end_date, **filter_kwargs),
                self.get_forecast(90, start_date=start_date, end_date=end_date, **filter_kwargs),
                self.get_drilldown(start_date=start_date, end_date=end_date, path="service,account,region", **filter_kwargs),
                return_exceptions=True,
            )
        except Exception as exc:
            logger.info("Cost view prewarm skipped: %s", exc)

    async def get_dashboard_data(self, start_date: Optional[str] = None, end_date: Optional[str] = None, **filter_kwargs) -> Dict[str, Any]:
        try:
            filters = self._parse_filters(start_date=start_date, end_date=end_date, default_days=180, **filter_kwargs)
            cache_key = self._cache_key(func="dashboard", **filters.__dict__)

            def fetch():
                diagnostics = self._diagnostics(source="aws-cost-explorer-dashboard")
                daily_series = self._gross_daily_series(filters)
                if not daily_series:
                    return self._empty_dashboard_data(filters.start_date, filters.display_end_date)

                raw_daily_series = self._historical_series(filters)
                service_rows = self._historical_series(filters, group_by="service")
                account_rows = self._historical_series(filters, group_by="account")
                region_rows = self._historical_series(filters, group_by="region")
                record_type_rows = self._historical_series(filters, group_by="record_type")
                month_series = self._bucket_rows(daily_series, bucket="month")

                net_total_cost = round(sum(item.get("net_cost", item["cost"]) for item in raw_daily_series), 2)
                record_type_totals = self._record_type_breakdown(record_type_rows)
                total_cost = (
                    self._gross_cost_from_record_types(record_type_totals)
                    if not filters.record_types
                    else round(sum(item["cost"] for item in daily_series), 2)
                )
                credits_applied = round(max(total_cost - net_total_cost, 0.0), 2)
                average_daily = round(total_cost / max(len(daily_series), 1), 2)
                midpoint = max(1, len(daily_series) // 2)
                current_period = sum(item["cost"] for item in daily_series[midpoint:])
                previous_period = sum(item["cost"] for item in daily_series[:midpoint])
                change = self._compute_delta(current_period, previous_period)
                budget = self._budget_snapshot()

                return {
                    "summary": {
                        "total_cost": total_cost,
                        "net_cost": net_total_cost,
                        "credits_applied": credits_applied,
                        "cost_basis": "gross-before-credits" if not filters.record_types else "filtered-selection",
                        "average_daily": average_daily,
                        "change": change,
                        "trend": change["direction"],
                        "period": {"start": filters.start_date, "end": filters.display_end_date or filters.end_date},
                        "budget": budget,
                        "source": "aws-cost-explorer",
                    },
                    "timeseries": daily_series,
                    "monthly_timeseries": month_series,
                    "stacked_timeseries": {
                        "service": self._group_timeseries(service_rows),
                        "account": self._group_timeseries(account_rows),
                        "region": self._group_timeseries(region_rows),
                    },
                    "by_service": self._aggregate_groups(service_rows, limit=10),
                    "by_account": self._aggregate_groups(account_rows, limit=10),
                    "by_region": self._aggregate_groups(region_rows, limit=10),
                    "by_usage_type": [],
                    "by_record_type": self._aggregate_groups(record_type_rows, limit=10),
                    "by_environment": [],
                    "by_team": [],
                    "budget_vs_actual": {
                        "budget_amount": budget.get("amount"),
                        "actual_total": total_cost,
                        "net_total": net_total_cost,
                        "credits_applied": credits_applied,
                        "forecasted_budget_spend": budget.get("forecasted_spend"),
                        "variance": round(total_cost - float(budget.get("amount", 0.0)), 2) if budget.get("configured") else None,
                    },
                    "insights": [
                        {
                            "title": "Largest service",
                            "value": (self._aggregate_groups(service_rows, limit=1) or [{"name": "N/A", "value": 0.0}])[0],
                        },
                        {
                            "title": "Largest account",
                            "value": (self._aggregate_groups(account_rows, limit=1) or [{"name": "N/A", "value": 0.0}])[0],
                        },
                    ],
                    "diagnostics": diagnostics,
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "dashboard")
        except Exception as e:
            logger.warning("AWS Cost Explorer analytics failed: %s", e)
            return self._empty_dashboard_data(start_date, end_date, e)

    async def get_forecast(self, horizon_days: int = 30, start_date: Optional[str] = None, end_date: Optional[str] = None, group_by: Optional[str] = None, **filter_kwargs) -> Dict[str, Any]:
        try:
            filters = self._parse_filters(start_date=start_date, end_date=end_date, default_days=180, **filter_kwargs)
            cache_key = self._cache_key(func="forecast", horizon_days=horizon_days, group_by=group_by, **filters.__dict__)

            def fetch():
                diagnostics = self._diagnostics(source="aws-cost-explorer-and-ensemble-statistical")
                ce_client = self._client("ce", region_name="us-east-1")
                filter_expression = self._build_filter_expression(filters)
                aws_forecast_total = None
                aws_forecast_meta = None
                try:
                    forecast_params: Dict[str, Any] = {
                        "TimePeriod": self._future_time_period(filters.end_date, horizon_days),
                        "Metric": "UNBLENDED_COST",
                        "Granularity": "DAILY",
                        "PredictionIntervalLevel": 80,
                    }
                    if filter_expression:
                        forecast_params["Filter"] = filter_expression
                    ce_forecast = ce_client.get_cost_forecast(**forecast_params)
                    total_block = ce_forecast.get("Total") or {}
                    aws_forecast_total = float(Decimal(total_block.get("Amount", "0")))

                    forecast_points = ce_forecast.get("ForecastResultsByTime") or []
                    if forecast_points:
                        mean_values = [
                            float(Decimal(point.get("MeanValue", "0")))
                            for point in forecast_points
                            if point.get("MeanValue") is not None
                        ]
                        lower_bounds = [
                            float(Decimal(point.get("PredictionIntervalLowerBound", "0")))
                            for point in forecast_points
                            if point.get("PredictionIntervalLowerBound") is not None
                        ]
                        upper_bounds = [
                            float(Decimal(point.get("PredictionIntervalUpperBound", "0")))
                            for point in forecast_points
                            if point.get("PredictionIntervalUpperBound") is not None
                        ]
                        aws_forecast_meta = {
                            "mean_value": round(sum(mean_values) / max(len(mean_values), 1), 2),
                            "prediction_interval_lower_bound": round(sum(lower_bounds), 2) if lower_bounds else 0.0,
                            "prediction_interval_upper_bound": round(sum(upper_bounds), 2) if upper_bounds else 0.0,
                        }
                except Exception as exc:
                    logger.warning("AWS native forecast unavailable: %s", exc)

                raw_rows = self._historical_series(filters, group_by=group_by) if group_by else self._gross_daily_series(filters)
                if not raw_rows:
                    return self._empty_forecast(horizon_days, filters.start_date, filters.display_end_date, group_by=group_by)

                forecast_dates = self._forecast_dates(filters.end_date, horizon_days)
                budget = self._budget_snapshot()

                if group_by:
                    grouped_values: Dict[str, List[float]] = defaultdict(list)
                    for row in raw_rows:
                        grouped_values[row["group"]].append(row["cost"])
                    series = []
                    total = 0.0
                    for group_name, values in sorted(grouped_values.items(), key=lambda item: sum(item[1]), reverse=True)[:8]:
                        preds, bands, meta = self._ensemble_forecast(values, horizon_days)
                        predicted_total = round(sum(preds), 2)
                        total += predicted_total
                        series.append(
                            {
                                "group": group_name,
                                "confidence_score": meta["confidence_score"],
                                "predicted_total": predicted_total,
                                "projection_windows": self._monthly_projection_windows(predicted_total / max(horizon_days, 1)),
                                "model_metadata": meta,
                                "points": [
                                    {
                                        "date": forecast_dates[idx],
                                        "forecast": preds[idx],
                                        "lower": bands[idx][0],
                                        "upper": bands[idx][1],
                                    }
                                    for idx in range(horizon_days)
                                ],
                            }
                        )
                    return {
                        "source": "aws-cost-explorer-and-ensemble-statistical",
                        "group_by": group_by,
                        "forecast_horizon_days": horizon_days,
                        "predicted_total": round(total, 2),
                        "budget_projection": self._project_budget_risk(total, budget),
                        "aws_total_forecast": aws_forecast_total,
                        "aws_forecast_meta": aws_forecast_meta,
                        "series": series,
                        "diagnostics": diagnostics,
                    }

                values = [row["cost"] for row in raw_rows]
                preds, bands, meta = self._ensemble_forecast(values, horizon_days)
                predicted_total = round(sum(preds), 2)
                confidence = meta["confidence_score"]
                return {
                    "source": "aws-cost-explorer-and-ensemble-statistical",
                    "forecast_horizon_days": horizon_days,
                    "confidence_score": confidence,
                    "predicted_total": predicted_total,
                    "projection_windows": self._monthly_projection_windows(predicted_total / max(horizon_days, 1)),
                    "model_metadata": meta,
                    "aws_total_forecast": aws_forecast_total,
                    "aws_forecast_meta": aws_forecast_meta,
                    "budget_projection": self._project_budget_risk(predicted_total, budget),
                    "diagnostics": diagnostics,
                    "points": [
                        {
                            "date": forecast_dates[idx],
                            "forecast": preds[idx],
                            "lower": bands[idx][0],
                            "upper": bands[idx][1],
                        }
                        for idx in range(horizon_days)
                    ],
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "forecast")
        except Exception as e:
            logger.warning("AWS forecast API failed: %s", e)
            return self._empty_forecast(horizon_days, start_date, end_date, group_by=group_by, error=e)

    async def get_anomalies(self, start_date: Optional[str] = None, end_date: Optional[str] = None, severity: Optional[str] = None, **filter_kwargs) -> Dict[str, Any]:
        try:
            filters = self._parse_filters(start_date=start_date, end_date=end_date, default_days=120, **filter_kwargs)
            cache_key = self._cache_key(func="anomalies", severity=severity, **filters.__dict__)

            def fetch():
                diagnostics = self._diagnostics(source="rolling-weekday-baseline-statistics")
                rows = self._gross_daily_series(filters)
                if len(rows) < 14:
                    return self._empty_anomalies()

                service_rows = self._historical_series(filters, group_by="service")
                account_rows = self._historical_series(filters, group_by="account")
                region_rows = self._historical_series(filters, group_by="region")
                baselines = self._periodic_baselines(rows)
                anomalies: List[Dict[str, Any]] = []

                for row in rows:
                    baseline = baselines[row["date"]]
                    expected = baseline["median"]
                    sigma = baseline["sigma"]
                    mad = baseline["mad"]
                    delta = row["cost"] - expected
                    growth = ((delta / expected) * 100.0) if expected else 0.0
                    z_score = delta / sigma if sigma else 0.0
                    robust_z = 0.6745 * delta / mad if mad else 0.0
                    if z_score < 2.0 and robust_z < 2.5 and growth < 25.0:
                        continue

                    anomaly_severity = "critical" if z_score >= 3.75 or robust_z >= 4.5 or growth >= 80 else ("high" if z_score >= 3 or robust_z >= 3.5 or growth >= 50 else "medium")
                    if severity and anomaly_severity != severity.lower():
                        continue
                    confidence = min(0.99, max(0.55, (abs(z_score) + abs(robust_z)) / 8))
                    anomalies.append(
                        {
                            "date": row["date"],
                            "actual_cost": round(row["cost"], 2),
                            "expected_cost": round(expected, 2),
                            "delta": round(delta, 2),
                            "growth_percentage": round(growth, 2),
                            "z_score": round(z_score, 2),
                            "robust_z_score": round(robust_z, 2),
                            "severity": anomaly_severity,
                            "confidence_score": round(confidence, 2),
                            "baseline_sample_size": baseline["sample_size"],
                            "root_causes": (
                                self._rank_root_causes(service_rows, row["date"], "service")
                                + self._rank_root_causes(account_rows, row["date"], "account")
                                + self._rank_root_causes(region_rows, row["date"], "region")
                            )[:6],
                        }
                    )

                anomalies.sort(key=lambda item: ("critical", "high", "medium").index(item["severity"]) if item["severity"] in {"critical", "high", "medium"} else 9)
                anomalies = sorted(anomalies, key=lambda item: (("critical", "high", "medium").index(item["severity"]), -item["delta"]))
                return {
                    "summary": {
                        "count": len(anomalies),
                        "critical": sum(1 for item in anomalies if item["severity"] == "critical"),
                        "high": sum(1 for item in anomalies if item["severity"] == "high"),
                        "medium": sum(1 for item in anomalies if item["severity"] == "medium"),
                        "baseline_average": round(mean([row["cost"] for row in rows]), 2),
                    },
                    "timeline": [{"date": item["date"], "severity": item["severity"], "delta": item["delta"]} for item in anomalies],
                    "anomalies": anomalies,
                    "source": "rolling-weekday-baseline-statistics",
                    "diagnostics": diagnostics,
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "anomalies")
        except Exception as e:
            logger.warning("AWS anomalies API failed: %s", e)
            return self._empty_anomalies(e)

    async def get_drilldown(self, start_date: Optional[str] = None, end_date: Optional[str] = None, path: Optional[str] = None, **filter_kwargs) -> Dict[str, Any]:
        try:
            filters = self._parse_filters(start_date=start_date, end_date=end_date, granularity="MONTHLY", default_days=90, **filter_kwargs)
            requested_path = [segment.strip() for segment in (path or "service,account,region").split(",") if segment.strip()]
            invalid = [segment for segment in requested_path if segment not in DRILLDOWN_DIMENSIONS]
            if invalid:
                raise ValueError(f"Unsupported drill-down dimensions: {', '.join(invalid)}")
            cache_key = self._cache_key(func="drilldown", path=requested_path, **filters.__dict__)

            def fetch():
                diagnostics = self._diagnostics(source="aws-cost-explorer-drilldown")
                params: Dict[str, Any] = {
                    "TimePeriod": self._time_period(filters),
                    "Granularity": "MONTHLY",
                    "Metrics": ["UnblendedCost"],
                    "GroupBy": [{"Type": DRILLDOWN_DIMENSIONS[item]["type"], "Key": DRILLDOWN_DIMENSIONS[item]["key"]} for item in requested_path[:3]],
                }
                filter_expression = self._build_filter_expression(filters)
                if filter_expression:
                    params["Filter"] = filter_expression
                raw = self._paginate_cost_and_usage(**params)

                node_totals: Dict[str, float] = defaultdict(float)
                links: Dict[Tuple[str, str], float] = defaultdict(float)
                treemap_children: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
                rows: List[Dict[str, Any]] = []

                for period in raw:
                    period_start = period["TimePeriod"]["Start"]
                    for group in period.get("Groups", []):
                        keys = group.get("Keys", [])
                        if not keys:
                            continue
                        cost = self._value_from_metric(group["Metrics"])
                        row = {"date": period_start, "cost": round(cost, 2)}
                        for idx, key in enumerate(keys[: len(requested_path)]):
                            label = requested_path[idx]
                            value = key or "Unspecified"
                            if label == "account" and value != "Unspecified":
                                value = self._label_account_id(value)
                            row[label] = value
                            node_totals[value] += cost
                            if idx > 0:
                                links[(keys[idx - 1] or "Unspecified", value)] += cost
                            if idx == 0 and len(keys) > 1:
                                treemap_children[value][keys[1] or "Unspecified"] += cost
                        rows.append(row)

                nodes = [{"name": name, "value": round(value, 2)} for name, value in sorted(node_totals.items(), key=lambda item: item[1], reverse=True)]
                sankey_links = [{"source": src, "target": dst, "value": round(value, 2)} for (src, dst), value in sorted(links.items(), key=lambda item: item[1], reverse=True)]
                treemap = [
                    {
                        "name": parent,
                        "children": [{"name": child, "size": round(value, 2)} for child, value in sorted(children.items(), key=lambda item: item[1], reverse=True)],
                    }
                    for parent, children in sorted(treemap_children.items(), key=lambda item: sum(item[1].values()), reverse=True)
                ]
                return {
                    "path": requested_path,
                    "nodes": nodes,
                    "links": sankey_links,
                    "treemap": treemap,
                    "table": rows[:200],
                    "breadcrumbs": [{"id": item, "label": item.replace("_", " ").title()} for item in requested_path],
                    "diagnostics": diagnostics,
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "drilldown")
        except Exception as e:
            logger.warning("AWS drilldown API failed: %s", e)
            return self._empty_drilldown(path, e)

    async def get_comparison(self, start_date: Optional[str] = None, end_date: Optional[str] = None, compare_by: str = "service", **filter_kwargs) -> Dict[str, Any]:
        try:
            if compare_by not in SUPPORTED_GROUP_BYS and compare_by not in TAG_DIMENSIONS:
                raise ValueError(f"Unsupported comparison dimension: {compare_by}")

            filters = self._parse_filters(start_date=start_date, end_date=end_date, granularity="DAILY", default_days=30, **filter_kwargs)
            start_dt = date.fromisoformat(filters.start_date)
            end_dt = date.fromisoformat(filters.end_date)
            span_days = (end_dt - start_dt).days
            previous_start = (start_dt - timedelta(days=span_days)).isoformat()
            previous_end = filters.start_date

            current_filters = filters
            previous_filters = FilterSet(**{**filters.__dict__, "start_date": previous_start, "end_date": previous_end})
            cache_key = self._cache_key(func="comparison", compare_by=compare_by, current=current_filters.__dict__, previous=previous_filters.__dict__)

            def fetch():
                diagnostics = self._diagnostics(source="aws-cost-explorer-comparison")
                current_rows = self._historical_series(current_filters, group_by=compare_by)
                previous_rows = self._historical_series(previous_filters, group_by=compare_by)
                current_totals: Dict[str, float] = defaultdict(float)
                previous_totals: Dict[str, float] = defaultdict(float)
                for row in current_rows:
                    current_totals[row["group"]] += row["cost"]
                for row in previous_rows:
                    previous_totals[row["group"]] += row["cost"]

                items = []
                for name in sorted(set(current_totals) | set(previous_totals)):
                    current_value = round(current_totals.get(name, 0.0), 2)
                    previous_value = round(previous_totals.get(name, 0.0), 2)
                    delta = self._compute_delta(current_value, previous_value)
                    items.append(
                        {
                            "name": name,
                            "current": current_value,
                            "previous": previous_value,
                            "delta": delta["absolute"],
                            "delta_percentage": delta["percentage"],
                            "direction": delta["direction"],
                        }
                    )
                items.sort(key=lambda item: abs(item["delta"]), reverse=True)
                return {
                    "compare_by": compare_by,
                    "current_period": {"start": filters.start_date, "end": filters.display_end_date or (date.fromisoformat(filters.end_date) - timedelta(days=1)).isoformat()},
                    "previous_period": {"start": previous_start, "end": (date.fromisoformat(previous_end) - timedelta(days=1)).isoformat()},
                    "items": items,
                    "waterfall": self._comparison_waterfall(items),
                    "summary": {
                        "current_total": round(sum(current_totals.values()), 2),
                        "previous_total": round(sum(previous_totals.values()), 2),
                        "delta_total": round(sum(current_totals.values()) - sum(previous_totals.values()), 2),
                    },
                    "diagnostics": diagnostics,
                }

            return await self._get_cached_or_fetch_async(cache_key, fetch, "comparison")
        except Exception as e:
            logger.warning("AWS comparison API failed: %s", e)
            return self._empty_comparison(compare_by, start_date, end_date, e)

    async def get_cost_summary(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> Dict[str, Any]:
        dashboard = await self.get_dashboard_data(start_date=start_date, end_date=end_date)
        month_like_average = dashboard["summary"]["average_daily"] * 30
        return {
            "summary": {
                "total_cost": dashboard["summary"]["total_cost"],
                "average_monthly": round(month_like_average, 2),
                "month_over_month_change": dashboard["summary"]["change"]["percentage"],
                "trend": dashboard["summary"]["trend"],
                "period": dashboard["summary"]["period"],
                "budget": dashboard["summary"]["budget"],
            },
            "monthly_costs": {
                "monthly_data": dashboard["monthly_timeseries"],
                "total": dashboard["summary"]["total_cost"],
                "average": round(month_like_average, 2),
                "trend": dashboard["summary"]["trend"],
            },
            "costs_by_service": {
                "services": [{"service": item["name"], "cost": item["value"], "percentage": item["percentage"]} for item in dashboard["by_service"]],
                "total": dashboard["summary"]["total_cost"],
            },
            "costs_by_account": {
                "accounts": [{"account_id": item["name"], "cost": item["value"], "account_name": item["name"]} for item in dashboard["by_account"]],
                "total": dashboard["summary"]["total_cost"],
            },
        }

    async def get_monthly_costs(self, start_date: Optional[str] = None, end_date: Optional[str] = None, account_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        dashboard = await self.get_dashboard_data(start_date=start_date, end_date=end_date, accounts=account_ids)
        return {
            "monthly_data": dashboard["monthly_timeseries"],
            "total": dashboard["summary"]["total_cost"],
            "average": dashboard["summary"]["average_daily"],
            "trend": dashboard["summary"]["trend"],
        }

    async def get_costs_by_service(self, start_date: Optional[str] = None, end_date: Optional[str] = None, limit: int = 10) -> Dict[str, Any]:
        dashboard = await self.get_dashboard_data(start_date=start_date, end_date=end_date)
        services = dashboard["by_service"][:limit]
        return {
            "services": [{"service": item["name"], "cost": item["value"], "percentage": item["percentage"]} for item in services],
            "total": dashboard["summary"]["total_cost"],
        }

    async def get_costs_by_account(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> Dict[str, Any]:
        dashboard = await self.get_dashboard_data(start_date=start_date, end_date=end_date)
        accounts = dashboard["by_account"]
        return {
            "accounts": [{"account_id": item["name"], "cost": item["value"], "account_name": item["name"]} for item in accounts],
            "total": dashboard["summary"]["total_cost"],
        }

    def _demo_dashboard_data(self, start_date: Optional[str] = None, end_date: Optional[str] = None) -> Dict[str, Any]:
        """Demo data when AWS API is unavailable."""
        end = date.fromisoformat(end_date) if end_date else date.today()
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=90)
        days = (end - start).days + 1
        return {
            "summary": {
                "total_cost": 15234.56,
                "net_cost": 14984.56,
                "credits_applied": 250.0,
                "cost_basis": "gross-before-credits",
                "average_daily": 169.27,
                "change": {"value": 234.56, "percentage": 2.5, "direction": "up"},
                "trend": "up",
                "period": {"start": start.isoformat(), "end": end.isoformat()},
                "budget": {"configured": False, "amount": None},
                "source": "demo-data",
            },
            "timeseries": [{"date": (start + timedelta(days=i)).isoformat(), "cost": 150 + i % 50} for i in range(days)],
            "monthly_timeseries": [{"month": "2026-03", "cost": 5000}, {"month": "2026-04", "cost": 5234.56}, {"month": "2026-05", "cost": 5000}],
            "stacked_timeseries": {"service": {}, "account": {}, "region": {}},
            "by_service": [{"name": "EC2", "value": 5234.56, "percentage": 34.3}, {"name": "RDS", "value": 3000, "percentage": 19.7}, {"name": "S3", "value": 2000, "percentage": 13.1}],
            "by_account": [{"name": "Production", "value": 9140.84, "percentage": 60}],
            "by_region": [{"name": "ap-northeast-2", "value": 15234.56, "percentage": 100}],
            "by_usage_type": [{"name": "On-Demand", "value": 12000, "percentage": 78.8}],
            "by_record_type": [{"name": "Usage", "value": 15234.56, "percentage": 100}],
            "by_environment": [{"name": "Production", "value": 9000, "percentage": 59}],
            "by_team": [{"name": "DevOps", "value": 7000, "percentage": 45.9}],
            "budget_vs_actual": {"budget_amount": None, "actual_total": 15234.56, "net_total": 14984.56, "credits_applied": 250.0, "forecasted_budget_spend": None, "variance": None},
            "insights": [{"title": "Largest service", "value": {"name": "EC2", "value": 5234.56, "percentage": 34.3}},
                         {"title": "Largest account", "value": {"name": "Production", "value": 9140.84, "percentage": 60}}],
        }


_cost_service: Optional[CostExplorerService] = None


def get_cost_explorer_service(region: str = "us-east-1") -> CostExplorerService:
    global _cost_service
    if _cost_service is None:
        _cost_service = CostExplorerService(region=region)
    return _cost_service
