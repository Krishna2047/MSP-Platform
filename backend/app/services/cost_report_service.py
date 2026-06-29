"""
Async report generation for cost intelligence exports.

Reports are generated from live analytics payloads and stored on local disk for
download by the API layer. When an S3 bucket is configured, the completed
artifact is also uploaded for EC2-friendly lifecycle management.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from app.services.cost_explorer_service import REPORTS_DIR, get_cost_explorer_service
from app.services.notification_service import get_notification_service

logger = logging.getLogger(__name__)

STORE_PATH = REPORTS_DIR / "report_jobs.json"


class CostReportService:
    def __init__(self):
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._lock = Lock()
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        self._ensure_store()

    def _ensure_store(self):
        if not STORE_PATH.exists():
            STORE_PATH.write_text(json.dumps({"jobs": []}, indent=2), encoding="utf-8")

    def _load_store(self) -> Dict[str, Any]:
        self._ensure_store()
        return json.loads(STORE_PATH.read_text(encoding="utf-8"))

    def _save_store(self, payload: Dict[str, Any]):
        STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _persist_job(self, job: Dict[str, Any]):
        with self._lock:
            store = self._load_store()
            jobs = {item["id"]: item for item in store.get("jobs", [])}
            jobs[job["id"]] = self._serialize_job(job)
            store["jobs"] = sorted(jobs.values(), key=lambda item: item["created_at"], reverse=True)
            self._save_store(store)

    def _job_payload(self, report_id: str) -> Dict[str, Any]:
        if report_id in self._jobs:
            return self._jobs[report_id]
        for item in self._load_store().get("jobs", []):
            if item["id"] == report_id:
                self._jobs[report_id] = item
                return item
        raise KeyError(f"Unknown report {report_id}")

    def _serialize_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "id",
            "name",
            "type",
            "format",
            "status",
            "created_at",
            "completed_at",
            "filters",
            "schedule",
            "delivery",
            "file_path",
            "size_bytes",
            "error",
            "download_url",
            "s3_key",
            "summary",
        }
        return {key: value for key, value in job.items() if key in allowed}

    async def create_report(
        self,
        report_name: str,
        report_type: str,
        output_format: str,
        filters: Optional[Dict[str, Any]] = None,
        schedule: Optional[Dict[str, Any]] = None,
        delivery: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        report_id = uuid4().hex
        job = {
            "id": report_id,
            "name": report_name,
            "type": report_type,
            "format": output_format.lower(),
            "status": "queued",
            "created_at": datetime.utcnow().isoformat(),
            "filters": filters or {},
            "schedule": schedule or {},
            "delivery": delivery or {},
            "file_path": None,
            "download_url": None,
            "s3_key": None,
            "summary": None,
            "error": None,
        }
        self._jobs[report_id] = job
        self._persist_job(job)
        asyncio.create_task(self._generate(report_id))
        return job

    async def _generate(self, report_id: str):
        job = self._job_payload(report_id)
        job["status"] = "running"
        self._persist_job(job)

        try:
            payload = await self._build_payload(report_id, job)
            file_path = self._write_export(report_id, job["format"], payload)
            job["status"] = "completed"
            job["file_path"] = str(file_path)
            job["size_bytes"] = file_path.stat().st_size
            job["completed_at"] = datetime.utcnow().isoformat()
            job["summary"] = {
                "total_cost": payload["dashboard"]["summary"]["total_cost"],
                "forecast_30d": payload["forecast_30d"]["predicted_total"],
                "anomaly_count": payload["anomalies"]["summary"]["count"],
            }
            await self._upload_to_s3_if_configured(job, file_path)
            await self._deliver_if_requested(job, payload)
        except Exception as exc:
            logger.error("Failed to generate report %s: %s", report_id, exc, exc_info=True)
            job["status"] = "failed"
            job["error"] = str(exc)
            job["completed_at"] = datetime.utcnow().isoformat()
        finally:
            self._persist_job(job)

    async def _build_payload(self, report_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
        service = get_cost_explorer_service()
        filters = job["filters"]
        dashboard = await service.get_dashboard_data(**filters)
        forecast_30d = await service.get_forecast(horizon_days=30, **filters)
        forecast_90d = await service.get_forecast(horizon_days=90, **filters)
        service_forecast = await service.get_forecast(horizon_days=30, group_by="service", **filters)
        anomalies = await service.get_anomalies(**filters)
        comparison = await service.get_comparison(compare_by="service", **filters)
        drilldown = await service.get_drilldown(path="service,account,region", **filters)
        report_sections = self._sections_for_type(job["type"])
        return {
            "report": {
                "id": report_id,
                "name": job["name"],
                "type": job["type"],
                "generated_at": datetime.utcnow().isoformat(),
                "sections": report_sections,
            },
            "filters": filters,
            "dashboard": dashboard,
            "forecast_30d": forecast_30d,
            "forecast_90d": forecast_90d,
            "service_forecast": service_forecast,
            "anomalies": anomalies,
            "comparison": comparison,
            "drilldown": drilldown,
        }

    def _sections_for_type(self, report_type: str) -> List[str]:
        section_map = {
            "executive-summary": ["summary", "forecast", "anomalies", "comparison"],
            "cost-analysis": ["summary", "service-breakdown", "account-breakdown", "comparison"],
            "budget-report": ["summary", "budget", "forecast"],
            "forecast-report": ["forecast", "service-forecast", "budget"],
            "anomaly-report": ["anomalies", "root-cause", "comparison"],
            "optimization-report": ["summary", "anomalies", "service-breakdown"],
            "chargeback-report": ["account-breakdown", "service-breakdown", "drilldown"],
        }
        return section_map.get(report_type, ["summary", "forecast", "anomalies", "comparison"])

    async def _upload_to_s3_if_configured(self, job: Dict[str, Any], file_path: Path):
        bucket = os.getenv("COST_REPORTS_S3_BUCKET")
        if not bucket:
            return
        key = f"reports/{job['id']}/{file_path.name}"
        try:
            get_cost_explorer_service()._client("s3").upload_file(str(file_path), bucket, key)
            job["s3_key"] = key
            job["download_url"] = f"s3://{bucket}/{key}"
        except Exception as exc:
            logger.warning("S3 upload failed for report %s: %s", job["id"], exc)

    async def _deliver_if_requested(self, job: Dict[str, Any], payload: Dict[str, Any]):
        delivery = job.get("delivery") or {}
        if not delivery:
            return
        notification_service = get_notification_service()
        channels = delivery.get("channels") or []
        message = (
            f"Report {job['name']} completed.\n"
            f"Total spend: ${payload['dashboard']['summary']['total_cost']:.2f}\n"
            f"30d forecast: ${payload['forecast_30d']['predicted_total']:.2f}\n"
            f"Anomalies: {payload['anomalies']['summary']['count']}"
        )
        for channel in channels:
            await notification_service.send_notification(
                channel,
                f"Cost report ready: {job['name']}",
                message,
                payload=delivery,
                source=f"report:{job['id']}",
            )

    def _write_export(self, report_id: str, output_format: str, payload: Dict[str, Any]) -> Path:
        if output_format == "json":
            path = REPORTS_DIR / f"{report_id}.json"
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return path
        if output_format == "csv":
            return self._write_csv(report_id, payload)
        if output_format in {"xlsx", "excel"}:
            return self._write_excel(report_id, payload)
        if output_format == "pdf":
            return self._write_pdf(report_id, payload)
        raise ValueError(f"Unsupported report format: {output_format}")

    def _write_csv(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["section", "name", "value", "extra"])
            writer.writerow(["summary", "total_cost", payload["dashboard"]["summary"]["total_cost"], payload["dashboard"]["summary"]["period"]["start"]])
            writer.writerow(["summary", "forecast_30d", payload["forecast_30d"]["predicted_total"], payload["forecast_30d"].get("confidence_score", "")])
            for point in payload["dashboard"]["timeseries"]:
                writer.writerow(["timeseries", point["date"], point["cost"], point.get("usage_quantity", 0)])
            for item in payload["dashboard"]["by_service"]:
                writer.writerow(["service", item["name"], item["value"], item["percentage"]])
            for item in payload["dashboard"]["by_account"]:
                writer.writerow(["account", item["name"], item["value"], item["percentage"]])
            for item in payload["anomalies"]["anomalies"]:
                writer.writerow(["anomaly", item["date"], item["actual_cost"], item["severity"]])
            for item in payload["comparison"]["items"]:
                writer.writerow(["comparison", item["name"], item["current"], item["delta"]])
        return path

    def _add_sheet_title(self, ws, title: str):
        ws["A1"] = title
        ws["A1"].font = Font(bold=True, size=14, color="FFFFFF")
        ws["A1"].fill = PatternFill("solid", fgColor="1D4ED8")

    def _write_excel(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.xlsx"
        workbook = Workbook()

        summary_ws = workbook.active
        summary_ws.title = "Executive Summary"
        self._add_sheet_title(summary_ws, "AWS Cost Intelligence Report")
        summary_ws.append([])
        summary_ws.append(["Report", payload["report"]["name"]])
        summary_ws.append(["Type", payload["report"]["type"]])
        summary_ws.append(["Generated", payload["report"]["generated_at"]])
        summary_ws.append(["Total Cost", payload["dashboard"]["summary"]["total_cost"]])
        summary_ws.append(["Avg Daily", payload["dashboard"]["summary"]["average_daily"]])
        summary_ws.append(["30D Forecast", payload["forecast_30d"]["predicted_total"]])
        summary_ws.append(["90D Forecast", payload["forecast_90d"]["predicted_total"]])
        summary_ws.append(["Anomalies", payload["anomalies"]["summary"]["count"]])

        sheets = {
            "Timeseries": (["Date", "Cost", "Usage Quantity"], payload["dashboard"]["timeseries"], lambda item: [item["date"], item["cost"], item["usage_quantity"]]),
            "Services": (["Service", "Value", "Percentage"], payload["dashboard"]["by_service"], lambda item: [item["name"], item["value"], item["percentage"]]),
            "Accounts": (["Account", "Value", "Percentage"], payload["dashboard"]["by_account"], lambda item: [item["name"], item["value"], item["percentage"]]),
            "Forecast": (["Date", "Forecast", "Lower", "Upper"], payload["forecast_30d"].get("points", []), lambda item: [item["date"], item["forecast"], item["lower"], item["upper"]]),
            "Anomalies": (["Date", "Actual", "Expected", "Delta", "Severity"], payload["anomalies"]["anomalies"], lambda item: [item["date"], item["actual_cost"], item["expected_cost"], item["delta"], item["severity"]]),
            "Comparison": (["Dimension", "Current", "Previous", "Delta", "Delta %"], payload["comparison"]["items"], lambda item: [item["name"], item["current"], item["previous"], item["delta"], item["delta_percentage"]]),
        }
        for sheet_name, (headers, rows, mapper) in sheets.items():
            ws = workbook.create_sheet(sheet_name)
            self._add_sheet_title(ws, sheet_name)
            ws.append([])
            ws.append(headers)
            for row in rows:
                ws.append(mapper(row))

        workbook.save(path)
        return path

    def _write_pdf(self, report_id: str, payload: Dict[str, Any]) -> Path:
        path = REPORTS_DIR / f"{report_id}.pdf"
        lines = [
            f"AWS Cost Intelligence Report: {payload['report']['name']}",
            f"Type: {payload['report']['type']}",
            f"Generated: {payload['report']['generated_at']}",
            "",
            f"Total cost: ${payload['dashboard']['summary']['total_cost']:.2f}",
            f"Average daily cost: ${payload['dashboard']['summary']['average_daily']:.2f}",
            f"Forecast 30 days: ${payload['forecast_30d']['predicted_total']:.2f}",
            f"Forecast 90 days: ${payload['forecast_90d']['predicted_total']:.2f}",
            f"Anomalies detected: {payload['anomalies']['summary']['count']}",
            "",
            "Top services:",
        ]
        for item in payload["dashboard"]["by_service"][:8]:
            lines.append(f"- {item['name']}: ${item['value']:.2f} ({item['percentage']}%)")
        lines.extend(["", "Largest comparison deltas:"])
        for item in payload["comparison"]["items"][:8]:
            lines.append(f"- {item['name']}: delta ${item['delta']:.2f} ({item['delta_percentage']}%)")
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

    async def list_reports(self) -> Dict[str, Any]:
        store = self._load_store()
        merged = {item["id"]: item for item in store.get("jobs", [])}
        for report_id, job in self._jobs.items():
            merged[report_id] = self._serialize_job(job)
        items = sorted(merged.values(), key=lambda item: item["created_at"], reverse=True)
        return {"reports": items}

    async def get_report(self, report_id: str) -> Dict[str, Any]:
        return self._job_payload(report_id)


_report_service: Optional[CostReportService] = None


def get_cost_report_service() -> CostReportService:
    global _report_service
    if _report_service is None:
        _report_service = CostReportService()
    return _report_service
