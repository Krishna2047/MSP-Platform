"""
Infrastructure code analysis, AWS cost estimation, and report generation.

This service supports:
- ZIP uploads containing Terraform/CDK/Helm/Kubernetes repositories
- CloudFormation templates
- Recursive file scanning and resource extraction
- AWS pricing lookups with service-aware fallbacks
- CSV / XLSX / PDF report generation
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import math
import os
import re
import shutil
import tempfile
import zipfile
from html import escape
from urllib.parse import urlparse, unquote
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import boto3
import yaml
from botocore.exceptions import ClientError
from openpyxl import Workbook, load_workbook

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "iac_analyses"
DATA_DIR.mkdir(parents=True, exist_ok=True)
JOB_STORE_PATH = DATA_DIR / "analysis_jobs.json"

TEMPLATE_HINT_PATH = Path(r"C:\Users\Krish\Downloads\AWS - Weekly billing (1).xlsx")

DEFAULT_USAGE_ASSUMPTIONS = {
    "currency": "USD",
    "region": "us-east-1",
    "hours_per_month": 730,
    "ec2_monthly_hours": 730,
    "rds_monthly_hours": 730,
    "nat_gateway_data_gb": 100,
    "cloudfront_data_gb": 200,
    "cloudwatch_logs_gb": 5,
    "cloudwatch_metrics": 20,
    "lambda_requests_million": 1,
    "lambda_duration_gb_seconds": 400000,
    "apigateway_requests_million": 1,
    "athena_scanned_tb": 1,
    "dynamodb_storage_gb": 20,
    "dynamodb_write_units_million": 10,
    "dynamodb_read_units_million": 10,
    "s3_storage_gb": 100,
    "s3_requests_thousand": 100,
    "bedrock_input_tokens_million": 1,
    "bedrock_output_tokens_million": 0.3,
    "opensearch_hours": 730,
    "elasticache_hours": 730,
    "redshift_hours": 730,
}

REGION_LOCATION_MAP = {
    "us-east-1": "US East (N. Virginia)",
    "us-east-2": "US East (Ohio)",
    "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)",
    "ap-south-1": "Asia Pacific (Mumbai)",
    "ap-northeast-1": "Asia Pacific (Tokyo)",
    "ap-northeast-2": "Asia Pacific (Seoul)",
    "eu-west-1": "EU (Ireland)",
    "eu-west-2": "EU (London)",
    "eu-central-1": "EU (Frankfurt)",
}

RESOURCE_SERVICE_MAP = {
    "aws_instance": "AmazonEC2",
    "aws_launch_template": "AmazonEC2",
    "aws_db_instance": "AmazonRDS",
    "aws_rds_cluster_instance": "AmazonRDS",
    "aws_s3_bucket": "AmazonS3",
    "aws_lambda_function": "AWSLambda",
    "aws_nat_gateway": "AmazonVPC",
    "aws_lb": "AmazonEC2",
    "aws_lb_target_group": "AmazonEC2",
    "aws_eks_cluster": "AmazonEKS",
    "aws_eks_node_group": "AmazonEC2",
    "aws_ecs_cluster": "AmazonECS",
    "aws_elasticache_cluster": "AmazonElastiCache",
    "aws_opensearch_domain": "AmazonOpenSearchService",
    "aws_redshift_cluster": "AmazonRedshift",
    "aws_dynamodb_table": "AmazonDynamoDB",
    "aws_cloudfront_distribution": "AmazonCloudFront",
    "aws_api_gateway_rest_api": "AmazonApiGateway",
    "aws_apigatewayv2_api": "AmazonApiGateway",
    "aws_cloudwatch_log_group": "AmazonCloudWatch",
    "aws_athena_workgroup": "AmazonAthena",
    "aws_bedrock_model_invocation_logging_configuration": "AmazonBedrock",
    "AWS::EC2::Instance": "AmazonEC2",
    "AWS::RDS::DBInstance": "AmazonRDS",
    "AWS::S3::Bucket": "AmazonS3",
    "AWS::Lambda::Function": "AWSLambda",
    "AWS::EKS::Cluster": "AmazonEKS",
    "AWS::DynamoDB::Table": "AmazonDynamoDB",
    "AWS::CloudFront::Distribution": "AmazonCloudFront",
    "AWS::ApiGateway::RestApi": "AmazonApiGateway",
}

FALLBACK_MONTHLY_PRICES = {
    "AmazonEC2": 32.0,
    "AmazonRDS": 120.0,
    "AmazonS3": 23.0,
    "AWSLambda": 12.0,
    "AmazonVPC": 38.0,
    "AmazonEKS": 73.0,
    "AmazonECS": 20.0,
    "AmazonDynamoDB": 15.0,
    "AmazonCloudFront": 18.0,
    "AmazonApiGateway": 12.0,
    "AmazonCloudWatch": 10.0,
    "AmazonAthena": 5.0,
    "AmazonOpenSearchService": 180.0,
    "AmazonElastiCache": 90.0,
    "AmazonRedshift": 240.0,
    "AmazonBedrock": 40.0,
    "Unknown": 10.0,
}


@dataclass
class ParsedResource:
    provider: str
    source_path: str
    resource_type: str
    name: str
    region: str
    service: str
    environment: str
    team: str
    project: str
    properties: Dict[str, Any]
    estimated_monthly_cost: float = 0.0
    estimated_daily_cost: float = 0.0
    estimated_yearly_cost: float = 0.0
    pricing_source: str = "fallback"
    optimization_notes: Optional[List[str]] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "source_path": self.source_path,
            "resource_type": self.resource_type,
            "name": self.name,
            "region": self.region,
            "service": self.service,
            "environment": self.environment,
            "team": self.team,
            "project": self.project,
            "properties": self.properties,
            "estimated_monthly_cost": round(self.estimated_monthly_cost, 2),
            "estimated_daily_cost": round(self.estimated_daily_cost, 2),
            "estimated_yearly_cost": round(self.estimated_yearly_cost, 2),
            "pricing_source": self.pricing_source,
            "optimization_notes": self.optimization_notes or [],
        }


ARCHITECTURE_SERVICE_GROUPS = {
    "AmazonVPC": "Network",
    "AmazonEC2": "Compute",
    "AmazonEKS": "Compute",
    "AmazonECS": "Compute",
    "AWSLambda": "Compute",
    "AmazonRDS": "Data",
    "AmazonDynamoDB": "Data",
    "AmazonS3": "Storage",
    "AmazonElastiCache": "Data",
    "AmazonOpenSearchService": "Data",
    "AmazonRedshift": "Data",
    "AmazonCloudFront": "Edge",
    "AmazonApiGateway": "Edge",
    "AmazonCloudWatch": "Observability",
    "AmazonAthena": "Analytics",
    "AmazonBedrock": "AI/ML",
}

ARCHITECTURE_GROUP_COLORS = {
    "Edge": "#dbeafe",
    "Network": "#fef3c7",
    "Compute": "#dcfce7",
    "Data": "#ede9fe",
    "Storage": "#fae8ff",
    "Observability": "#e0f2fe",
    "Analytics": "#ffe4e6",
    "AI/ML": "#ecfccb",
    "Other": "#e5e7eb",
}


class AwsPricingEngine:
    def __init__(self):
        self._pricing = boto3.client("pricing", region_name="us-east-1")
        self._cache: Dict[str, Tuple[float, str]] = {}

    def _key(self, service_code: str, filters: List[Dict[str, str]]) -> str:
        return json.dumps({"service_code": service_code, "filters": filters}, sort_keys=True)

    def lookup_first_price(self, service_code: str, filters: List[Dict[str, str]]) -> Optional[Tuple[float, str]]:
        key = self._key(service_code, filters)
        if key in self._cache:
            return self._cache[key]
        try:
            response = self._pricing.get_products(ServiceCode=service_code, Filters=filters, MaxResults=10)
            for item in response.get("PriceList", []):
                data = json.loads(item)
                terms = data.get("terms", {}).get("OnDemand", {})
                for term in terms.values():
                    for dimension in term.get("priceDimensions", {}).values():
                        usd = dimension.get("pricePerUnit", {}).get("USD")
                        if usd not in {None, ""}:
                            value = float(Decimal(usd))
                            unit = dimension.get("unit", "Hrs")
                            self._cache[key] = (value, unit)
                            return self._cache[key]
        except Exception as exc:
            logger.warning("Pricing API lookup failed for %s: %s", service_code, exc)
        return None


class InfracostService:
    def __init__(self):
        self._lock = Lock()
        self._job_lock = Lock()
        self._pricing = AwsPricingEngine()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._ensure_job_store()

    def _ensure_job_store(self):
        if not JOB_STORE_PATH.exists():
            JOB_STORE_PATH.write_text(json.dumps({"jobs": []}, indent=2), encoding="utf-8")

    def _load_job_store(self) -> Dict[str, Any]:
        self._ensure_job_store()
        return json.loads(JOB_STORE_PATH.read_text(encoding="utf-8"))

    def _save_job_store(self, payload: Dict[str, Any]):
        JOB_STORE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _persist_job(self, job: Dict[str, Any]):
        with self._job_lock:
            store = self._load_job_store()
            jobs = {item["job_id"]: item for item in store.get("jobs", [])}
            serialized = self._serialize_job(job)
            jobs[job["job_id"]] = serialized
            store["jobs"] = sorted(jobs.values(), key=lambda item: item["created_at"], reverse=True)
            self._save_job_store(store)
            self._persist_job_to_s3(serialized)

    def _serialize_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "job_id",
            "analysis_id",
            "status",
            "progress",
            "message",
            "error",
            "created_at",
            "updated_at",
            "completed_at",
            "uploaded_filename",
            "template_filename",
            "assumptions",
            "project_key",
            "template_key",
            "project_content_type",
            "template_content_type",
            "summary",
            "project_bucket",
            "template_bucket",
            "source_url",
            "template_source_url",
        }
        return {key: value for key, value in job.items() if key in allowed}

    def _job_payload(self, job_id: str) -> Dict[str, Any]:
        if job_id in self._jobs:
            return self._jobs[job_id]
        for item in self._load_job_store().get("jobs", []):
            if item["job_id"] == job_id:
                self._jobs[job_id] = item
                return item
        remote = self._load_job_from_s3(job_id)
        if remote:
            self._jobs[job_id] = remote
            return remote
        raise KeyError("Analysis job not found")

    def _bucket_name(self) -> str:
        bucket = os.getenv("INFRACOST_UPLOAD_BUCKET", "").strip()
        if not bucket:
            raise ValueError("Infrastructure upload bucket is not configured")
        return bucket

    def _job_state_key(self, job_id: str) -> str:
        return f"infracost-uploads/{job_id}/job-state.json"

    def _analysis_state_key(self, analysis_id: str) -> str:
        return f"infracost-analyses/{analysis_id}/analysis.json"

    def _analysis_report_key(self, analysis_id: str, filename: str) -> str:
        return f"infracost-analyses/{analysis_id}/reports/{filename}"

    def _s3_client(self):
        return boto3.client("s3")

    def _persist_job_to_s3(self, job: Dict[str, Any]):
        try:
            bucket = self._bucket_name()
            self._s3_client().put_object(
                Bucket=bucket,
                Key=self._job_state_key(job["job_id"]),
                Body=json.dumps(job, indent=2).encode("utf-8"),
                ContentType="application/json",
            )
        except Exception as exc:
            logger.warning("Failed to persist infracost job %s to S3: %s", job.get("job_id"), exc)

    def _load_job_from_s3(self, job_id: str) -> Optional[Dict[str, Any]]:
        try:
            bucket = self._bucket_name()
            response = self._s3_client().get_object(Bucket=bucket, Key=self._job_state_key(job_id))
            payload = json.loads(response["Body"].read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if error_code not in {"NoSuchKey", "404"}:
                logger.warning("Failed to load infracost job %s from S3: %s", job_id, exc)
            return None
        except Exception as exc:
            logger.warning("Failed to decode infracost job %s from S3: %s", job_id, exc)
            return None

    def _persist_analysis_to_s3(self, analysis_id: str, payload: Dict[str, Any]):
        try:
            bucket = self._bucket_name()
            self._s3_client().put_object(
                Bucket=bucket,
                Key=self._analysis_state_key(analysis_id),
                Body=json.dumps(payload, indent=2).encode("utf-8"),
                ContentType="application/json",
            )
        except Exception as exc:
            logger.warning("Failed to persist infracost analysis %s to S3: %s", analysis_id, exc)

    def _load_analysis_from_s3(self, analysis_id: str) -> Optional[Dict[str, Any]]:
        try:
            bucket = self._bucket_name()
            response = self._s3_client().get_object(Bucket=bucket, Key=self._analysis_state_key(analysis_id))
            payload = json.loads(response["Body"].read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if error_code not in {"NoSuchKey", "404"}:
                logger.warning("Failed to load infracost analysis %s from S3: %s", analysis_id, exc)
            return None
        except Exception as exc:
            logger.warning("Failed to decode infracost analysis %s from S3: %s", analysis_id, exc)
            return None

    def _upload_report_to_s3(self, analysis_id: str, report_path: Path):
        try:
            bucket = self._bucket_name()
            content_type = {
                ".csv": "text/csv",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ".pdf": "application/pdf",
            }.get(report_path.suffix.lower(), "application/octet-stream")
            self._s3_client().upload_file(
                str(report_path),
                bucket,
                self._analysis_report_key(analysis_id, report_path.name),
                ExtraArgs={"ContentType": content_type},
            )
        except Exception as exc:
            logger.warning(
                "Failed to persist infracost report %s for %s to S3: %s",
                report_path.name,
                analysis_id,
                exc,
            )

    def _restore_report_from_s3(self, analysis_id: str, report_path: Path) -> Optional[Path]:
        try:
            bucket = self._bucket_name()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            self._s3_client().download_file(
                bucket,
                self._analysis_report_key(analysis_id, report_path.name),
                str(report_path),
            )
            return report_path
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if error_code not in {"NoSuchKey", "404"}:
                logger.warning(
                    "Failed to restore infracost report %s for %s from S3: %s",
                    report_path.name,
                    analysis_id,
                    exc,
                )
            return None
        except Exception as exc:
            logger.warning(
                "Failed to restore infracost report %s for %s from S3: %s",
                report_path.name,
                analysis_id,
                exc,
            )
            return None

    def _sanitize_filename(self, value: str, fallback: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip())
        return safe or fallback

    def _parse_s3_reference(self, value: str) -> Tuple[str, str, str]:
        raw = (value or "").strip()
        if not raw:
            raise ValueError("S3 URL is required")
        if raw.startswith("s3://"):
            parsed = urlparse(raw)
            bucket = parsed.netloc
            key = parsed.path.lstrip("/")
        else:
            parsed = urlparse(raw)
            if parsed.scheme not in {"http", "https"}:
                raise ValueError("S3 URL must start with s3:// or https://")
            host = parsed.netloc.lower()
            path = parsed.path.lstrip("/")
            bucket = ""
            key = ""
            if ".s3." in host or host.endswith(".s3.amazonaws.com"):
                bucket = host.split(".s3", 1)[0]
                key = path
            elif host.startswith("s3.") or host == "s3.amazonaws.com":
                parts = path.split("/", 1)
                if len(parts) != 2:
                    raise ValueError("S3 URL must include both bucket and object key")
                bucket, key = parts[0], parts[1]
            else:
                raise ValueError("Unsupported S3 URL format")
        bucket = bucket.strip()
        key = unquote(key.strip())
        if not bucket or not key:
            raise ValueError("S3 URL must include both bucket and object key")
        filename = Path(key).name or "infrastructure-upload.zip"
        return bucket, key, filename

    def _build_upload_key(self, job_id: str, kind: str, filename: str) -> str:
        return f"infracost-uploads/{job_id}/{kind}/{self._sanitize_filename(filename, kind)}"

    def _public_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "job_id": job["job_id"],
            "analysis_id": job["analysis_id"],
            "status": job["status"],
            "progress": job.get("progress", 0),
            "message": job.get("message"),
            "error": job.get("error"),
            "created_at": job["created_at"],
            "updated_at": job.get("updated_at", job["created_at"]),
            "completed_at": job.get("completed_at"),
            "uploaded_filename": job.get("uploaded_filename"),
            "template_filename": job.get("template_filename"),
            "summary": job.get("summary"),
        }

    def _analysis_dir(self, analysis_id: str) -> Path:
        path = DATA_DIR / analysis_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _safe_extract_zip(self, zip_path: Path, destination: Path):
        with zipfile.ZipFile(zip_path, "r") as archive:
            for member in archive.infolist():
                extracted = destination / member.filename
                extracted.resolve().relative_to(destination.resolve())
                archive.extract(member, destination)

    def _load_text(self, path: Path) -> str:
        for encoding in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                return path.read_text(encoding=encoding)
            except Exception:
                continue
        return ""

    def _normalize_region(self, value: Optional[str], assumptions: Dict[str, Any]) -> str:
        if value and value in REGION_LOCATION_MAP:
            return value
        return assumptions.get("region", "us-east-1")

    def _detect_environment(self, name: str, source_path: str) -> str:
        hay = f"{name} {source_path}".lower()
        for value in ("prod", "production", "staging", "stage", "dev", "development", "qa", "test", "sandbox"):
            if value in hay:
                return value
        return "default"

    def _extract_tags(self, raw_tags: Any) -> Dict[str, str]:
        if isinstance(raw_tags, dict):
            return {str(k): str(v) for k, v in raw_tags.items()}
        return {}

    def _infer_team(self, tags: Dict[str, str], project: str) -> str:
        return tags.get("Team") or tags.get("team") or project or "unassigned"

    def _infer_project(self, base_name: str) -> str:
        return base_name.replace("_", " ").replace("-", " ").strip() or "Infrastructure Upload"

    def _parse_scalar(self, value: str) -> Any:
        clean = value.strip().strip('"').strip("'")
        if clean.lower() in {"true", "false"}:
            return clean.lower() == "true"
        if re.fullmatch(r"\d+", clean):
            return int(clean)
        if re.fullmatch(r"\d+\.\d+", clean):
            return float(clean)
        if clean.startswith("[") and clean.endswith("]"):
            return [part.strip().strip('"').strip("'") for part in clean[1:-1].split(",") if part.strip()]
        return clean

    def _extract_provider_regions(self, text: str) -> List[str]:
        return re.findall(r'region\s*=\s*"([a-z0-9-]+)"', text)

    def _parse_terraform_blocks(self, text: str) -> List[Tuple[str, str, Dict[str, Any]]]:
        blocks: List[Tuple[str, str, Dict[str, Any]]] = []
        lines = text.splitlines()
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            header = re.match(r'\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{', line)
            if not header:
                idx += 1
                continue
            resource_type, resource_name = header.groups()
            brace_depth = line.count("{") - line.count("}")
            body_lines = []
            idx += 1
            while idx < len(lines) and brace_depth > 0:
                current = lines[idx]
                brace_depth += current.count("{") - current.count("}")
                body_lines.append(current)
                idx += 1
            props: Dict[str, Any] = {}
            for raw in body_lines:
                attr = re.match(r'\s*([A-Za-z0-9_]+)\s*=\s*(.+)', raw)
                if attr:
                    props[attr.group(1)] = self._parse_scalar(attr.group(2))
            blocks.append((resource_type, resource_name, props))
        return blocks

    def _parse_terraform_file(self, path: Path, assumptions: Dict[str, Any]) -> List[ParsedResource]:
        text = self._load_text(path)
        default_region = self._normalize_region(next(iter(self._extract_provider_regions(text)), None), assumptions)
        resources = []
        project = self._infer_project(path.parent.name)
        for resource_type, name, props in self._parse_terraform_blocks(text):
            tags = self._extract_tags(props.get("tags"))
            region = self._normalize_region(str(props.get("region")) if props.get("region") else default_region, assumptions)
            resources.append(
                ParsedResource(
                    provider="terraform",
                    source_path=str(path.relative_to(path.parents[2] if len(path.parents) > 2 else path.parent)),
                    resource_type=resource_type,
                    name=name,
                    region=region,
                    service=RESOURCE_SERVICE_MAP.get(resource_type, "Unknown"),
                    environment=self._detect_environment(name, str(path)),
                    team=self._infer_team(tags, project),
                    project=project,
                    properties=props,
                )
            )
        return resources

    def _parse_cloudformation_template(self, data: Dict[str, Any], path: Path, assumptions: Dict[str, Any], provider: str) -> List[ParsedResource]:
        resources = []
        project = self._infer_project(path.parent.name)
        resource_map = data.get("Resources", {}) if isinstance(data, dict) else {}
        for name, definition in resource_map.items():
            if not isinstance(definition, dict):
                continue
            resource_type = definition.get("Type", "Unknown")
            props = definition.get("Properties", {}) or {}
            tags = self._extract_tags(props.get("Tags"))
            region = self._normalize_region(props.get("Region"), assumptions)
            resources.append(
                ParsedResource(
                    provider=provider,
                    source_path=str(path),
                    resource_type=resource_type,
                    name=name,
                    region=region,
                    service=RESOURCE_SERVICE_MAP.get(resource_type, "Unknown"),
                    environment=self._detect_environment(name, str(path)),
                    team=self._infer_team(tags, project),
                    project=project,
                    properties=props,
                )
            )
        return resources

    def _parse_yaml_file(self, path: Path, assumptions: Dict[str, Any]) -> List[ParsedResource]:
        text = self._load_text(path)
        resources: List[ParsedResource] = []
        project = self._infer_project(path.parent.name)
        try:
            docs = list(yaml.safe_load_all(text))
        except Exception:
            return []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if "Resources" in doc:
                resources.extend(self._parse_cloudformation_template(doc, path, assumptions, "cloudformation"))
                continue
            kind = doc.get("kind")
            metadata = doc.get("metadata", {}) or {}
            spec = doc.get("spec", {}) or {}
            if kind in {"Deployment", "StatefulSet", "DaemonSet"}:
                replicas = spec.get("replicas", 1)
                resources.append(
                    ParsedResource(
                        provider="kubernetes",
                        source_path=str(path),
                        resource_type=f"K8s::{kind}",
                        name=metadata.get("name", kind.lower()),
                        region=self._normalize_region(metadata.get("annotations", {}).get("region"), assumptions),
                        service="AmazonEKS",
                        environment=self._detect_environment(metadata.get("name", kind.lower()), str(path)),
                        team=self._infer_team(metadata.get("labels", {}) or {}, project),
                        project=project,
                        properties={"replicas": replicas, "kind": kind},
                    )
                )
            elif kind == "Service" and spec.get("type") == "LoadBalancer":
                resources.append(
                    ParsedResource(
                        provider="kubernetes",
                        source_path=str(path),
                        resource_type="K8s::LoadBalancerService",
                        name=metadata.get("name", "service"),
                        region=self._normalize_region(metadata.get("annotations", {}).get("region"), assumptions),
                        service="AmazonEC2",
                        environment=self._detect_environment(metadata.get("name", "service"), str(path)),
                        team=self._infer_team(metadata.get("labels", {}) or {}, project),
                        project=project,
                        properties={"kind": kind, "type": spec.get("type")},
                    )
                )
        return resources

    def _parse_json_file(self, path: Path, assumptions: Dict[str, Any]) -> List[ParsedResource]:
        text = self._load_text(path)
        try:
            data = json.loads(text)
        except Exception:
            return []
        if isinstance(data, dict) and "Resources" in data:
            return self._parse_cloudformation_template(data, path, assumptions, "cloudformation")
        return []

    def _parse_cdk_source(self, path: Path, assumptions: Dict[str, Any]) -> List[ParsedResource]:
        text = self._load_text(path)
        project = self._infer_project(path.parent.name)
        resources: List[ParsedResource] = []
        patterns = {
            "ec2.Instance": ("AWS::EC2::Instance", "AmazonEC2"),
            "rds.DatabaseInstance": ("AWS::RDS::DBInstance", "AmazonRDS"),
            "s3.Bucket": ("AWS::S3::Bucket", "AmazonS3"),
            "lambda.Function": ("AWS::Lambda::Function", "AWSLambda"),
            "eks.Cluster": ("AWS::EKS::Cluster", "AmazonEKS"),
            "dynamodb.Table": ("AWS::DynamoDB::Table", "AmazonDynamoDB"),
            "cloudfront.Distribution": ("AWS::CloudFront::Distribution", "AmazonCloudFront"),
        }
        for token, (resource_type, service) in patterns.items():
            for idx, _ in enumerate(re.finditer(re.escape(token), text), start=1):
                resources.append(
                    ParsedResource(
                        provider="cdk",
                        source_path=str(path),
                        resource_type=resource_type,
                        name=f"{path.stem}-{resource_type.split('::')[-1].lower()}-{idx}",
                        region=self._normalize_region(None, assumptions),
                        service=service,
                        environment=self._detect_environment(path.stem, str(path)),
                        team=project,
                        project=project,
                        properties={"construct": token},
                    )
                )
        return resources

    def _scan_directory(self, root: Path, assumptions: Dict[str, Any]) -> Dict[str, Any]:
        resources: List[ParsedResource] = []
        file_inventory = []
        for path in root.rglob("*"):
            if path.is_dir():
                continue
            suffix = path.suffix.lower()
            file_inventory.append({"path": str(path.relative_to(root)), "size": path.stat().st_size})
            if suffix == ".tf":
                resources.extend(self._parse_terraform_file(path, assumptions))
            elif suffix in {".yaml", ".yml"}:
                resources.extend(self._parse_yaml_file(path, assumptions))
            elif suffix == ".json":
                resources.extend(self._parse_json_file(path, assumptions))
            elif suffix in {".ts", ".py", ".java"} and "cdk" in str(path).lower():
                resources.extend(self._parse_cdk_source(path, assumptions))

        if not resources and (root / "cdk.out").exists():
            for template in (root / "cdk.out").rglob("*.template.json"):
                resources.extend(self._parse_json_file(template, assumptions))

        return {"resources": resources, "files": file_inventory}

    def _price_resource(self, resource: ParsedResource, assumptions: Dict[str, Any]) -> Tuple[float, str]:
        service = resource.service
        region = resource.region
        location = REGION_LOCATION_MAP.get(region, REGION_LOCATION_MAP["us-east-1"])
        props = resource.properties

        if service == "AmazonEC2":
            instance_type = props.get("instance_type") or props.get("instanceType") or "t3.medium"
            result = self._pricing.lookup_first_price(
                "AmazonEC2",
                [
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "instanceType", "Value": str(instance_type)},
                    {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
                    {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
                    {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
                    {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
                ],
            )
            if result:
                hourly, unit = result
                return hourly * assumptions["ec2_monthly_hours"], f"aws-pricing:{unit}"
        elif service == "AmazonRDS":
            instance_type = props.get("instance_class") or props.get("DBInstanceClass") or "db.t3.medium"
            engine = props.get("engine") or props.get("Engine") or "MySQL"
            result = self._pricing.lookup_first_price(
                "AmazonRDS",
                [
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "instanceType", "Value": str(instance_type)},
                    {"Type": "TERM_MATCH", "Field": "databaseEngine", "Value": str(engine)},
                    {"Type": "TERM_MATCH", "Field": "deploymentOption", "Value": "Single-AZ"},
                ],
            )
            if result:
                hourly, unit = result
                return hourly * assumptions["rds_monthly_hours"], f"aws-pricing:{unit}"
        elif service == "AmazonS3":
            storage_gb = float(props.get("storage_gb") or assumptions["s3_storage_gb"])
            result = self._pricing.lookup_first_price(
                "AmazonS3",
                [
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "volumeType", "Value": "Standard"},
                ],
            )
            if result:
                per_gb, unit = result
                return per_gb * storage_gb, f"aws-pricing:{unit}"
        elif service == "AWSLambda":
            requests = assumptions["lambda_requests_million"] * 1_000_000
            gb_seconds = assumptions["lambda_duration_gb_seconds"]
            request_cost = (requests / 1_000_000) * 0.20
            duration_cost = gb_seconds * 0.0000166667
            return request_cost + duration_cost, "aws-lambda-formula"
        elif service == "AmazonVPC":
            nat_hourly = self._pricing.lookup_first_price(
                "AmazonVPC",
                [
                    {"Type": "TERM_MATCH", "Field": "location", "Value": location},
                    {"Type": "TERM_MATCH", "Field": "group", "Value": "NAT Gateway"},
                ],
            )
            hourly = nat_hourly[0] if nat_hourly else 0.045
            data_proc = 0.045 * float(assumptions["nat_gateway_data_gb"])
            return hourly * assumptions["hours_per_month"] + data_proc, "aws-vpc-formula"
        elif service == "AmazonEKS":
            cluster_fee = 0.10 * assumptions["hours_per_month"]
            return cluster_fee, "aws-eks-formula"
        elif service == "AmazonApiGateway":
            return assumptions["apigateway_requests_million"] * 3.50, "aws-apigateway-formula"
        elif service == "AmazonAthena":
            return assumptions["athena_scanned_tb"] * 5.0, "aws-athena-formula"
        elif service == "AmazonDynamoDB":
            storage = assumptions["dynamodb_storage_gb"] * 0.25
            writes = assumptions["dynamodb_write_units_million"] * 1.25
            reads = assumptions["dynamodb_read_units_million"] * 0.25
            return storage + writes + reads, "aws-dynamodb-formula"
        elif service == "AmazonCloudFront":
            return assumptions["cloudfront_data_gb"] * 0.085, "aws-cloudfront-formula"
        elif service == "AmazonCloudWatch":
            return assumptions["cloudwatch_logs_gb"] * 0.50 + assumptions["cloudwatch_metrics"] * 0.30, "aws-cloudwatch-formula"
        elif service == "AmazonBedrock":
            return assumptions["bedrock_input_tokens_million"] * 3 + assumptions["bedrock_output_tokens_million"] * 15, "aws-bedrock-formula"

        return FALLBACK_MONTHLY_PRICES.get(service, FALLBACK_MONTHLY_PRICES["Unknown"]), "fallback"

    def _annotate_costs(self, resources: List[ParsedResource], assumptions: Dict[str, Any]):
        for resource in resources:
            monthly, source = self._price_resource(resource, assumptions)
            resource.estimated_monthly_cost = monthly
            resource.estimated_daily_cost = monthly / 30
            resource.estimated_yearly_cost = monthly * 12
            resource.pricing_source = source
            resource.optimization_notes = self._optimization_notes(resource)

    def _optimization_notes(self, resource: ParsedResource) -> List[str]:
        notes: List[str] = []
        if resource.service == "AmazonEC2":
            notes.append("Review Savings Plans or Reserved Instances for persistent EC2 workloads.")
        if resource.service == "AmazonRDS":
            notes.append("Evaluate storage autoscaling and Multi-AZ necessity for non-production databases.")
        if resource.service == "AmazonVPC":
            notes.append("NAT Gateway data processing costs can often be reduced with VPC endpoints.")
        if resource.service == "AmazonCloudFront":
            notes.append("Revisit cache behaviors and origin shielding if traffic grows significantly.")
        if resource.service == "AmazonDynamoDB":
            notes.append("Consider auto scaling or reserved capacity for predictable traffic patterns.")
        return notes

    def _rollup(self, resources: List[ParsedResource]) -> Dict[str, Any]:
        service_totals: Dict[str, float] = defaultdict(float)
        region_totals: Dict[str, float] = defaultdict(float)
        environment_totals: Dict[str, float] = defaultdict(float)
        team_totals: Dict[str, float] = defaultdict(float)
        for resource in resources:
            service_totals[resource.service] += resource.estimated_monthly_cost
            region_totals[resource.region] += resource.estimated_monthly_cost
            environment_totals[resource.environment] += resource.estimated_monthly_cost
            team_totals[resource.team] += resource.estimated_monthly_cost
        total = sum(service_totals.values())
        return {
            "total_monthly_cost": round(total, 2),
            "total_daily_cost": round(total / 30, 2),
            "total_yearly_cost": round(total * 12, 2),
            "by_service": [{"name": k, "value": round(v, 2)} for k, v in sorted(service_totals.items(), key=lambda item: item[1], reverse=True)],
            "by_region": [{"name": k, "value": round(v, 2)} for k, v in sorted(region_totals.items(), key=lambda item: item[1], reverse=True)],
            "by_environment": [{"name": k, "value": round(v, 2)} for k, v in sorted(environment_totals.items(), key=lambda item: item[1], reverse=True)],
            "by_team": [{"name": k, "value": round(v, 2)} for k, v in sorted(team_totals.items(), key=lambda item: item[1], reverse=True)],
        }

    def _diagram_node_id(self, resource: Dict[str, Any]) -> str:
        raw = f"{resource.get('provider', 'iac')}::{resource.get('resource_type', 'resource')}::{resource.get('name', 'unnamed')}"
        safe = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
        return safe or f"node-{uuid4().hex[:8]}"

    def _flatten_property_strings(self, value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, (int, float, bool, Decimal)):
            return [str(value)]
        if isinstance(value, list):
            flattened: List[str] = []
            for item in value:
                flattened.extend(self._flatten_property_strings(item))
            return flattened
        if isinstance(value, dict):
            flattened: List[str] = []
            for item in value.values():
                flattened.extend(self._flatten_property_strings(item))
            return flattened
        return [str(value)]

    def _service_group(self, service: str) -> str:
        return ARCHITECTURE_SERVICE_GROUPS.get(service, "Other")

    def _security_posture(self, resource: Dict[str, Any]) -> Dict[str, Any]:
        service = str(resource.get("service") or "")
        properties = resource.get("properties") or {}
        notes = list(resource.get("optimization_notes") or [])
        flags: List[str] = []
        severity = "low"

        if service == "AmazonS3":
            acl = str(properties.get("acl") or "").lower()
            if "public" in acl:
                flags.append("Public bucket access detected in IaC properties")
                severity = "high"
            if not properties.get("bucket_key_enabled") and not properties.get("server_side_encryption_configuration"):
                flags.append("Encryption settings are not explicit")
                severity = "medium" if severity != "high" else severity

        if service == "AmazonEC2":
            if not properties.get("metadata_options"):
                flags.append("IMDS hardening is not explicit")
                severity = "medium" if severity != "high" else severity
            if str(properties.get("associate_public_ip_address") or "").lower() == "true":
                flags.append("Public IP assignment enabled")
                severity = "medium" if severity != "high" else severity

        if service in {"AmazonRDS", "AmazonDynamoDB"} and not properties.get("kms_key_id"):
            flags.append("KMS encryption key is not explicitly configured")
            severity = "medium" if severity != "high" else severity

        if service in {"AmazonBedrock", "AmazonCloudWatch"}:
            severity = "low"

        if notes:
            flags.extend(note for note in notes[:2] if note not in flags)

        return {
            "severity": severity,
            "flags": flags,
        }

    def _resource_summary_label(self, resource: Dict[str, Any]) -> str:
        return str(resource.get("name") or resource.get("resource_type") or "Resource")

    def _build_architecture_graph(self, resources: List[Dict[str, Any]], summary: Dict[str, Any]) -> Dict[str, Any]:
        nodes: List[Dict[str, Any]] = []
        node_by_ref: Dict[str, Dict[str, Any]] = {}
        node_by_name: Dict[str, Dict[str, Any]] = {}
        node_by_service: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

        for resource in resources:
            node_id = self._diagram_node_id(resource)
            security = self._security_posture(resource)
            node = {
                "id": node_id,
                "label": self._resource_summary_label(resource),
                "service": resource.get("service") or "Unknown",
                "resource_type": resource.get("resource_type") or "Unknown",
                "provider": resource.get("provider") or "iac",
                "region": resource.get("region") or "unknown",
                "group": self._service_group(str(resource.get("service") or "")),
                "monthly_cost": round(float(resource.get("estimated_monthly_cost") or 0.0), 2),
                "pricing_source": resource.get("pricing_source") or "fallback",
                "security_severity": security["severity"],
                "security_flags": security["flags"],
                "source_path": resource.get("source_path") or "",
                "environment": resource.get("environment") or "unknown",
                "team": resource.get("team") or "unassigned",
                "project": resource.get("project") or "Infrastructure Upload",
            }
            nodes.append(node)
            node_by_service[node["group"]].append(node)
            node_by_name[str(resource.get("name") or "").strip()] = node
            terraform_ref = f"{resource.get('resource_type')}.{resource.get('name')}"
            node_by_ref[terraform_ref] = node

        edges: List[Dict[str, Any]] = []
        edge_keys: set[tuple[str, str, str]] = set()

        for resource in resources:
            source_node = node_by_name.get(str(resource.get("name") or "").strip())
            if not source_node:
                continue
            flattened = self._flatten_property_strings(resource.get("properties") or {})
            references: set[str] = set()
            for item in flattened:
                for match in re.findall(r"\b(aws_[A-Za-z0-9_]+\.[A-Za-z0-9_-]+)\b", item):
                    references.add(match)
                for match in re.findall(r"\bRef::([A-Za-z0-9_-]+)\b", item):
                    references.add(match)

            for ref in references:
                target_node = node_by_ref.get(ref) or node_by_name.get(ref.replace("Ref::", ""))
                if not target_node or target_node["id"] == source_node["id"]:
                    continue
                edge_key = (source_node["id"], target_node["id"], "declared")
                if edge_key in edge_keys:
                    continue
                edges.append(
                    {
                        "source": source_node["id"],
                        "target": target_node["id"],
                        "relationship": "declared",
                    }
                )
                edge_keys.add(edge_key)

        if not edges:
            grouped_nodes = sorted(nodes, key=lambda item: (item["group"], -item["monthly_cost"], item["label"]))
            for idx in range(1, len(grouped_nodes)):
                previous = grouped_nodes[idx - 1]
                current = grouped_nodes[idx]
                if previous["group"] != current["group"]:
                    continue
                edge_key = (previous["id"], current["id"], "grouped")
                if edge_key in edge_keys:
                    continue
                edges.append({"source": previous["id"], "target": current["id"], "relationship": "grouped"})
                edge_keys.add(edge_key)

        service_overlays = [
            {
                "name": item["name"],
                "value": item["value"],
                "group": self._service_group(item["name"]),
            }
            for item in summary.get("by_service", [])
        ]

        return {
            "nodes": nodes,
            "edges": edges,
            "service_overlays": service_overlays,
            "stats": {
                "node_count": len(nodes),
                "edge_count": len(edges),
                "high_risk_nodes": len([node for node in nodes if node["security_severity"] == "high"]),
                "monthly_cost": round(float(summary.get("total_monthly_cost") or 0.0), 2),
            },
        }

    def _architecture_mermaid(self, graph: Dict[str, Any], project_name: str) -> str:
        lines = [f"flowchart LR", f"%% {project_name} architecture"]
        for node in graph["nodes"]:
            label = f"{node['label']}\\n{node['service']}\\n${node['monthly_cost']:.0f}/mo"
            lines.append(f'{node["id"]}["{label}"]')
        for edge in graph["edges"]:
            lines.append(f'{edge["source"]} --> {edge["target"]}')
        return "\n".join(lines)

    def _architecture_svg(self, graph: Dict[str, Any], project_name: str) -> str:
        group_order = ["Edge", "Network", "Compute", "Data", "Storage", "Observability", "Analytics", "AI/ML", "Other"]
        grouped: Dict[str, List[Dict[str, Any]]] = {group: [] for group in group_order}
        for node in graph["nodes"]:
            grouped.setdefault(node["group"], []).append(node)

        col_width = 210
        node_width = 170
        node_height = 70
        vertical_gap = 18
        header_height = 58
        group_header_height = 24
        margin = 24

        positions: Dict[str, Tuple[float, float]] = {}
        max_rows = max((len(nodes) for nodes in grouped.values()), default=1)
        diagram_height = margin * 2 + header_height + max_rows * (node_height + vertical_gap) + 40
        diagram_width = margin * 2 + len(group_order) * col_width

        group_columns: Dict[str, float] = {}
        for idx, group in enumerate(group_order):
            group_columns[group] = margin + idx * col_width
            y = margin + header_height
            for row_idx, node in enumerate(sorted(grouped[group], key=lambda item: (-item["monthly_cost"], item["label"]))):
                x = group_columns[group] + (col_width - node_width) / 2
                node_y = y + row_idx * (node_height + vertical_gap)
                positions[node["id"]] = (x, node_y)

        lines: List[str] = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{diagram_width}" height="{diagram_height}" viewBox="0 0 {diagram_width} {diagram_height}" role="img" aria-label="{escape(project_name)} architecture diagram">',
            '<defs>',
            '<marker id="arrow" markerWidth="10" markerHeight="8" refX="8" refY="4" orient="auto" markerUnits="strokeWidth">',
            '<path d="M0,0 L10,4 L0,8 z" fill="#64748b" />',
            '</marker>',
            '</defs>',
            f'<rect x="0" y="0" width="{diagram_width}" height="{diagram_height}" fill="#f8fafc" />',
            f'<text x="{margin}" y="{margin + 24}" font-size="20" font-family="Segoe UI, Arial, sans-serif" font-weight="700" fill="#0f172a">{escape(project_name)} Architecture</text>',
            f'<text x="{margin}" y="{margin + 44}" font-size="11" font-family="Segoe UI, Arial, sans-serif" fill="#475569">Generated from uploaded IaC with cost and security overlays</text>',
        ]

        for group in group_order:
            x = group_columns[group]
            lines.append(
                f'<rect x="{x}" y="{margin + header_height - 16}" width="{col_width - 16}" height="{diagram_height - (margin + header_height)}" rx="14" fill="{ARCHITECTURE_GROUP_COLORS.get(group, "#e5e7eb")}" fill-opacity="0.45" stroke="#cbd5e1" />'
            )
            lines.append(
                f'<text x="{x + 12}" y="{margin + header_height + 2}" font-size="12" font-family="Segoe UI, Arial, sans-serif" font-weight="700" fill="#0f172a">{escape(group)}</text>'
            )

        for edge in graph["edges"]:
            source = positions.get(edge["source"])
            target = positions.get(edge["target"])
            if not source or not target:
                continue
            sx, sy = source
            tx, ty = target
            start_x = sx + node_width
            start_y = sy + node_height / 2
            end_x = tx
            end_y = ty + node_height / 2
            control_x = (start_x + end_x) / 2
            lines.append(
                f'<path d="M {start_x} {start_y} C {control_x} {start_y}, {control_x} {end_y}, {end_x} {end_y}" fill="none" stroke="#64748b" stroke-width="2" stroke-opacity="0.65" marker-end="url(#arrow)" />'
            )

        for node in graph["nodes"]:
            x, y = positions[node["id"]]
            severity_color = {"high": "#dc2626", "medium": "#f59e0b", "low": "#10b981"}.get(node["security_severity"], "#94a3b8")
            lines.extend(
                [
                    f'<rect x="{x}" y="{y}" width="{node_width}" height="{node_height}" rx="12" fill="#ffffff" stroke="#94a3b8" stroke-width="1.5" />',
                    f'<rect x="{x}" y="{y}" width="{node_width}" height="8" rx="12" fill="{severity_color}" />',
                    f'<text x="{x + 12}" y="{y + 24}" font-size="12" font-family="Segoe UI, Arial, sans-serif" font-weight="700" fill="#0f172a">{escape(node["label"][:22])}</text>',
                    f'<text x="{x + 12}" y="{y + 40}" font-size="10" font-family="Segoe UI, Arial, sans-serif" fill="#334155">{escape(node["service"][:20])}</text>',
                    f'<text x="{x + 12}" y="{y + 54}" font-size="10" font-family="Segoe UI, Arial, sans-serif" fill="#475569">{escape(node["region"])} • ${node["monthly_cost"]:.0f}/mo</text>',
                ]
            )
            if node["security_flags"]:
                lines.append(
                    f'<text x="{x + 12}" y="{y + 66}" font-size="9" font-family="Segoe UI, Arial, sans-serif" fill="{severity_color}">{escape(node["security_flags"][0][:32])}</text>'
                )

        lines.append("</svg>")
        return "\n".join(lines)

    def _build_architecture_payload(self, resources: List[Dict[str, Any]], summary: Dict[str, Any], project_name: str) -> Dict[str, Any]:
        graph = self._build_architecture_graph(resources, summary)
        graph["mermaid"] = self._architecture_mermaid(graph, project_name)
        graph["svg"] = self._architecture_svg(graph, project_name)
        return graph

    def _serialize_analysis(self, analysis_dir: Path, payload: Dict[str, Any]):
        analysis_path = analysis_dir / "analysis.json"
        analysis_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        self._persist_analysis_to_s3(payload["analysis_id"], payload)

    def _load_analysis(self, analysis_id: str) -> Dict[str, Any]:
        path = self._analysis_dir(analysis_id) / "analysis.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        remote = self._load_analysis_from_s3(analysis_id)
        if remote:
            path.write_text(json.dumps(remote, indent=2), encoding="utf-8")
            return remote
        raise KeyError("Analysis not found")

    def _create_csv_report(self, analysis: Dict[str, Any], destination: Path) -> Path:
        path = destination / "infrastructure-cost-report.csv"
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Project", analysis["project_name"]])
            writer.writerow(["Total Monthly Cost", analysis["summary"]["total_monthly_cost"]])
            writer.writerow([])
            writer.writerow(["Resource", "Type", "Service", "Region", "Environment", "Monthly Cost", "Source Path"])
            for resource in analysis["resources"]:
                writer.writerow([
                    resource["name"],
                    resource["resource_type"],
                    resource["service"],
                    resource["region"],
                    resource["environment"],
                    resource["estimated_monthly_cost"],
                    resource["source_path"],
                ])
        return path

    def _apply_sheet_copy_style(self, source_ws, target_ws, source_row: int, target_row: int, max_col: int):
        for col in range(1, max_col + 1):
            source_cell = source_ws.cell(source_row, col)
            target_cell = target_ws.cell(target_row, col)
            if source_cell.has_style:
                target_cell._style = copy(source_cell._style)
            if source_cell.font:
                target_cell.font = copy(source_cell.font)
            if source_cell.fill:
                target_cell.fill = copy(source_cell.fill)
            if source_cell.border:
                target_cell.border = copy(source_cell.border)
            if source_cell.alignment:
                target_cell.alignment = copy(source_cell.alignment)
            if source_cell.number_format:
                target_cell.number_format = source_cell.number_format

    def _create_workbook_report(self, analysis: Dict[str, Any], destination: Path, template_path: Optional[str]) -> Path:
        path = destination / "infrastructure-cost-report.xlsx"
        workbook = load_workbook(template_path) if template_path and Path(template_path).exists() else (load_workbook(TEMPLATE_HINT_PATH) if TEMPLATE_HINT_PATH.exists() else Workbook())

        summary_sheet = workbook.worksheets[0]
        summary_sheet.title = datetime.utcnow().strftime("%B %Y")
        summary_sheet["A1"] = f"Infrastructure Cost Estimate - {analysis['project_name']}"
        summary_sheet["D4"] = analysis["summary"]["total_monthly_cost"] / 2
        summary_sheet["E4"] = analysis["summary"]["total_monthly_cost"] / 2
        summary_sheet["F4"] = analysis["summary"]["total_monthly_cost"]
        summary_sheet["G4"] = analysis["summary"]["total_monthly_cost"]
        summary_sheet["B4"] = analysis["project_name"]
        summary_sheet["C4"] = analysis["analysis_id"]

        if len(workbook.worksheets) > 1:
            billing_sheet = workbook.worksheets[1]
            billing_sheet.title = f"{analysis['project_name'][:20]} Detail"
            header_row = 6
            template_row = 7 if billing_sheet.max_row >= 7 else header_row
            if billing_sheet.max_row > template_row:
                billing_sheet.delete_rows(template_row, billing_sheet.max_row - template_row + 1)
            resources = analysis["resources"]
            for idx, resource in enumerate(resources, start=1):
                row = template_row + idx - 1
                self._apply_sheet_copy_style(billing_sheet, billing_sheet, template_row, row, min(10, billing_sheet.max_column))
                values = [idx, resource["service"], resource["resource_type"], resource["name"], resource["region"], resource["estimated_monthly_cost"]]
                for offset, value in enumerate(values, start=1):
                    billing_sheet.cell(row, offset + 2).value = value if billing_sheet.title not in {"Contact Center"} else value
        else:
            detail_sheet = workbook.create_sheet("Detail")
            detail_sheet.append(["#", "Service", "Type", "Name", "Region", "Monthly Cost"])
            for idx, resource in enumerate(analysis["resources"], start=1):
                detail_sheet.append([idx, resource["service"], resource["resource_type"], resource["name"], resource["region"], resource["estimated_monthly_cost"]])

        recommendations = workbook.create_sheet("Optimization Recommendations")
        recommendations.append(["#", "Resource", "Service", "Recommendation"])
        rec_idx = 1
        for resource in analysis["resources"]:
            for note in resource.get("optimization_notes", []):
                recommendations.append([rec_idx, resource["name"], resource["service"], note])
                rec_idx += 1

        workbook.save(path)
        return path

    def _create_pdf_report(self, analysis: Dict[str, Any], destination: Path) -> Path:
        path = destination / "infrastructure-cost-report.pdf"
        lines = [
            f"Infrastructure Cost Estimate: {analysis['project_name']}",
            f"Generated: {datetime.utcnow().isoformat()}",
            "",
            f"Monthly cost: ${analysis['summary']['total_monthly_cost']:.2f}",
            f"Daily cost: ${analysis['summary']['total_daily_cost']:.2f}",
            f"Yearly cost: ${analysis['summary']['total_yearly_cost']:.2f}",
            "",
            "Top services:",
        ]
        for item in analysis["summary"]["by_service"][:10]:
            lines.append(f"- {item['name']}: ${item['value']:.2f}")

        content = ["BT", "/F1 12 Tf", "50 780 Td"]
        first = True
        for line in lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            if first:
                content.append(f"({escaped}) Tj")
                first = False
            else:
                content.append("0 -18 Td")
                content.append(f"({escaped}) Tj")
        content.append("ET")
        stream = "\n".join(content).encode("latin-1", errors="replace")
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
        pdf.extend(f"xref\n0 {len(objects)+1}\n".encode("latin-1"))
        pdf.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            pdf.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))
        pdf.extend((f"trailer << /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF").encode("latin-1"))
        path.write_bytes(bytes(pdf))
        return path

    def _create_architecture_svg_report(self, analysis: Dict[str, Any], destination: Path) -> Optional[Path]:
        architecture = analysis.get("architecture") or {}
        svg = architecture.get("svg")
        if not svg:
            return None
        path = destination / "infrastructure-architecture.svg"
        path.write_text(svg, encoding="utf-8")
        return path

    def _run_analysis(
        self,
        *,
        analysis_id: str,
        filename: str,
        file_bytes: bytes,
        assumptions: Optional[Dict[str, Any]] = None,
        template_bytes: Optional[bytes] = None,
        template_filename: Optional[str] = None,
        source_descriptor: Optional[str] = None,
    ) -> Dict[str, Any]:
        analysis_dir = self._analysis_dir(analysis_id)
        merged_assumptions = {**DEFAULT_USAGE_ASSUMPTIONS, **(assumptions or {})}
        source_path = analysis_dir / self._sanitize_filename(filename, "upload.zip")
        source_path.write_bytes(file_bytes)

        template_path = None
        if template_bytes and template_filename:
            template_path = analysis_dir / self._sanitize_filename(template_filename, "template.xlsx")
            template_path.write_bytes(template_bytes)

        extracted_root = analysis_dir / "source"
        if extracted_root.exists():
            shutil.rmtree(extracted_root)
        extracted_root.mkdir(exist_ok=True)
        project_name = self._infer_project(Path(filename).stem)

        if zipfile.is_zipfile(source_path):
            self._safe_extract_zip(source_path, extracted_root)
        else:
            destination = extracted_root / source_path.name
            destination.write_bytes(file_bytes)

        scan = self._scan_directory(extracted_root, merged_assumptions)
        resources = scan["resources"]
        self._annotate_costs(resources, merged_assumptions)
        serialized_resources = [resource.as_dict() for resource in resources]
        summary = self._rollup(resources)
        architecture = self._build_architecture_payload(serialized_resources, summary, project_name)
        payload = {
            "analysis_id": analysis_id,
            "project_name": project_name,
            "uploaded_filename": filename,
            "uploaded_source": source_descriptor or str(source_path),
            "template_path": str(template_path) if template_path else None,
            "created_at": datetime.utcnow().isoformat(),
            "assumptions": merged_assumptions,
            "file_inventory": scan["files"],
            "resource_count": len(serialized_resources),
            "resources": serialized_resources,
            "summary": summary,
            "architecture": architecture,
            "project_types": sorted({resource["provider"] for resource in serialized_resources}),
            "optimization_recommendations": sorted({note for resource in serialized_resources for note in resource.get("optimization_notes", [])}),
        }
        self._serialize_analysis(analysis_dir, payload)
        return payload

    async def analyze_upload(
        self,
        filename: str,
        file_bytes: bytes,
        assumptions: Optional[Dict[str, Any]] = None,
        template_bytes: Optional[bytes] = None,
        template_filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        analysis_id = uuid4().hex
        return await asyncio.to_thread(
            self._run_analysis,
            analysis_id=analysis_id,
            filename=filename,
            file_bytes=file_bytes,
            assumptions=assumptions,
            template_bytes=template_bytes,
            template_filename=template_filename,
        )

    async def get_analysis(self, analysis_id: str) -> Dict[str, Any]:
        return self._load_analysis(analysis_id)

    async def create_upload_session(
        self,
        *,
        filename: str,
        assumptions: Optional[Dict[str, Any]] = None,
        template_filename: Optional[str] = None,
        project_content_type: Optional[str] = None,
        template_content_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        bucket = self._bucket_name()
        s3 = self._s3_client()
        analysis_id = uuid4().hex
        job_id = uuid4().hex
        project_key = self._build_upload_key(job_id, "project", filename)
        template_key = self._build_upload_key(job_id, "template", template_filename) if template_filename else None
        project_type = project_content_type or "application/octet-stream"
        template_type = template_content_type or "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        project_upload_url = s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": bucket, "Key": project_key, "ContentType": project_type},
            ExpiresIn=3600,
        )
        template_upload_url = None
        if template_key:
            template_upload_url = s3.generate_presigned_url(
                "put_object",
                Params={"Bucket": bucket, "Key": template_key, "ContentType": template_type},
                ExpiresIn=3600,
            )

        job = {
            "job_id": job_id,
            "analysis_id": analysis_id,
            "status": "upload_pending",
            "progress": 0,
            "message": "Waiting for files to be uploaded",
            "error": None,
            "created_at": datetime.utcnow().isoformat(),
            "updated_at": datetime.utcnow().isoformat(),
            "uploaded_filename": filename,
            "template_filename": template_filename,
            "assumptions": assumptions or {},
            "project_bucket": bucket,
            "project_key": project_key,
            "template_bucket": bucket if template_key else None,
            "template_key": template_key,
            "project_content_type": project_type,
            "template_content_type": template_type if template_key else None,
            "summary": None,
        }
        self._jobs[job_id] = job
        self._persist_job(job)

        return {
            "job_id": job_id,
            "analysis_id": analysis_id,
            "expires_in_seconds": 3600,
            "project_upload": {
                "url": project_upload_url,
                "method": "PUT",
                "headers": {"Content-Type": project_type},
                "key": project_key,
            },
            "template_upload": ({
                "url": template_upload_url,
                "method": "PUT",
                "headers": {"Content-Type": template_type},
                "key": template_key,
            } if template_upload_url and template_key else None),
            "max_project_bytes": 5 * 1024 * 1024 * 1024,
            "max_template_bytes": 10 * 1024 * 1024,
        }

    async def create_analysis_job_from_s3(
        self,
        *,
        s3_url: str,
        assumptions: Optional[Dict[str, Any]] = None,
        template_s3_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        project_bucket, project_key, filename = self._parse_s3_reference(s3_url)
        template_bucket = None
        template_key = None
        template_filename = None
        if template_s3_url:
            template_bucket, template_key, template_filename = self._parse_s3_reference(template_s3_url)

        analysis_id = uuid4().hex
        job_id = uuid4().hex
        s3 = self._s3_client()
        try:
            s3.head_object(Bucket=project_bucket, Key=project_key)
            if template_bucket and template_key:
                s3.head_object(Bucket=template_bucket, Key=template_key)
        except ClientError as exc:
            raise ValueError("The provided S3 object could not be accessed by the backend IAM role.") from exc

        job = {
            "job_id": job_id,
            "analysis_id": analysis_id,
            "status": "queued",
            "progress": 5,
            "message": "S3 object accepted. Analysis queued.",
            "error": None,
            "created_at": datetime.utcnow().isoformat(),
            "updated_at": datetime.utcnow().isoformat(),
            "uploaded_filename": filename,
            "template_filename": template_filename,
            "assumptions": assumptions or {},
            "project_bucket": project_bucket,
            "project_key": project_key,
            "template_bucket": template_bucket,
            "template_key": template_key,
            "project_content_type": None,
            "template_content_type": None,
            "summary": None,
            "source_url": s3_url,
            "template_source_url": template_s3_url,
        }
        self._jobs[job_id] = job
        self._persist_job(job)
        asyncio.create_task(self._process_analysis_job(job_id))
        return self._public_job(job)

    async def start_analysis_job(self, job_id: str) -> Dict[str, Any]:
        job = self._job_payload(job_id)
        if job["status"] in {"queued", "running", "completed"}:
            return self._public_job(job)

        project_bucket = job.get("project_bucket") or self._bucket_name()
        template_bucket = job.get("template_bucket") or project_bucket
        s3 = self._s3_client()
        try:
            s3.head_object(Bucket=project_bucket, Key=job["project_key"])
            if job.get("template_key"):
                s3.head_object(Bucket=template_bucket, Key=job["template_key"])
        except ClientError as exc:
            raise ValueError("One or more uploaded files could not be found in temporary storage.") from exc

        job["status"] = "queued"
        job["progress"] = 5
        job["message"] = "Upload complete. Analysis queued."
        job["updated_at"] = datetime.utcnow().isoformat()
        self._persist_job(job)
        asyncio.create_task(self._process_analysis_job(job_id))
        return self._public_job(job)

    async def _process_analysis_job(self, job_id: str):
        job = self._job_payload(job_id)
        project_bucket = job.get("project_bucket") or self._bucket_name()
        template_bucket = job.get("template_bucket") or project_bucket
        s3 = self._s3_client()
        try:
            job["status"] = "running"
            job["progress"] = 15
            job["message"] = "Downloading uploaded infrastructure package"
            job["updated_at"] = datetime.utcnow().isoformat()
            self._persist_job(job)

            project_bytes = s3.get_object(Bucket=project_bucket, Key=job["project_key"])["Body"].read()
            template_bytes = None
            template_filename = job.get("template_filename")
            if job.get("template_key"):
                template_bytes = s3.get_object(Bucket=template_bucket, Key=job["template_key"])["Body"].read()

            job["progress"] = 35
            job["message"] = "Parsing infrastructure files and estimating costs"
            job["updated_at"] = datetime.utcnow().isoformat()
            self._persist_job(job)

            analysis = await asyncio.to_thread(
                self._run_analysis,
                analysis_id=job["analysis_id"],
                filename=job["uploaded_filename"],
                file_bytes=project_bytes,
                assumptions=job.get("assumptions"),
                template_bytes=template_bytes,
                template_filename=template_filename,
                source_descriptor=f"s3://{project_bucket}/{job['project_key']}",
            )

            job["status"] = "completed"
            job["progress"] = 100
            job["message"] = "Infrastructure analysis completed"
            job["summary"] = analysis.get("summary")
            job["completed_at"] = datetime.utcnow().isoformat()
            job["updated_at"] = job["completed_at"]
        except Exception as exc:
            logger.error("Infrastructure analysis job %s failed: %s", job_id, exc, exc_info=True)
            job["status"] = "failed"
            job["progress"] = 100
            job["message"] = "Infrastructure analysis failed"
            job["error"] = str(exc)
            job["completed_at"] = datetime.utcnow().isoformat()
            job["updated_at"] = job["completed_at"]
        finally:
            self._persist_job(job)

    async def get_analysis_job(self, job_id: str) -> Dict[str, Any]:
        return self._public_job(self._job_payload(job_id))

    async def generate_report(self, analysis_id: str) -> Dict[str, Any]:
        analysis = self._load_analysis(analysis_id)
        destination = self._analysis_dir(analysis_id)
        csv_path = self._create_csv_report(analysis, destination)
        xlsx_path = self._create_workbook_report(analysis, destination, analysis.get("template_path"))
        pdf_path = self._create_pdf_report(analysis, destination)
        svg_path = self._create_architecture_svg_report(analysis, destination)
        report_paths = [csv_path, xlsx_path, pdf_path]
        if svg_path:
            report_paths.append(svg_path)
        for report_path in report_paths:
            self._upload_report_to_s3(analysis_id, report_path)
        result = {
            "csv": str(csv_path),
            "xlsx": str(xlsx_path),
            "pdf": str(pdf_path),
        }
        if svg_path:
            result["svg"] = str(svg_path)
        analysis["reports"] = result
        self._serialize_analysis(destination, analysis)
        return result

    async def get_report_path(self, analysis_id: str, fmt: str) -> Path:
        analysis = self._load_analysis(analysis_id)
        reports = analysis.get("reports") or await self.generate_report(analysis_id)
        report = reports.get(fmt.lower())
        if not report:
            raise KeyError("Report format not found")
        report_path = Path(report)
        if report_path.exists():
            return report_path
        restored = self._restore_report_from_s3(analysis_id, report_path)
        if restored:
            return restored
        raise KeyError("Report format not found")

    async def simulate(self, analysis_id: str, scenario: Dict[str, Any]) -> Dict[str, Any]:
        analysis = self._load_analysis(analysis_id)
        multiplier = float(scenario.get("scale_multiplier", 1.0))
        target_service = scenario.get("service")
        multi_az = scenario.get("rds_multi_az", False)
        data_growth = float(scenario.get("traffic_growth_multiplier", 1.0))
        simulated = []
        for resource in analysis["resources"]:
            monthly = float(resource["estimated_monthly_cost"])
            if not target_service or resource["service"] == target_service:
                monthly *= multiplier
            if multi_az and resource["service"] == "AmazonRDS":
                monthly *= 2
            if resource["service"] in {"AmazonCloudFront", "AmazonApiGateway", "AmazonVPC"}:
                monthly *= data_growth
            cloned = dict(resource)
            cloned["simulated_monthly_cost"] = round(monthly, 2)
            simulated.append(cloned)
        total = round(sum(item["simulated_monthly_cost"] for item in simulated), 2)
        return {
            "analysis_id": analysis_id,
            "scenario": scenario,
            "simulated_total_monthly_cost": total,
            "baseline_total_monthly_cost": analysis["summary"]["total_monthly_cost"],
            "delta": round(total - analysis["summary"]["total_monthly_cost"], 2),
            "resources": simulated,
        }

    async def estimate(self, iac_content: str, provider: str = "terraform") -> Dict[str, Any]:
        extension = {
            "terraform": "sample.tf",
            "cloudformation": "template.yaml",
            "kubernetes": "manifest.yaml",
            "cdk": "stack.ts",
        }.get(provider.lower(), "input.txt")
        payload = await self.analyze_upload(extension, iac_content.encode("utf-8"))
        return {
            "provider": provider,
            "resources": payload["resources"],
            "resource_count": payload["resource_count"],
            "total_monthly_cost": payload["summary"]["total_monthly_cost"],
            "recommendations": payload["optimization_recommendations"],
            "analysis_id": payload["analysis_id"],
        }

    async def compare(self, current_iac: str, proposed_iac: str, provider: str = "terraform") -> Dict[str, Any]:
        current = await self.estimate(current_iac, provider)
        proposed = await self.estimate(proposed_iac, provider)
        return {
            "provider": provider,
            "current_total": current["total_monthly_cost"],
            "proposed_total": proposed["total_monthly_cost"],
            "cost_delta": round(proposed["total_monthly_cost"] - current["total_monthly_cost"], 2),
            "current_resources": current["resources"],
            "proposed_resources": proposed["resources"],
        }

    async def policies(self) -> List[Dict[str, Any]]:
        return [
            {"name": "Large Compute Gate", "rule": "Monthly estimate over $500", "threshold": 500, "action": "manual_approval"},
            {"name": "Database Review", "rule": "More than 2 managed DB instances", "threshold": 2, "action": "finops_review"},
            {"name": "NAT Gateway Warning", "rule": "Any NAT Gateway added", "threshold": 1, "action": "architecture_review"},
            {"name": "OpenSearch Review", "rule": "Managed search cluster monthly cost over $150", "threshold": 150, "action": "architecture_review"},
        ]


_infracost_service: Optional[InfracostService] = None


def get_infracost_service() -> InfracostService:
    global _infracost_service
    if _infracost_service is None:
        _infracost_service = InfracostService()
    return _infracost_service
