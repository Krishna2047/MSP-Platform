"""
Platform administration service with lightweight persistent storage.

This provides working user management, webhook settings, platform settings,
and audit logs without requiring a separate database migration in the current
project state.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional
from uuid import uuid4

import boto3

from app.services.cache_service import get_cache_service

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_PATH = DATA_DIR / "platform_admin_store.json"

DEFAULT_STORE = {
    "users": [
        {
            "id": "admin-seed",
            "name": "Platform Admin",
            "email": "admin@example.com",
            "role": "Admin",
            "status": "Active",
            "last_login": None,
            "created_at": datetime.utcnow().isoformat(),
        }
    ],
    "webhooks": {
        "teams": {
            "enabled": False,
            "webhook_url": "",
            "events": ["cost_anomaly", "security_alert", "optimization_tip"],
        },
        "slack": {
            "enabled": False,
            "webhook_url": "",
            "channel": "#alerts",
            "events": ["cost_anomaly", "budget_alert"],
        },
        "custom": [],
    },
    "settings": {
        "alert_email": "alerts@example.com",
        "report_frequency": "Weekly",
        "enable_24_7_monitoring": True,
        "send_cost_anomaly_notifications": True,
        "auto_remediation_idle_resources": False,
        "dark_mode": "System",
        "timezone": "UTC",
        "currency": "USD",
    },
    "audit_logs": [],
}


class PlatformAdminService:
    def __init__(self):
        self._lock = Lock()
        self._cache = get_cache_service()
        self._cached_store: Optional[Dict[str, Any]] = None
        self._cached_loaded_at: Optional[datetime] = None
        self._ensure_store()

    _LOCAL_STORE_CACHE_SECONDS = 30

    def _ensure_store(self):
        if not STORE_PATH.exists():
            STORE_PATH.write_text(json.dumps(DEFAULT_STORE, indent=2), encoding="utf-8")

    def _store_cache_valid(self) -> bool:
        if self._cached_store is None or self._cached_loaded_at is None:
            return False
        return datetime.now(UTC) - self._cached_loaded_at < timedelta(seconds=self._LOCAL_STORE_CACHE_SECONDS)

    def _s3_bucket(self) -> str:
        return (
            os.getenv("PLATFORM_ADMIN_STORE_S3_BUCKET", "").strip()
            or os.getenv("COST_REPORTS_S3_BUCKET", "").strip()
            or os.getenv("INFRACOST_UPLOAD_BUCKET", "").strip()
        )

    def _s3_key(self) -> str:
        return os.getenv("PLATFORM_ADMIN_STORE_S3_KEY", "platform-admin/platform_admin_store.json").strip()

    def _s3_client(self):
        return boto3.client("s3")

    def _load_from_s3(self) -> Optional[Dict[str, Any]]:
        bucket = self._s3_bucket()
        if not bucket:
            return None
        try:
            response = self._s3_client().get_object(Bucket=bucket, Key=self._s3_key())
            payload = json.loads(response["Body"].read().decode("utf-8"))
            return payload
        except Exception as exc:  # nosec B110
            logger.info("Platform admin store not loaded from S3: %s", exc)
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
            logger.warning("Failed to persist platform admin store to S3: %s", exc)

    def _load(self) -> Dict[str, Any]:
        self._ensure_store()
        if self._store_cache_valid():
            return self._cached_store.copy() if self._cached_store else json.loads(STORE_PATH.read_text(encoding="utf-8"))
        s3_payload = self._load_from_s3()
        if s3_payload is not None:
            STORE_PATH.write_text(json.dumps(s3_payload, indent=2), encoding="utf-8")
            self._cached_store = s3_payload
            self._cached_loaded_at = datetime.now(UTC)
            return s3_payload
        payload = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        self._cached_store = payload
        self._cached_loaded_at = datetime.now(UTC)
        return payload

    def _save(self, payload: Dict[str, Any]):
        STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self._cached_store = payload
        self._cached_loaded_at = datetime.now(UTC)
        self._persist_to_s3(payload)

    def _log(self, store: Dict[str, Any], user_email: str, action: str, details: str):
        store["audit_logs"].insert(
            0,
            {
                "id": uuid4().hex,
                "timestamp": datetime.utcnow().isoformat(),
                "user": user_email,
                "action": action,
                "details": details,
            },
        )
        store["audit_logs"] = store["audit_logs"][:250]

    async def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._load()["users"]

    async def create_user(self, name: str, email: str, role: str, actor: str) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            if any(user["email"].lower() == email.lower() for user in store["users"]):
                raise ValueError("User already exists")
            user = {
                "id": uuid4().hex,
                "name": name,
                "email": email,
                "role": role,
                "status": "Active",
                "last_login": None,
                "created_at": datetime.utcnow().isoformat(),
            }
            store["users"].append(user)
            self._log(store, actor, "Created user", f"{email} as {role}")
            self._save(store)
            return user

    async def update_user(self, user_id: str, updates: Dict[str, Any], actor: str) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            for user in store["users"]:
                if user["id"] == user_id:
                    user.update({key: value for key, value in updates.items() if value is not None})
                    self._log(store, actor, "Updated user", f"{user['email']}")
                    self._save(store)
                    return user
            raise KeyError("User not found")

    async def delete_user(self, user_id: str, actor: str) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            before = len(store["users"])
            remaining = [user for user in store["users"] if user["id"] != user_id]
            if len(remaining) == before:
                raise KeyError("User not found")
            removed = next(user for user in store["users"] if user["id"] == user_id)
            store["users"] = remaining
            self._log(store, actor, "Deleted user", removed["email"])
            self._save(store)
            return {"success": True, "deleted_user": removed["email"]}

    async def get_webhooks(self) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            return store["webhooks"]

    async def configure_webhooks(self, payload: Dict[str, Any], actor: str) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            store["webhooks"].update(payload)
            self._log(store, actor, "Updated webhooks", "Teams/Slack/custom webhook configuration")
            self._save(store)
            return store["webhooks"]

    async def get_settings(self) -> Dict[str, Any]:
        with self._lock:
            return self._load()["settings"]

    async def update_settings(self, updates: Dict[str, Any], actor: str) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            store["settings"].update(updates)
            self._log(store, actor, "Updated settings", "Platform configuration changed")
            self._save(store)
            return store["settings"]

    async def get_audit_logs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._load()["audit_logs"]

    async def get_bootstrap(self) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            return {
                "users": store["users"],
                "webhooks": store["webhooks"],
                "settings": store["settings"],
                "audit_logs": store["audit_logs"],
                "generated_at": datetime.utcnow().isoformat() + "Z",
                "source": "platform-admin-cache",
            }


_platform_admin_service: Optional[PlatformAdminService] = None


def get_platform_admin_service() -> PlatformAdminService:
    global _platform_admin_service
    if _platform_admin_service is None:
        _platform_admin_service = PlatformAdminService()
    return _platform_admin_service
