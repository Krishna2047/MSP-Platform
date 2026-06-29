"""
Multi-account monitoring and alert correlation service.

This service provides a practical, low-cost monitoring engine for the MSP
assistant. It relies on native AWS control-plane APIs and existing project
services rather than standing up heavyweight always-on infrastructure.

Key design choices:
- Runs real AWS checks across all configured customer accounts by reusing the
  workspace context + AssumeRole flow already present in the platform.
- Persists configuration, incidents, and run history in JSON so the feature is
  immediately deployable in the current application shape.
- Supports cron-style execution from a single Linux EC2 host via a small runner
  script. The backend API can also trigger an on-demand evaluation.
- Focuses on actionable signals from Cost Explorer, Security Hub, GuardDuty,
  Inspector, CloudTrail, CloudWatch alarms, EC2, RDS, ELB, and Bedrock cost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from threading import Thread
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from uuid import uuid4

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import settings
from app.core.workspace_context import get_workspace_context
from app.services.account_service import get_account_service
from app.services.cost_explorer_service import get_cost_explorer_service
from app.services.notification_service import get_notification_service
from app.services.platform_admin_service import get_platform_admin_service

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_PATH = DATA_DIR / "monitoring_store.json"

DEFAULT_MONITORING_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "selected_accounts": ["__all__"],
    "suppression_minutes": 120,
    "auto_resolve_after_minutes": 180,
    "teams": {
        "enabled": True,
        "minimum_severity": "medium",
    },
    "categories": {
        "cost": {
            "enabled": True,
            "frequency_minutes": 60,
            "thresholds": {
                "daily_spike_pct": 25,
                "forecast_budget_pct": 100,
                "budget_actual_pct": 90,
                "service_spike_delta": 100,
                "bedrock_monthly_cost": 100,
            },
        },
        "security": {
            "enabled": True,
            "frequency_minutes": 15,
            "thresholds": {
                "critical_findings": 1,
                "high_findings": 1,
            },
        },
        "infrastructure": {
            "enabled": True,
            "frequency_minutes": 5,
            "thresholds": {
                "ec2_cpu_pct": 85,
                "rds_cpu_pct": 85,
                "rds_free_storage_gb": 20,
            },
        },
        "network": {
            "enabled": True,
            "frequency_minutes": 15,
            "thresholds": {
                "alb_unhealthy_targets": 1,
                "alb_latency_ms": 1000,
            },
        },
        "audit": {
            "enabled": True,
            "frequency_minutes": 15,
            "thresholds": {},
        },
        "ai_ml": {
            "enabled": True,
            "frequency_minutes": 60,
            "thresholds": {
                "bedrock_invocations": 1000,
                "bedrock_input_tokens": 1000000,
                "bedrock_latency_ms": 5000,
            },
        },
        "observability": {
            "enabled": True,
            "frequency_minutes": 5,
            "thresholds": {
                "alarm_count": 1,
            },
        },
    },
}

DEFAULT_STORE: Dict[str, Any] = {
    "config": deepcopy(DEFAULT_MONITORING_CONFIG),
    "incidents": [],
    "runs": [],
    "worker_status": {},
    "coverage": {},
}

SEVERITY_ORDER = {"critical": 4, "high": 3, "medium": 2, "low": 1}
MIN_CATEGORY_FREQUENCY_MINUTES = {
    "cost": 60,
}
DANGEROUS_CLOUDTRAIL_EVENTS = {
    "ConsoleLogin",
    "CreateUser",
    "CreateAccessKey",
    "DeleteTrail",
    "StopLogging",
    "AttachRolePolicy",
    "AttachUserPolicy",
    "PutUserPolicy",
    "PutRolePolicy",
    "AuthorizeSecurityGroupIngress",
    "PutBucketPolicy",
    "PutBucketAcl",
    "DeleteBucket",
    "DeleteKey",
    "DisableKey",
}


class MonitoringService:
    def __init__(self):
        self._lock = Lock()
        self._workspace = get_workspace_context()
        self._ensure_store()

    def _ensure_store(self) -> None:
        if not STORE_PATH.exists():
            STORE_PATH.write_text(json.dumps(DEFAULT_STORE, indent=2), encoding="utf-8")

    def _s3_bucket(self) -> str:
        return (
            os.getenv("MONITORING_STORE_S3_BUCKET", "").strip()
            or os.getenv("PLATFORM_ADMIN_STORE_S3_BUCKET", "").strip()
            or os.getenv("COST_REPORTS_S3_BUCKET", "").strip()
            or os.getenv("INFRACOST_UPLOAD_BUCKET", "").strip()
        )

    def _s3_key(self) -> str:
        return os.getenv("MONITORING_STORE_S3_KEY", "monitoring/monitoring_store.json").strip()

    def _s3_client(self):
        return boto3.client("s3")

    def _load_from_s3(self) -> Optional[Dict[str, Any]]:
        bucket = self._s3_bucket()
        if not bucket:
            return None
        try:
            response = self._s3_client().get_object(Bucket=bucket, Key=self._s3_key())
            return json.loads(response["Body"].read().decode("utf-8"))
        except Exception as exc:  # nosec B110
            logger.info("Monitoring store not loaded from S3: %s", exc)
            return None

    def _persist_to_s3(self, payload: Dict[str, Any]) -> None:
        bucket = self._s3_bucket()
        if not bucket:
            return
        try:
            body = json.dumps(payload, indent=2).encode("utf-8")
            self._s3_client().put_object(
                Bucket=bucket,
                Key=self._s3_key(),
                Body=body,
                ContentType="application/json",
            )
        except Exception as exc:  # nosec B110
            logger.warning("Failed to persist monitoring store to S3: %s", exc)

    def _load(self) -> Dict[str, Any]:
        self._ensure_store()
        s3_payload = self._load_from_s3()
        if s3_payload is not None:
            STORE_PATH.write_text(json.dumps(s3_payload, indent=2), encoding="utf-8")
            payload = s3_payload
        else:
            payload = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        payload.setdefault("config", deepcopy(DEFAULT_MONITORING_CONFIG))
        payload.setdefault("incidents", [])
        payload.setdefault("runs", [])
        payload.setdefault("worker_status", {})
        payload.setdefault("coverage", {})
        return payload

    def _save(self, payload: Dict[str, Any]) -> None:
        STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self._persist_to_s3(payload)

    def _now_iso(self) -> str:
        return datetime.now(UTC).isoformat()

    def _effective_category_frequency(self, category_name: str, configured_frequency: Any) -> int:
        try:
            frequency = int(configured_frequency or 60)
        except (TypeError, ValueError):
            frequency = 60
        minimum = MIN_CATEGORY_FREQUENCY_MINUTES.get(category_name, 1)
        return max(frequency, minimum)

    def _merge(self, base: Dict[str, Any], updates: Dict[str, Any]) -> Dict[str, Any]:
        merged = deepcopy(base)
        for key, value in updates.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = self._merge(merged[key], value)
            else:
                merged[key] = value
        return merged

    async def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return self._load()["config"]

    async def update_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            store["config"] = self._merge(store["config"], payload)
            categories = store["config"].get("categories", {})
            for category_name, minimum in MIN_CATEGORY_FREQUENCY_MINUTES.items():
                if category_name in categories:
                    categories[category_name]["frequency_minutes"] = self._effective_category_frequency(
                        category_name,
                        categories[category_name].get("frequency_minutes", minimum),
                    )
            self._save(store)
            return store["config"]

    async def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
        incidents = store["incidents"]
        active = [item for item in incidents if item.get("status") == "active"]
        resolved = [item for item in incidents if item.get("status") == "resolved"]
        return {
            "active_total": len(active),
            "resolved_total": len(resolved),
            "critical_active": sum(1 for item in active if item.get("severity") == "critical"),
            "high_active": sum(1 for item in active if item.get("severity") == "high"),
            "medium_active": sum(1 for item in active if item.get("severity") == "medium"),
            "last_run": (store["runs"][0] if store["runs"] else None),
            "worker_status": self._decorate_worker_status(store.get("worker_status", {})),
            "coverage_accounts": self._decorate_coverage(store.get("coverage", {})),
        }

    async def get_worker_status(self) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
        return self._decorate_worker_status(store.get("worker_status", {}))

    async def record_worker_heartbeat(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            existing = store.get("worker_status", {}) or {}
            heartbeat = {
                **existing,
                **(payload or {}),
                "last_heartbeat_at": self._now_iso(),
            }
            store["worker_status"] = heartbeat
            self._save(store)
        return self._decorate_worker_status(heartbeat)

    def _ensure_coverage_entry(self, coverage_map: Dict[str, Any], account: Dict[str, Any]) -> Dict[str, Any]:
        account_key = account.get("id", "default")
        entry = coverage_map.setdefault(
            account_key,
            {
                "account_key": account_key,
                "account_name": account.get("name") or account_key,
                "account_id": account.get("account_id") or "",
                "updated_at": self._now_iso(),
                "features": {},
            },
        )
        entry["account_name"] = account.get("name") or account_key
        entry["account_id"] = account.get("account_id") or ""
        entry["updated_at"] = self._now_iso()
        return entry

    def _mark_coverage(
        self,
        coverage_map: Dict[str, Any],
        account: Dict[str, Any],
        feature: str,
        available: bool,
        note: Optional[str] = None,
    ) -> None:
        entry = self._ensure_coverage_entry(coverage_map, account)
        entry["features"][feature] = {
            "available": available,
            "note": note or "",
            "checked_at": self._now_iso(),
        }

    def _decorate_coverage(self, coverage_map: Dict[str, Any]) -> List[Dict[str, Any]]:
        ordered_features = [
            "billing",
            "cloudwatch",
            "cloudtrail",
            "guardduty",
            "securityhub",
            "inspector",
        ]
        results: List[Dict[str, Any]] = []
        for account_key, raw in coverage_map.items():
            features = raw.get("features", {})
            available_count = sum(1 for feature in ordered_features if features.get(feature, {}).get("available"))
            security_count = sum(
                1
                for feature in ("guardduty", "securityhub", "inspector")
                if features.get(feature, {}).get("available")
            )
            baseline_ok = all(features.get(feature, {}).get("available") for feature in ("cloudwatch", "cloudtrail"))

            if available_count == 0:
                status = "unknown"
                label = "Unknown"
                reason = "No monitoring capability probes have been recorded for this account yet."
            elif baseline_ok and security_count == 3:
                status = "full"
                label = "Full coverage"
                reason = "CloudWatch, CloudTrail, and the full managed security stack are available."
            elif baseline_ok and security_count >= 1:
                status = "partial"
                label = "Partial coverage"
                reason = "Baseline monitoring is active and some managed security services are enabled."
            elif baseline_ok:
                status = "baseline"
                label = "CloudWatch-first"
                reason = "Continuous monitoring can rely on CloudWatch and CloudTrail, but managed security services are missing."
            else:
                status = "limited"
                label = "Limited coverage"
                reason = "One or more baseline monitoring dependencies are unavailable for this account."

            results.append(
                {
                    **raw,
                    "account_key": raw.get("account_key", account_key),
                    "status": status,
                    "status_label": label,
                    "status_reason": reason,
                    "available_features": available_count,
                    "total_features": len(ordered_features),
                }
            )
        return sorted(results, key=lambda item: item.get("account_name") or item.get("account_key") or "")

    def _decorate_worker_status(self, worker_status: Dict[str, Any]) -> Dict[str, Any]:
        if not worker_status:
            return {
                "status": "unknown",
                "status_label": "Unknown",
                "status_reason": "No monitoring worker heartbeat has been recorded yet.",
                "expected_interval_minutes": 5,
            }

        expected_interval = max(int(worker_status.get("expected_interval_minutes") or 5), 1)
        now = datetime.now(UTC)
        last_heartbeat_at = worker_status.get("last_heartbeat_at")
        age_seconds: Optional[float] = None
        status = "unknown"
        status_label = "Unknown"
        status_reason = "The monitoring worker has not reported recently."

        if last_heartbeat_at:
            try:
                last_dt = datetime.fromisoformat(last_heartbeat_at)
                age_seconds = max((now - last_dt).total_seconds(), 0.0)
                healthy_cutoff = expected_interval * 120
                stale_cutoff = expected_interval * 720
                if age_seconds <= healthy_cutoff:
                    status = "healthy"
                    status_label = "Healthy"
                    status_reason = "Heartbeat is arriving on schedule from the EC2 monitoring worker."
                elif age_seconds <= stale_cutoff:
                    status = "stale"
                    status_label = "Stale"
                    status_reason = "The worker was seen recently, but the heartbeat is late."
                else:
                    status = "offline"
                    status_label = "Offline"
                    status_reason = "The cron worker has not reported for a long time."
            except ValueError:
                status = "unknown"

        return {
            **worker_status,
            "status": status,
            "status_label": status_label,
            "status_reason": status_reason,
            "age_seconds": age_seconds,
            "expected_interval_minutes": expected_interval,
        }

    async def list_incidents(self, status: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            incidents = self._load()["incidents"]
        if status:
            incidents = [item for item in incidents if item.get("status") == status]
        return incidents[:limit]

    async def list_runs(self, limit: int = 50) -> List[Dict[str, Any]]:
        self._reconcile_stale_runs()
        with self._lock:
            runs = self._load()["runs"]
        return runs[:limit]

    async def evaluate_now(self, actor: str = "manual", forced_accounts: Optional[List[str]] = None) -> Dict[str, Any]:
        return await self._evaluate(actor=actor, due_only=False, forced_accounts=forced_accounts)

    async def queue_manual_evaluation(self, actor: str = "manual", forced_accounts: Optional[List[str]] = None) -> Dict[str, Any]:
        run_id = uuid4().hex
        queued_at = self._now_iso()
        run = {
            "id": run_id,
            "status": "queued",
            "started_at": queued_at,
            "completed_at": None,
            "actor": actor,
            "categories_checked": [],
            "accounts_checked": forced_accounts or [],
            "findings_detected": 0,
            "new_incidents": 0,
            "updated_incidents": 0,
            "resolved_incidents": 0,
            "notifications_sent": 0,
            "error": None,
            "requested_accounts": forced_accounts or [],
            "updated_at": queued_at,
        }
        with self._lock:
            store = self._load()
            store["runs"].insert(0, run)
            store["runs"] = store["runs"][:200]
            self._save(store)
        Thread(
            target=self._run_manual_evaluation_job,
            args=(run_id, actor, forced_accounts),
            name=f"monitoring-eval-{run_id[:8]}",
            daemon=True,
        ).start()
        return run

    async def evaluate_due(self, actor: str = "cron") -> Dict[str, Any]:
        return await self._evaluate(actor=actor, due_only=True, forced_accounts=None)

    def _notifications_allowed(self, actor: str, due_only: bool) -> bool:
        return due_only and not actor.startswith("manual")

    def _notification_signature(self, incident: Dict[str, Any]) -> str:
        return json.dumps(
            {
                "severity": incident.get("severity"),
                "title": incident.get("title"),
                "message": incident.get("message"),
                "resource_id": incident.get("resource_id"),
                "status": incident.get("status", "active"),
                "recommended_action": incident.get("recommended_action"),
            },
            sort_keys=True,
            default=str,
        )

    def _run_manual_evaluation_job(self, run_id: str, actor: str, forced_accounts: Optional[List[str]]):
        try:
            asyncio.run(self._execute_queued_manual_evaluation(run_id, actor, forced_accounts))
        except Exception as exc:
            logger.error("Queued monitoring evaluation failed to start: %s", exc, exc_info=True)
            self._mark_run_failed(run_id, str(exc))

    async def _execute_queued_manual_evaluation(self, run_id: str, actor: str, forced_accounts: Optional[List[str]]):
        self._update_run(
            run_id,
            {
                "status": "running",
                "started_at": self._now_iso(),
                "updated_at": self._now_iso(),
                "error": None,
            },
        )
        await self._evaluate(actor=actor, due_only=False, forced_accounts=forced_accounts, run_id=run_id)

    def _update_run(self, run_id: str, patch: Dict[str, Any]):
        with self._lock:
            store = self._load()
            runs = store.get("runs", [])
            for run in runs:
                if run.get("id") == run_id:
                    run.update(patch)
                    break
            self._save(store)

    def _mark_run_failed(self, run_id: str, error: str):
        now_iso = self._now_iso()
        self._update_run(
            run_id,
            {
                "status": "failed",
                "error": error,
                "completed_at": now_iso,
                "updated_at": now_iso,
            },
        )

    def _reconcile_stale_runs(self):
        stale_cutoff = datetime.now(UTC) - timedelta(minutes=20)
        with self._lock:
            store = self._load()
            changed = False
            for run in store.get("runs", []):
                if run.get("status") not in {"queued", "running"}:
                    continue
                started_at = run.get("started_at")
                if not started_at:
                    continue
                try:
                    started_dt = datetime.fromisoformat(started_at)
                except Exception:
                    continue
                if started_dt.tzinfo is None:
                    started_dt = started_dt.replace(tzinfo=UTC)
                if started_dt < stale_cutoff:
                    run["status"] = "failed"
                    run["error"] = "Monitoring evaluation timed out or the background worker stopped before completing."
                    run["completed_at"] = self._now_iso()
                    run["updated_at"] = run["completed_at"]
                    changed = True
            if changed:
                self._save(store)

    async def _evaluate(self, actor: str, due_only: bool, forced_accounts: Optional[List[str]], run_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            config = store["config"]
            last_runs = list(store["runs"])
            coverage_map = deepcopy(store.get("coverage", {}))

        if not config.get("enabled", True):
            return {"success": True, "skipped": True, "reason": "Monitoring disabled"}

        due_categories = self._select_due_categories(config, last_runs, due_only)
        if not due_categories:
            return {"success": True, "skipped": True, "reason": "No categories due"}

        accounts = await self._resolve_target_accounts(config, forced_accounts)
        findings: List[Dict[str, Any]] = []
        categories_checked: List[str] = []

        for category in due_categories:
            categories_checked.append(category)
            for account in accounts:
                try:
                    findings.extend(await self._evaluate_account_category(account, category, config["categories"][category], coverage_map))
                except Exception as exc:  # nosec B110
                    logger.error("Monitoring check failed for %s/%s: %s", account["id"], category, exc, exc_info=True)
                    findings.append(
                        self._finding(
                            category=category,
                            alert_type="monitoring_check_failed",
                            severity="medium",
                            account=account,
                            title=f"{category.title()} monitoring check failed",
                            message=str(exc),
                            recommended_action="Review backend logs and AWS permissions for the monitoring worker.",
                        )
                    )

        store["coverage"] = coverage_map
        result = await self._upsert_findings(store, config, findings, actor, due_only, categories_checked, accounts)
        return result

    def _select_due_categories(self, config: Dict[str, Any], last_runs: List[Dict[str, Any]], due_only: bool) -> List[str]:
        categories = config.get("categories", {})
        enabled = [name for name, item in categories.items() if item.get("enabled", False)]
        if not due_only:
            return enabled

        last_by_category: Dict[str, datetime] = {}
        for run in last_runs:
            started_at = run.get("started_at")
            if not started_at:
                continue
            try:
                run_dt = datetime.fromisoformat(started_at)
            except ValueError:
                continue
            for category in run.get("categories_checked", []):
                if category not in last_by_category or run_dt > last_by_category[category]:
                    last_by_category[category] = run_dt

        now = datetime.now(UTC)
        due_categories = []
        for name in enabled:
            freq = self._effective_category_frequency(name, categories[name].get("frequency_minutes", 60))
            last = last_by_category.get(name)
            if last is None or now - last >= timedelta(minutes=freq):
                due_categories.append(name)
        return due_categories

    async def _resolve_target_accounts(self, config: Dict[str, Any], forced_accounts: Optional[List[str]]) -> List[Dict[str, Any]]:
        selected = forced_accounts or config.get("selected_accounts") or ["__all__"]
        account_service = get_account_service()
        account_listing = await account_service.list_accounts()
        configured_accounts = account_listing.get("accounts", []) if account_listing.get("success") else []
        default_account = {
            "id": "default",
            "name": "Customer-POC",
            "account_id": "msp",
            "status": "active",
        }
        active_accounts = [default_account] + [item for item in configured_accounts if item.get("status") in {"active", "expired", "pending"}]
        if "__all__" in selected:
            return active_accounts
        selected_set = set(selected)
        filtered = [item for item in active_accounts if item.get("id") in selected_set]
        return filtered or active_accounts

    def _set_account_context(self, account: Dict[str, Any]) -> None:
        account_id = account.get("id")
        if not account_id or account_id == "default":
            self._workspace.clear_context()
        else:
            self._workspace.set_current_account(account_id)

    def _session(self) -> boto3.Session:
        return self._workspace.get_current_session() or boto3.Session(region_name=settings.AWS_REGION)

    def _client(self, service_name: str, region_name: Optional[str] = None):
        session = self._session()
        return session.client(service_name, region_name=region_name or settings.AWS_REGION)

    def _safe_client_call(self, func, *args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {
                "AccessDeniedException",
                "AccessDenied",
                "UnauthorizedOperation",
                "ResourceNotFoundException",
                "SubscriptionRequiredException",
                "InvalidAccessException",
                "InvalidClientTokenId",
            }:
                logger.info("Skipping unavailable AWS call %s: %s", getattr(func, "__name__", "call"), code)
                return None
            raise
        except BotoCoreError as exc:
            logger.info("Skipping AWS call after boto core error: %s", exc)
            return None

    async def _evaluate_account_category(
        self,
        account: Dict[str, Any],
        category: str,
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        self._set_account_context(account)
        if category == "cost":
            return await self._evaluate_cost(account, category_config, coverage_map)
        if category == "security":
            return await self._evaluate_security(account, category_config, coverage_map)
        if category == "infrastructure":
            return await self._evaluate_infrastructure(account, category_config, coverage_map)
        if category == "network":
            return await self._evaluate_network(account, category_config, coverage_map)
        if category == "audit":
            return await self._evaluate_audit(account, category_config, coverage_map)
        if category == "ai_ml":
            return await self._evaluate_ai(account, category_config, coverage_map)
        if category == "observability":
            return await self._evaluate_observability(account, category_config, coverage_map)
        return []

    def _finding(
        self,
        *,
        category: str,
        alert_type: str,
        severity: str,
        account: Dict[str, Any],
        title: str,
        message: str,
        recommended_action: str,
        region: Optional[str] = None,
        resource_id: Optional[str] = None,
        resource_type: Optional[str] = None,
        metric_value: Optional[float] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        account_id = account.get("account_id", "")
        key = "|".join(
            [
                category,
                alert_type,
                account.get("id", "default"),
                region or "-",
                resource_id or title,
            ]
        )
        return {
            "fingerprint": key,
            "category": category,
            "alert_type": alert_type,
            "severity": severity,
            "account_name": account.get("name"),
            "account_key": account.get("id"),
            "account_id": account_id,
            "region": region or settings.AWS_REGION,
            "resource_id": resource_id or "",
            "resource_type": resource_type or "",
            "title": title,
            "message": message,
            "recommended_action": recommended_action,
            "metric_value": metric_value,
            "context": context or {},
            "detected_at": self._now_iso(),
            "dashboard_link": f"/alerts?account={account.get('id', 'default')}&category={category}",
        }

    async def _evaluate_cost(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        thresholds = category_config.get("thresholds", {})
        end_date = datetime.now(UTC).date()
        start_date = end_date - timedelta(days=30)
        cost_service = get_cost_explorer_service(region=settings.AWS_REGION)
        try:
            analytics = await cost_service.get_dashboard_data(start_date=str(start_date), end_date=str(end_date))
            anomalies = await cost_service.get_anomalies(start_date=str(end_date - timedelta(days=45)), end_date=str(end_date))
            forecast = await cost_service.get_forecast(horizon_days=30, start_date=str(start_date), end_date=str(end_date))
            self._mark_coverage(coverage_map, account, "billing", True, "Cost Explorer and forecast queries succeeded.")
        except Exception as exc:
            self._mark_coverage(coverage_map, account, "billing", False, str(exc))
            raise

        summary = analytics.get("summary", {})
        budget = analytics.get("budget_vs_actual", {})
        budget_amount = float(budget.get("budget_amount") or 0.0)
        actual_total = float(budget.get("actual_total") or 0.0)
        forecast_risk = forecast.get("budget_projection", {})

        if budget_amount > 0:
            actual_pct = (actual_total / budget_amount) * 100
            if actual_pct >= float(thresholds.get("budget_actual_pct", 90)):
                findings.append(
                    self._finding(
                        category="cost",
                        alert_type="budget_threshold_exceeded",
                        severity="high" if actual_pct < 100 else "critical",
                        account=account,
                        title="Budget threshold exceeded",
                        message=f"Actual spend is ${actual_total:.2f} against budget ${budget_amount:.2f} ({actual_pct:.1f}%).",
                        recommended_action="Review top services and recent changes, then reduce or stop unnecessary workloads.",
                        metric_value=round(actual_pct, 2),
                        context={"budget_amount": budget_amount, "actual_total": actual_total},
                    )
                )

        projected_total = float(forecast.get("predicted_total") or 0.0)
        if budget_amount > 0 and projected_total > 0:
            forecast_pct = (projected_total / budget_amount) * 100
            if forecast_pct >= float(thresholds.get("forecast_budget_pct", 100)):
                findings.append(
                    self._finding(
                        category="cost",
                        alert_type="forecasted_overspend",
                        severity="critical" if forecast_pct >= 120 else "high",
                        account=account,
                        title="Forecast exceeds monthly budget",
                        message=f"Forecasted spend is ${projected_total:.2f} against budget ${budget_amount:.2f} ({forecast_pct:.1f}%).",
                        recommended_action="Investigate the projected growth drivers and apply budget controls or scaling limits.",
                        metric_value=round(forecast_pct, 2),
                        context={"forecast": projected_total, "budget_amount": budget_amount, "budget_projection": forecast_risk},
                    )
                )

        for anomaly in (anomalies.get("anomalies") or [])[:5]:
            findings.append(
                self._finding(
                    category="cost",
                    alert_type="cost_anomaly",
                    severity=anomaly.get("severity", "medium"),
                    account=account,
                    title="Cost anomaly detected",
                    message=f"Actual ${anomaly['actual_cost']:.2f} vs expected ${anomaly['expected_cost']:.2f} on {anomaly['date']}.",
                    recommended_action="Review the listed root causes and the affected services/accounts for recent changes.",
                    metric_value=float(anomaly.get("delta", 0.0)),
                    context=anomaly,
                )
            )
            for root_cause in anomaly.get("root_causes", [])[:2]:
                if root_cause.get("dimension") != "service":
                    continue
                if float(root_cause.get("value", 0.0)) < float(thresholds.get("service_spike_delta", 100)):
                    continue
                findings.append(
                    self._finding(
                        category="cost",
                        alert_type="service_cost_spike",
                        severity=anomaly.get("severity", "medium"),
                        account=account,
                        title=f"{root_cause.get('name', 'AWS service')} cost spike",
                        message=f"{root_cause.get('name', 'AWS service')} contributed ${float(root_cause.get('value', 0.0)):.2f} to the anomaly.",
                        recommended_action="Review this service's recent deployments, traffic, and scaling behavior.",
                        resource_id=root_cause.get("name"),
                        resource_type="aws_service",
                        metric_value=float(root_cause.get("value", 0.0)),
                        context={"root_cause": root_cause, "anomaly": anomaly},
                    )
                )

        by_service = analytics.get("by_service") or []
        for service_item in by_service:
            if service_item.get("name") != "AmazonBedrock":
                continue
            service_cost = float(service_item.get("value", 0.0))
            if service_cost >= float(thresholds.get("bedrock_monthly_cost", 100)):
                findings.append(
                    self._finding(
                        category="ai_ml",
                        alert_type="bedrock_cost_spike",
                        severity="high",
                        account=account,
                        title="Bedrock cost spike",
                        message=f"Amazon Bedrock spend reached ${service_cost:.2f} in the selected monitoring window.",
                        recommended_action="Review model usage, prompt volume, batch inference, and throttling controls.",
                        resource_id="AmazonBedrock",
                        resource_type="aws_service",
                        metric_value=service_cost,
                        context={"service": service_item},
                    )
                )
        return findings

    async def _evaluate_security(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        lookback = datetime.now(UTC) - timedelta(hours=24)
        lookback_iso = lookback.strftime("%Y-%m-%dT%H:%M:%SZ")

        securityhub = self._client("securityhub")
        sh_response = self._safe_client_call(
            securityhub.get_findings,
            Filters={
                "RecordState": [{"Value": "ACTIVE", "Comparison": "EQUALS"}],
                "SeverityLabel": [
                    {"Value": "CRITICAL", "Comparison": "EQUALS"},
                    {"Value": "HIGH", "Comparison": "EQUALS"},
                ],
                "UpdatedAt": [{"Start": lookback_iso, "End": self._now_iso()}],
            },
            MaxResults=20,
        )
        self._mark_coverage(
            coverage_map,
            account,
            "securityhub",
            sh_response is not None,
            "Security Hub findings available." if sh_response is not None else "Security Hub not enabled or permissions unavailable.",
        )
        for item in (sh_response or {}).get("Findings", [])[:10]:
            severity = "critical" if item.get("Severity", {}).get("Label") == "CRITICAL" else "high"
            findings.append(
                self._finding(
                    category="security",
                    alert_type="securityhub_finding",
                    severity=severity,
                    account=account,
                    title=item.get("Title") or "Security Hub finding",
                    message=item.get("Description", "Security Hub reported an active finding.")[:600],
                    recommended_action="Review the Security Hub finding and apply the documented remediation steps.",
                    region=item.get("Region"),
                    resource_id=(item.get("Resources") or [{}])[0].get("Id"),
                    resource_type=(item.get("Resources") or [{}])[0].get("Type"),
                    context={"finding_id": item.get("Id"), "product": item.get("ProductName")},
                )
            )

        guardduty = self._client("guardduty")
        detectors = self._safe_client_call(guardduty.list_detectors)
        self._mark_coverage(
            coverage_map,
            account,
            "guardduty",
            bool((detectors or {}).get("DetectorIds")),
            "GuardDuty detector available." if (detectors or {}).get("DetectorIds") else "GuardDuty not enabled or permissions unavailable.",
        )
        for detector_id in (detectors or {}).get("DetectorIds", [])[:1]:
            finding_ids = self._safe_client_call(
                guardduty.list_findings,
                DetectorId=detector_id,
                FindingCriteria={"Criterion": {"updatedAt": {"Gte": lookback_iso}, "severity": {"Gte": 4}}},
                MaxResults=20,
            )
            if not finding_ids:
                continue
            details = self._safe_client_call(guardduty.get_findings, DetectorId=detector_id, FindingIds=finding_ids.get("FindingIds", [])[:10])
            for item in (details or {}).get("Findings", []):
                severity_score = float(item.get("Severity", 0.0))
                severity = "critical" if severity_score >= 7 else "high"
                findings.append(
                    self._finding(
                        category="security",
                        alert_type="guardduty_finding",
                        severity=severity,
                        account=account,
                        title=item.get("Title") or "GuardDuty finding",
                        message=item.get("Description", "GuardDuty detected suspicious activity.")[:600],
                        recommended_action="Inspect the affected resource, validate intent, and contain the threat if unapproved.",
                        region=item.get("Region"),
                        resource_id=((item.get("Resource") or {}).get("InstanceDetails") or {}).get("InstanceId") or item.get("Id"),
                        resource_type=item.get("Type"),
                        metric_value=severity_score,
                        context={"finding_id": item.get("Id"), "type": item.get("Type")},
                    )
                )

        inspector = self._client("inspector2")
        inspector_findings = self._safe_client_call(
            inspector.list_findings,
            filterCriteria={
                "findingStatus": [{"comparison": "EQUALS", "value": "ACTIVE"}],
                "severity": [
                    {"comparison": "EQUALS", "value": "CRITICAL"},
                    {"comparison": "EQUALS", "value": "HIGH"},
                ],
            },
            maxResults=20,
        )
        self._mark_coverage(
            coverage_map,
            account,
            "inspector",
            inspector_findings is not None,
            "Inspector findings available." if inspector_findings is not None else "Inspector not enabled or permissions unavailable.",
        )
        for item in (inspector_findings or {}).get("findings", [])[:10]:
            sev = (item.get("severity") or "HIGH").lower()
            resource = (item.get("resources") or [{}])[0]
            findings.append(
                self._finding(
                    category="security",
                    alert_type="inspector_vulnerability",
                    severity="critical" if sev == "critical" else "high",
                    account=account,
                    title=item.get("title") or "Inspector vulnerability",
                    message=item.get("description", "Inspector found a vulnerability.")[:600],
                    recommended_action="Patch the affected image/instance/package and verify exploitability.",
                    region=item.get("awsAccountId") and settings.AWS_REGION,
                    resource_id=resource.get("id") or item.get("findingArn"),
                    resource_type=resource.get("type") or "inspector_resource",
                    context={"finding_arn": item.get("findingArn"), "cvss": item.get("inspectorScore")},
                )
            )

        ec2 = self._client("ec2")
        security_groups = self._safe_client_call(ec2.describe_security_groups)
        if security_groups is not None:
            for group in (security_groups or {}).get("SecurityGroups", [])[:50]:
                open_ports: List[str] = []
                for permission in group.get("IpPermissions", []):
                    from_port = permission.get("FromPort")
                    to_port = permission.get("ToPort")
                    ip_ranges = [item.get("CidrIp") for item in permission.get("IpRanges", [])]
                    ipv6_ranges = [item.get("CidrIpv6") for item in permission.get("Ipv6Ranges", [])]
                    public = any(value in {"0.0.0.0/0", "::/0"} for value in ip_ranges + ipv6_ranges)
                    if not public:
                        continue
                    if permission.get("IpProtocol") == "-1":
                        open_ports.append("all traffic")
                    elif from_port in {22, 3389} or to_port in {22, 3389}:
                        open_ports.append(f"{from_port}-{to_port}" if from_port != to_port else str(from_port))
                if open_ports:
                    findings.append(
                        self._finding(
                            category="security",
                            alert_type="publicly_exposed_ports",
                            severity="high",
                            account=account,
                            title="Publicly exposed security group",
                            message=f"Security group {group.get('GroupName') or group.get('GroupId')} allows public access to {', '.join(open_ports)}.",
                            recommended_action="Restrict internet-facing ingress rules to approved source CIDRs and ports only.",
                            resource_id=group.get("GroupId"),
                            resource_type="security_group",
                            context={"open_ports": open_ports},
                        )
                    )

        s3 = self._client("s3")
        buckets_response = self._safe_client_call(s3.list_buckets)
        for bucket in (buckets_response or {}).get("Buckets", [])[:25]:
            bucket_name = bucket.get("Name")
            is_public = False
            encryption_missing = False
            try:
                public_status = s3.get_bucket_policy_status(Bucket=bucket_name)
                is_public = bool(public_status.get("PolicyStatus", {}).get("IsPublic"))
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code not in {"NoSuchBucketPolicy", "AccessDenied", "AccessDeniedException"}:
                    raise

            try:
                s3.get_bucket_encryption(Bucket=bucket_name)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                if code == "ServerSideEncryptionConfigurationNotFoundError":
                    encryption_missing = True
                elif code not in {"AccessDenied", "AccessDeniedException"}:
                    raise

            if is_public:
                findings.append(
                    self._finding(
                        category="security",
                        alert_type="public_s3_bucket",
                        severity="critical",
                        account=account,
                        title="Public S3 bucket detected",
                        message=f"S3 bucket {bucket_name} is publicly accessible according to bucket policy status.",
                        recommended_action="Block public access, review bucket policy, and confirm whether public exposure is intentional.",
                        resource_id=bucket_name,
                        resource_type="s3_bucket",
                    )
                )
            if encryption_missing:
                findings.append(
                    self._finding(
                        category="security",
                        alert_type="unencrypted_s3_bucket",
                        severity="high",
                        account=account,
                        title="Unencrypted S3 bucket",
                        message=f"S3 bucket {bucket_name} does not report default server-side encryption.",
                        recommended_action="Enable SSE-S3 or SSE-KMS and review data sensitivity and access patterns.",
                        resource_id=bucket_name,
                        resource_type="s3_bucket",
                    )
                )
        return findings

    async def _evaluate_infrastructure(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        thresholds = category_config.get("thresholds", {})
        cloudwatch = self._client("cloudwatch")
        ec2 = self._client("ec2")
        rds = self._client("rds")
        ecs = self._client("ecs")

        alarm_response = self._safe_client_call(cloudwatch.describe_alarms, StateValue="ALARM", MaxRecords=50)
        self._mark_coverage(
            coverage_map,
            account,
            "cloudwatch",
            alarm_response is not None,
            "CloudWatch alarms and metrics are available." if alarm_response is not None else "CloudWatch read access is unavailable.",
        )
        for alarm in (alarm_response or {}).get("MetricAlarms", [])[:10]:
            findings.append(
                self._finding(
                    category="infrastructure",
                    alert_type="cloudwatch_alarm",
                    severity="high",
                    account=account,
                    title=f"CloudWatch alarm in ALARM state: {alarm.get('AlarmName')}",
                    message=alarm.get("AlarmDescription") or f"{alarm.get('AlarmName')} is currently in ALARM state.",
                    recommended_action="Open the alarm details and inspect the underlying metric and recent changes.",
                    region=settings.AWS_REGION,
                    resource_id=alarm.get("AlarmArn"),
                    resource_type="cloudwatch_alarm",
                    context={"alarm_name": alarm.get("AlarmName"), "state_reason": alarm.get("StateReason")},
                )
            )

        statuses = self._safe_client_call(ec2.describe_instance_status, IncludeAllInstances=False)
        for item in (statuses or {}).get("InstanceStatuses", []):
            if item.get("InstanceStatus", {}).get("Status") != "ok" or item.get("SystemStatus", {}).get("Status") != "ok":
                findings.append(
                    self._finding(
                        category="infrastructure",
                        alert_type="ec2_status_check_failed",
                        severity="critical",
                        account=account,
                        title="EC2 status check failed",
                        message=f"Instance {item.get('InstanceId')} has failing EC2 status checks.",
                        recommended_action="Inspect system and instance reachability, CloudWatch metrics, and recent host events.",
                        resource_id=item.get("InstanceId"),
                        resource_type="ec2_instance",
                    )
                )

        instances = self._safe_client_call(
            ec2.describe_instances,
            Filters=[
                {"Name": "instance-state-name", "Values": ["running"]},
            ],
            MaxResults=25,
        )
        reservation_items = (instances or {}).get("Reservations", [])
        running_instances = [instance for reservation in reservation_items for instance in reservation.get("Instances", [])][:10]
        for instance in running_instances:
            instance_id = instance.get("InstanceId")
            cpu_avg = self._latest_statistic(
                cloudwatch,
                namespace="AWS/EC2",
                metric_name="CPUUtilization",
                dimensions=[{"Name": "InstanceId", "Value": instance_id}],
                statistic="Average",
                period=300,
                minutes=30,
            )
            if cpu_avg is not None and cpu_avg >= float(thresholds.get("ec2_cpu_pct", 85)):
                findings.append(
                    self._finding(
                        category="infrastructure",
                        alert_type="ec2_cpu_high",
                        severity="high",
                        account=account,
                        title="EC2 CPU high",
                        message=f"Instance {instance_id} CPU averaged {cpu_avg:.1f}% over the last 30 minutes.",
                        recommended_action="Inspect workload spikes, autoscaling behavior, and process-level resource usage.",
                        resource_id=instance_id,
                        resource_type="ec2_instance",
                        metric_value=round(cpu_avg, 2),
                    )
                )

        db_instances = self._safe_client_call(rds.describe_db_instances)
        for db in (db_instances or {}).get("DBInstances", [])[:15]:
            identifier = db.get("DBInstanceIdentifier")
            cpu_avg = self._latest_statistic(
                cloudwatch,
                namespace="AWS/RDS",
                metric_name="CPUUtilization",
                dimensions=[{"Name": "DBInstanceIdentifier", "Value": identifier}],
                statistic="Average",
                period=300,
                minutes=30,
            )
            if cpu_avg is not None and cpu_avg >= float(thresholds.get("rds_cpu_pct", 85)):
                findings.append(
                    self._finding(
                        category="infrastructure",
                        alert_type="rds_cpu_high",
                        severity="high",
                        account=account,
                        title="RDS CPU spike",
                        message=f"DB instance {identifier} CPU averaged {cpu_avg:.1f}% over the last 30 minutes.",
                        recommended_action="Inspect active queries, connection spikes, and scaling headroom.",
                        resource_id=identifier,
                        resource_type="rds_instance",
                        metric_value=round(cpu_avg, 2),
                    )
                )
            free_storage = self._latest_statistic(
                cloudwatch,
                namespace="AWS/RDS",
                metric_name="FreeStorageSpace",
                dimensions=[{"Name": "DBInstanceIdentifier", "Value": identifier}],
                statistic="Minimum",
                period=300,
                minutes=30,
            )
            if free_storage is not None:
                free_gb = free_storage / (1024 ** 3)
                if free_gb <= float(thresholds.get("rds_free_storage_gb", 20)):
                    findings.append(
                        self._finding(
                            category="infrastructure",
                            alert_type="rds_storage_low",
                            severity="critical" if free_gb < 10 else "high",
                            account=account,
                            title="RDS storage nearly full",
                            message=f"DB instance {identifier} has only {free_gb:.1f} GiB free storage remaining.",
                            recommended_action="Scale storage, clean up large tables/logs, and investigate growth causes.",
                            resource_id=identifier,
                            resource_type="rds_instance",
                            metric_value=round(free_gb, 2),
                        )
                    )

        cluster_arns = []
        cluster_resp = self._safe_client_call(ecs.list_clusters)
        if cluster_resp:
            cluster_arns = cluster_resp.get("clusterArns", [])[:10]
        for cluster_arn in cluster_arns:
            services_resp = self._safe_client_call(ecs.list_services, cluster=cluster_arn, maxResults=10)
            service_arns = (services_resp or {}).get("serviceArns", [])[:10]
            if not service_arns:
                continue
            described = self._safe_client_call(ecs.describe_services, cluster=cluster_arn, services=service_arns)
            for svc in (described or {}).get("services", []):
                if svc.get("runningCount", 0) < svc.get("desiredCount", 0):
                    findings.append(
                        self._finding(
                            category="infrastructure",
                            alert_type="ecs_service_unhealthy",
                            severity="high",
                            account=account,
                            title="ECS service below desired count",
                            message=f"ECS service {svc.get('serviceName')} is running {svc.get('runningCount', 0)} of {svc.get('desiredCount', 0)} tasks.",
                            recommended_action="Inspect ECS service events, recent deployments, and task/container logs.",
                            resource_id=svc.get("serviceArn"),
                            resource_type="ecs_service",
                        )
                    )
        return findings

    async def _evaluate_network(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        elbv2 = self._client("elbv2")
        cloudwatch = self._client("cloudwatch")
        lbs = self._safe_client_call(elbv2.describe_load_balancers)
        for lb in (lbs or {}).get("LoadBalancers", [])[:10]:
            lb_arn = lb.get("LoadBalancerArn")
            target_groups = self._safe_client_call(elbv2.describe_target_groups, LoadBalancerArn=lb_arn)
            unhealthy_count = 0
            for tg in (target_groups or {}).get("TargetGroups", [])[:10]:
                health = self._safe_client_call(elbv2.describe_target_health, TargetGroupArn=tg.get("TargetGroupArn"))
                for desc in (health or {}).get("TargetHealthDescriptions", []):
                    if desc.get("TargetHealth", {}).get("State") != "healthy":
                        unhealthy_count += 1
            if unhealthy_count >= int(category_config.get("thresholds", {}).get("alb_unhealthy_targets", 1)):
                findings.append(
                    self._finding(
                        category="network",
                        alert_type="alb_unhealthy_targets",
                        severity="high",
                        account=account,
                        title="Unhealthy load balancer targets",
                        message=f"Load balancer {lb.get('LoadBalancerName')} has {unhealthy_count} unhealthy targets.",
                        recommended_action="Inspect target group health checks, application logs, and recent deploys/network changes.",
                        resource_id=lb_arn,
                        resource_type="load_balancer",
                        metric_value=float(unhealthy_count),
                    )
                )
            dimensions = [{"Name": "LoadBalancer", "Value": lb_arn.split("loadbalancer/")[-1]}]
            latency_seconds = self._latest_statistic(
                cloudwatch,
                namespace="AWS/ApplicationELB",
                metric_name="TargetResponseTime",
                dimensions=dimensions,
                statistic="Average",
                period=300,
                minutes=30,
            )
            if latency_seconds is not None:
                latency_ms = latency_seconds * 1000
                if latency_ms >= float(category_config.get("thresholds", {}).get("alb_latency_ms", 1000)):
                    findings.append(
                        self._finding(
                            category="network",
                            alert_type="alb_latency_high",
                            severity="high",
                            account=account,
                            title="High ALB target latency",
                            message=f"Load balancer {lb.get('LoadBalancerName')} target response time averaged {latency_ms:.0f} ms.",
                            recommended_action="Inspect backend saturation, downstream dependencies, and recent deployment or traffic shifts.",
                            resource_id=lb_arn,
                            resource_type="load_balancer",
                            metric_value=round(latency_ms, 2),
                        )
                    )
        return findings

    async def _evaluate_audit(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        cloudtrail = self._client("cloudtrail")
        end_time = datetime.now(UTC)
        start_time = end_time - timedelta(hours=24)
        self._mark_coverage(coverage_map, account, "cloudtrail", True, "CloudTrail lookup is available.")
        for event_name in sorted(DANGEROUS_CLOUDTRAIL_EVENTS):
            events = self._safe_client_call(
                cloudtrail.lookup_events,
                LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": event_name}],
                StartTime=start_time,
                EndTime=end_time,
                MaxResults=5,
            )
            if events is None:
                self._mark_coverage(coverage_map, account, "cloudtrail", False, "CloudTrail lookup is unavailable for this account.")
                continue
            for event in (events or {}).get("Events", []):
                severity = "critical" if event_name in {"ConsoleLogin", "DeleteTrail", "StopLogging"} else "high"
                event_label_map = {
                    "ConsoleLogin": "Root or console login activity detected",
                    "CreateUser": "IAM user created",
                    "CreateAccessKey": "Access key created",
                    "DeleteTrail": "CloudTrail disabled or deleted",
                    "StopLogging": "CloudTrail logging stopped",
                    "AttachRolePolicy": "Admin policy attached to role",
                    "AttachUserPolicy": "Admin policy attached to user",
                    "PutUserPolicy": "Inline IAM user policy changed",
                    "PutRolePolicy": "Inline IAM role policy changed",
                    "AuthorizeSecurityGroupIngress": "Security group ingress modified",
                    "PutBucketPolicy": "S3 bucket policy modified",
                    "PutBucketAcl": "S3 bucket ACL modified",
                    "DeleteBucket": "S3 bucket deleted",
                    "DeleteKey": "KMS key deleted",
                    "DisableKey": "KMS key disabled",
                }
                findings.append(
                    self._finding(
                        category="audit",
                        alert_type="cloudtrail_dangerous_api",
                        severity=severity,
                        account=account,
                        title=event_label_map.get(event_name, f"CloudTrail event: {event_name}"),
                        message=f"{event_name} was recorded at {event.get('EventTime')} by {event.get('Username') or 'unknown principal'}.",
                        recommended_action="Validate whether the API activity was approved and investigate the actor and affected resource.",
                        resource_id=event.get("EventId"),
                        resource_type="cloudtrail_event",
                        context={"event_name": event_name, "username": event.get("Username")},
                    )
                )
        return findings

    async def _evaluate_ai(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        cloudwatch = self._client("cloudwatch")
        thresholds = category_config.get("thresholds", {})
        metrics = [
            ("Invocations", float(thresholds.get("bedrock_invocations", 1000))),
            ("InputTokenCount", float(thresholds.get("bedrock_input_tokens", 1000000))),
            ("InvocationLatency", float(thresholds.get("bedrock_latency_ms", 5000))),
        ]
        for metric_name, threshold in metrics:
            datapoint = self._latest_statistic(
                cloudwatch,
                namespace="AWS/Bedrock",
                metric_name=metric_name,
                dimensions=[],
                statistic="Sum" if metric_name != "InvocationLatency" else "Average",
                period=3600,
                minutes=120,
            )
            if datapoint is None or datapoint < threshold:
                continue
            severity = "critical" if metric_name == "InvocationLatency" and datapoint >= threshold * 2 else "high"
            findings.append(
                self._finding(
                    category="ai_ml",
                    alert_type=f"bedrock_{metric_name.lower()}_spike",
                    severity=severity,
                    account=account,
                    title=f"Bedrock {metric_name} spike",
                    message=f"Bedrock metric {metric_name} reached {datapoint:.2f} over the recent monitoring window.",
                    recommended_action="Review model consumers, prompting patterns, quotas, and abuse controls.",
                    resource_id=metric_name,
                    resource_type="bedrock_metric",
                    metric_value=round(float(datapoint), 2),
                )
            )
        return findings

    async def _evaluate_observability(
        self,
        account: Dict[str, Any],
        category_config: Dict[str, Any],
        coverage_map: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        findings: List[Dict[str, Any]] = []
        cloudwatch = self._client("cloudwatch")
        alarm_response = self._safe_client_call(cloudwatch.describe_alarms, StateValue="ALARM", MaxRecords=50)
        self._mark_coverage(
            coverage_map,
            account,
            "cloudwatch",
            alarm_response is not None,
            "CloudWatch alarms and metrics are available." if alarm_response is not None else "CloudWatch read access is unavailable.",
        )
        alarm_count = len((alarm_response or {}).get("MetricAlarms", []))
        if alarm_count >= int(category_config.get("thresholds", {}).get("alarm_count", 1)):
            findings.append(
                self._finding(
                    category="observability",
                    alert_type="alarm_state_change",
                    severity="medium" if alarm_count < 3 else "high",
                    account=account,
                    title="CloudWatch alarms are active",
                    message=f"{alarm_count} CloudWatch alarms are currently in ALARM state.",
                    recommended_action="Review the alarm set and prioritize the highest-severity active failures.",
                    resource_type="cloudwatch_alarm",
                    metric_value=float(alarm_count),
                )
            )
        return findings

    def _latest_statistic(
        self,
        cloudwatch_client,
        *,
        namespace: str,
        metric_name: str,
        dimensions: List[Dict[str, str]],
        statistic: str,
        period: int,
        minutes: int,
    ) -> Optional[float]:
        end = datetime.now(UTC)
        start = end - timedelta(minutes=minutes)
        response = self._safe_client_call(
            cloudwatch_client.get_metric_statistics,
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dimensions,
            StartTime=start,
            EndTime=end,
            Period=period,
            Statistics=[statistic],
        )
        datapoints = (response or {}).get("Datapoints", [])
        if not datapoints:
            return None
        latest = sorted(datapoints, key=lambda item: item.get("Timestamp"))[-1]
        return float(latest.get(statistic))

    async def _upsert_findings(
        self,
        store: Dict[str, Any],
        config: Dict[str, Any],
        findings: List[Dict[str, Any]],
        actor: str,
        due_only: bool,
        categories_checked: List[str],
        accounts_checked: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        now_iso = self._now_iso()
        suppression_minutes = int(config.get("suppression_minutes", 120))
        notifications_enabled = self._notifications_allowed(actor, due_only)
        auto_resolve_after = int(config.get("auto_resolve_after_minutes", 180))
        incidents = list(store.get("incidents", []))
        by_fingerprint = {item["fingerprint"]: item for item in incidents}
        seen_fingerprints: Set[str] = set()
        new_incidents = 0
        updated_incidents = 0
        resolved_incidents = 0
        notifications_to_send: Dict[str, Dict[str, Any]] = {}

        for finding in findings:
            seen_fingerprints.add(finding["fingerprint"])
            existing = by_fingerprint.get(finding["fingerprint"])
            if existing:
                previous_status = existing.get("status")
                previous_severity = existing.get("severity", "low")
                previous_signature = existing.get("notification_signature") or self._notification_signature(existing)
                existing["last_seen_at"] = now_iso
                existing["occurrence_count"] = int(existing.get("occurrence_count", 1)) + 1
                existing["status"] = "active"
                existing["message"] = finding["message"]
                existing["recommended_action"] = finding["recommended_action"]
                severity_escalated = SEVERITY_ORDER.get(finding["severity"], 0) > SEVERITY_ORDER.get(previous_severity, 0)
                if severity_escalated:
                    existing["severity"] = finding["severity"]
                current_signature = self._notification_signature(existing)
                signature_changed = current_signature != previous_signature
                should_notify = existing.get("last_notified_at") is None or previous_status != "active" or severity_escalated
                if not should_notify and signature_changed:
                    last_notified_at = existing.get("last_notified_at")
                    if last_notified_at:
                        try:
                            last_dt = datetime.fromisoformat(last_notified_at)
                            should_notify = datetime.now(UTC) - last_dt >= timedelta(minutes=suppression_minutes)
                        except ValueError:
                            should_notify = True
                    else:
                        should_notify = True
                existing["notification_signature"] = current_signature
                if should_notify and notifications_enabled:
                    notifications_to_send[existing["fingerprint"]] = existing
                updated_incidents += 1
                continue

            incident = {
                "id": uuid4().hex,
                "fingerprint": finding["fingerprint"],
                "status": "active",
                "first_seen_at": now_iso,
                "last_seen_at": now_iso,
                "last_notified_at": None,
                "occurrence_count": 1,
                **finding,
            }
            incident["notification_signature"] = self._notification_signature(incident)
            incidents.insert(0, incident)
            by_fingerprint[incident["fingerprint"]] = incident
            if notifications_enabled:
                notifications_to_send[incident["fingerprint"]] = incident
            new_incidents += 1

        stale_cutoff = datetime.now(UTC) - timedelta(minutes=auto_resolve_after)
        for incident in incidents:
            if incident.get("status") != "active":
                continue
            if incident.get("fingerprint") in seen_fingerprints:
                continue
            if incident.get("category") not in categories_checked:
                continue
            if incident.get("account_key") not in {item.get("id") for item in accounts_checked}:
                continue
            try:
                last_seen = datetime.fromisoformat(incident.get("last_seen_at"))
            except Exception:  # nosec B110
                continue
            if last_seen <= stale_cutoff:
                incident["status"] = "resolved"
                incident["resolved_at"] = now_iso
                resolved_incidents += 1

        notifications_sent = 0
        teams_cfg = config.get("teams", {})
        min_sev = teams_cfg.get("minimum_severity", "medium")
        if notifications_enabled and teams_cfg.get("enabled", True):
            for incident in notifications_to_send.values():
                if SEVERITY_ORDER.get(incident.get("severity", "low"), 0) < SEVERITY_ORDER.get(min_sev, 0):
                    continue
                title, message = self._format_teams_message(incident)
                result = await get_notification_service().send_notification(
                    "teams",
                    title,
                    message,
                    payload={"teams_card": self._format_teams_card_payload(incident)},
                    source=f"monitoring:{incident['category']}",
                )
                incident["last_notified_at"] = now_iso if result.get("status") == "sent" else incident.get("last_notified_at")
                if result.get("status") == "sent":
                    notifications_sent += 1

        run = {
            "id": run_id or uuid4().hex,
            "status": "completed",
            "started_at": now_iso,
            "completed_at": self._now_iso(),
            "actor": actor,
            "categories_checked": categories_checked,
            "accounts_checked": [item.get("id") for item in accounts_checked],
            "findings_detected": len(findings),
            "new_incidents": new_incidents,
            "updated_incidents": updated_incidents,
            "resolved_incidents": resolved_incidents,
            "notifications_sent": notifications_sent,
            "error": None,
            "updated_at": self._now_iso(),
            "notifications_mode": "scheduled" if notifications_enabled else "manual-silent",
        }

        store["incidents"] = incidents[:500]
        if run_id:
            updated = False
            for existing_run in store["runs"]:
                if existing_run.get("id") == run_id:
                    existing_run.update(run)
                    updated = True
                    break
            if not updated:
                store["runs"].insert(0, run)
        else:
            store["runs"].insert(0, run)
        store["runs"] = store["runs"][:200]
        with self._lock:
            self._save(store)

        return {
            "success": True,
            "summary": {
                "categories_checked": categories_checked,
                "accounts_checked": [item.get("id") for item in accounts_checked],
                "findings_detected": len(findings),
                "new_incidents": new_incidents,
                "updated_incidents": updated_incidents,
                "resolved_incidents": resolved_incidents,
                "notifications_sent": notifications_sent,
            },
            "run": run,
            "incidents": findings[:20],
        }

    def _format_teams_message(self, incident: Dict[str, Any]) -> Tuple[str, str]:
        account_label = incident.get("account_name") or incident.get("account_key") or "default"
        region = incident.get("region") or settings.AWS_REGION
        resource = incident.get("resource_id") or "account scope"
        title = f"[{incident.get('severity', 'medium').upper()}] {incident.get('title')}"
        message = (
            f"Category: {incident.get('category')}\n\n"
            f"Account: {account_label}\n\n"
            f"Region: {region}\n\n"
            f"Resource: {resource}\n\n"
            f"Issue: {incident.get('message')}\n\n"
            f"Recommended action: {incident.get('recommended_action')}\n\n"
            f"Dashboard: {incident.get('dashboard_link')}\n\n"
            f"Detected at: {incident.get('detected_at')}"
        )
        return title, message

    def _format_teams_card_payload(self, incident: Dict[str, Any]) -> Dict[str, Any]:
        severity = (incident.get("severity") or "medium").lower()
        theme_map = {
            "critical": "C62828",
            "high": "F97316",
            "medium": "F59E0B",
            "low": "2563EB",
        }
        subtitle_map = {
            "critical": "Immediate action required",
            "high": "Attention required",
            "medium": "Monitor and plan",
            "low": "Review when available",
        }
        account_name = incident.get("account_name") or incident.get("account_key") or "Default"
        account_id = incident.get("account_id") or "msp"
        category = incident.get("category") or "monitoring"
        resource_type = incident.get("resource_type") or category
        resource_id = incident.get("resource_id") or "account scope"
        service_label = self._service_label(incident)
        dashboard_base = (settings.FRONTEND_URL or "").rstrip("/")
        dashboard_path = incident.get("dashboard_link") or "/alerts"
        dashboard_url = f"{dashboard_base}{dashboard_path}" if dashboard_base else dashboard_path

        facts = [
            {"name": "SEVERITY", "value": severity.upper()},
            {"name": "ACCOUNT", "value": account_name},
            {"name": "ACCOUNT NUMBER", "value": account_id},
            {"name": "SERVICE", "value": service_label},
            {"name": "RESOURCE", "value": resource_id},
            {"name": "TYPE", "value": resource_type.replace("_", " ").title()},
            {"name": "REGION", "value": incident.get("region") or settings.AWS_REGION},
            {"name": "DETECTED", "value": incident.get("detected_at") or self._now_iso()},
        ]

        return {
            "summary": incident.get("title") or "AWS alert",
            "themeColor": theme_map.get(severity, "2563EB"),
            "title": f"{severity.upper()} ALERT",
            "text": subtitle_map.get(severity, "AWS monitoring alert"),
            "sections": [
                {
                    "activityTitle": incident.get("title") or "AWS alert detected",
                    "activitySubtitle": subtitle_map.get(severity, "Attention required"),
                    "facts": facts,
                    "text": (
                        f"Reason: {incident.get('message')}\n\n"
                        f"Recommended action: {incident.get('recommended_action')}"
                    ),
                    "markdown": True,
                }
            ],
            "potentialAction": [
                {
                    "@type": "OpenUri",
                    "name": "Dashboard",
                    "targets": [{"os": "default", "uri": dashboard_url}],
                }
            ],
        }

    def _service_label(self, incident: Dict[str, Any]) -> str:
        context = incident.get("context") or {}
        if isinstance(context, dict):
            root_cause = context.get("root_cause")
            if isinstance(root_cause, dict) and root_cause.get("name"):
                return str(root_cause["name"])
            if context.get("product"):
                return str(context["product"])
            if context.get("type"):
                return str(context["type"])
            if context.get("alarm_name"):
                return str(context["alarm_name"])

        resource_type = incident.get("resource_type") or ""
        resource_id = incident.get("resource_id") or ""
        if resource_type == "aws_service" and resource_id:
            return resource_id
        if resource_type == "cloudwatch_alarm":
            return "CloudWatch"
        if resource_type == "ecs_service":
            return "Amazon ECS"
        if resource_type == "rds_instance":
            return "Amazon RDS"
        if resource_type == "load_balancer":
            return "Elastic Load Balancing"
        if resource_type == "ec2_instance":
            return "Amazon EC2"
        if resource_type == "s3_bucket":
            return "Amazon S3"
        return resource_type.replace("_", " ").title() if resource_type else (incident.get("category") or "AWS").title()


_monitoring_service: Optional[MonitoringService] = None


def get_monitoring_service() -> MonitoringService:
    global _monitoring_service
    if _monitoring_service is None:
        _monitoring_service = MonitoringService()
    return _monitoring_service
