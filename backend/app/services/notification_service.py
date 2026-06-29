"""
Notification delivery and alert rules service.

Supports real outbound delivery for:
- Teams webhooks
- Slack webhooks
- SMTP email

Configuration and delivery history are persisted to local JSON storage so the
feature works immediately in the current deployment shape.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional
from uuid import uuid4

import requests
import boto3

from app.services.platform_admin_service import get_platform_admin_service

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_PATH = DATA_DIR / "notification_store.json"

DEFAULT_STORE = {
    "rules": [],
    "history": [],
}


class NotificationService:
    def __init__(self):
        self._lock = Lock()
        self._ensure_store()

    def _ensure_store(self):
        if not STORE_PATH.exists():
            STORE_PATH.write_text(json.dumps(DEFAULT_STORE, indent=2), encoding="utf-8")

    def _s3_bucket(self) -> str:
        return (
            os.getenv("NOTIFICATION_STORE_S3_BUCKET", "").strip()
            or os.getenv("PLATFORM_ADMIN_STORE_S3_BUCKET", "").strip()
            or os.getenv("COST_REPORTS_S3_BUCKET", "").strip()
            or os.getenv("INFRACOST_UPLOAD_BUCKET", "").strip()
        )

    def _s3_key(self) -> str:
        return os.getenv("NOTIFICATION_STORE_S3_KEY", "notifications/notification_store.json").strip()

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
            logger.info("Notification store not loaded from S3: %s", exc)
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
            logger.warning("Failed to persist notification store to S3: %s", exc)

    def _load(self) -> Dict[str, Any]:
        self._ensure_store()
        s3_payload = self._load_from_s3()
        if s3_payload is not None:
            STORE_PATH.write_text(json.dumps(s3_payload, indent=2), encoding="utf-8")
            return s3_payload
        return json.loads(STORE_PATH.read_text(encoding="utf-8"))

    def _save(self, payload: Dict[str, Any]):
        STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self._persist_to_s3(payload)

    def _append_history(self, store: Dict[str, Any], entry: Dict[str, Any]):
        store["history"].insert(0, entry)
        store["history"] = store["history"][:300]

    async def list_rules(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._load()["rules"]

    async def create_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            rule = {
                "id": uuid4().hex,
                "name": payload["name"],
                "type": payload["type"],
                "threshold": payload.get("threshold"),
                "severity": payload.get("severity", "medium"),
                "channels": payload.get("channels", []),
                "enabled": payload.get("enabled", True),
                "created_at": datetime.utcnow().isoformat(),
            }
            store["rules"].append(rule)
            self._save(store)
            return rule

    async def update_rule(self, rule_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            store = self._load()
            for rule in store["rules"]:
                if rule["id"] == rule_id:
                    rule.update({key: value for key, value in payload.items() if value is not None})
                    self._save(store)
                    return rule
            raise KeyError("Rule not found")

    async def delete_rule(self, rule_id: str):
        with self._lock:
            store = self._load()
            before = len(store["rules"])
            store["rules"] = [rule for rule in store["rules"] if rule["id"] != rule_id]
            if len(store["rules"]) == before:
                raise KeyError("Rule not found")
            self._save(store)

    async def history(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._load()["history"]

    async def test_channel(self, channel: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        message = payload.get("message") or f"MSP Assistant test notification for {channel}"
        title = payload.get("title") or "MSP Assistant Notification Test"
        result = await self.send_notification(channel, title, message, payload=payload, source="manual-test")
        return result

    async def send_notification(
        self,
        channel: str,
        title: str,
        message: str,
        payload: Optional[Dict[str, Any]] = None,
        source: str = "rule-engine",
    ) -> Dict[str, Any]:
        config = await get_platform_admin_service().get_webhooks()
        status = "failed"
        response_text = ""
        target = ""

        try:
            if channel == "teams":
                target = (payload or {}).get("webhook_url") or config["teams"].get("webhook_url", "")
                if not target:
                    raise ValueError("Teams webhook URL is not configured")
                status, response_text = self._send_teams_webhook(target, title, message, payload or {})
            elif channel == "slack":
                target = (payload or {}).get("webhook_url") or config["slack"].get("webhook_url", "")
                if not target:
                    raise ValueError("Slack webhook URL is not configured")
                response = requests.post(
                    target,
                    json={
                        "text": f"*{title}*\n{message}",
                        "channel": (payload or {}).get("channel") or config["slack"].get("channel"),
                    },
                    timeout=10,
                )
                response.raise_for_status()
                response_text = response.text[:500]
                status = "sent"
            elif channel == "email":
                target = (payload or {}).get("to") or (payload or {}).get("email") or (await get_platform_admin_service().get_settings())["alert_email"]
                if not target:
                    raise ValueError("Alert email recipient is not configured")
                self._send_email(target, title, message)
                response_text = "Email accepted by SMTP client"
                status = "sent"
            else:
                raise ValueError(f"Unsupported channel: {channel}")
        except Exception as exc:
            response_text = self._public_error_message(channel, exc)
            logger.error("Notification delivery failed for %s: %s", channel, exc, exc_info=True)

        history_entry = {
            "id": uuid4().hex,
            "timestamp": datetime.utcnow().isoformat(),
            "channel": channel,
            "target": target,
            "title": title,
            "message": message,
            "status": status,
            "response": response_text,
            "source": source,
        }
        with self._lock:
            store = self._load()
            self._append_history(store, history_entry)
            self._save(store)
        return history_entry

    def _send_teams_webhook(self, target: str, title: str, message: str, payload: Optional[Dict[str, Any]] = None) -> tuple[str, str]:
        teams_card = (payload or {}).get("teams_card") if isinstance(payload, dict) else None
        primary_payload = teams_card or {
            "@type": "MessageCard",
            "@context": "https://schema.org/extensions",
            "summary": title,
            "themeColor": "0076D7",
            "title": title,
            "text": message,
        }
        if "@type" not in primary_payload:
            primary_payload["@type"] = "MessageCard"
        if "@context" not in primary_payload:
            primary_payload["@context"] = "https://schema.org/extensions"
        fallback_payload = {
            "text": f"**{title}**\n\n{message}",
        }

        first_response = requests.post(target, json=primary_payload, timeout=10)
        if 200 <= first_response.status_code < 300:
            return "sent", (first_response.text or "Teams accepted MessageCard payload.")[:500]

        logger.warning(
            "Teams MessageCard delivery returned %s. Retrying with plain text payload.",
            first_response.status_code,
        )

        second_response = requests.post(target, json=fallback_payload, timeout=10)
        if 200 <= second_response.status_code < 300:
            return "sent", (second_response.text or "Teams accepted plain text payload.")[:500]

        first_excerpt = (first_response.text or "").strip()[:240]
        second_excerpt = (second_response.text or "").strip()[:240]
        raise RuntimeError(
            f"Teams webhook rejected both payload formats. "
            f"MessageCard={first_response.status_code} {first_excerpt}; "
            f"PlainText={second_response.status_code} {second_excerpt}"
        )

    def _public_error_message(self, channel: str, exc: Exception) -> str:
        message = str(exc)
        if "not configured" in message.lower():
            return f"{channel.title()} delivery is not configured yet. Save a valid destination and try again."
        if "Invalid URL" in message:
            return f"{channel.title()} delivery is using an invalid webhook URL. Update the webhook settings and try again."
        if "SMTP_HOST" in message:
            return "Email delivery is not configured yet. Set SMTP configuration before testing email."
        return f"{channel.title()} delivery failed. Check the integration settings and try again."

    def _send_email(self, recipient: str, subject: str, body: str):
        host = os.getenv("SMTP_HOST")
        port = int(os.getenv("SMTP_PORT", "587"))
        username = os.getenv("SMTP_USERNAME")
        password = os.getenv("SMTP_PASSWORD")
        sender = os.getenv("SMTP_FROM_EMAIL", username or "alerts@example.com")
        if not host:
            raise RuntimeError("SMTP_HOST is not configured")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = recipient
        msg.set_content(body)

        with smtplib.SMTP(host, port, timeout=10) as smtp:
            smtp.starttls()
            if username and password:
                smtp.login(username, password)
            smtp.send_message(msg)

    async def evaluate_alert(
        self,
        alert_type: str,
        severity: str,
        metric_value: float,
        context: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        rules = await self.list_rules()
        deliveries = []
        for rule in rules:
            if not rule.get("enabled", True):
                continue
            if rule["type"] != alert_type:
                continue
            threshold = rule.get("threshold")
            if threshold is not None and metric_value < float(threshold):
                continue
            if severity and rule.get("severity") and severity.lower() != str(rule.get("severity")).lower():
                continue
            title = f"{alert_type} alert triggered"
            message = context.get("message") or f"{alert_type} reached value {metric_value}"
            for channel in rule.get("channels", []):
                deliveries.append(await self.send_notification(channel, title, message, source=f"rule:{rule['id']}"))
        return deliveries


_notification_service: Optional[NotificationService] = None


def get_notification_service() -> NotificationService:
    global _notification_service
    if _notification_service is None:
        _notification_service = NotificationService()
    return _notification_service
