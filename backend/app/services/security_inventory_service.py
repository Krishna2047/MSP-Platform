from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

from app.core.secrets_credential_manager import get_current_msp_account_id
from app.core.workspace_context import get_workspace_context
from app.services.cache_service import get_cache_service

logger = logging.getLogger(__name__)


INVENTORY_CACHE_TTL_SECONDS = 600
REGION_WORKERS = 8


class SecurityInventoryService:
    def __init__(self):
        self._cache = get_cache_service()

    def _workspace_scope(self) -> Tuple[str, str]:
        workspace = get_workspace_context()
        account_name = workspace.get_current_account() or "default"
        account_id = workspace.get_current_account_id()
        if account_name == "default":
            return "default", get_current_msp_account_id()
        if account_id:
            return account_name, str(account_id)
        raise ValueError(
            f"Selected account '{account_name}' does not have an active AWS session. Refresh the account credentials and try again."
        )

    def _cache_key(self) -> str:
        account_name, account_id = self._workspace_scope()
        raw = json.dumps({"account_name": account_name, "account_id": account_id}, sort_keys=True)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def _session(self) -> boto3.Session:
        workspace = get_workspace_context()
        current_account = workspace.get_current_account()
        current_session = workspace.get_current_session()
        if current_account and current_account != "default":
            if not current_session:
                raise ValueError(
                    f"Selected account '{current_account}' does not have usable credentials. Refresh the account and try again."
                )
            return current_session
        return boto3.Session()

    def _client(self, service_name: str, region_name: Optional[str] = None):
        session = self._session()
        return session.client(service_name, region_name=region_name)

    def _list_regions(self) -> List[str]:
        client = self._client("ec2", region_name="us-east-1")
        response = client.describe_regions(AllRegions=False)
        return sorted([region["RegionName"] for region in response.get("Regions", []) if region.get("OptInStatus") in (None, "opt-in-not-required", "opted-in")])

    def _paginate_count(self, client, operation_name: str, result_key: str, **kwargs) -> int:
        paginator = client.get_paginator(operation_name)
        total = 0
        for page in paginator.paginate(**kwargs):
            items = page.get(result_key, [])
            total += len(items)
        return total

    def _sg_is_public(self, permission: Dict[str, Any]) -> bool:
        ip_ranges = permission.get("IpRanges", [])
        ipv6_ranges = permission.get("Ipv6Ranges", [])
        return any(entry.get("CidrIp") == "0.0.0.0/0" for entry in ip_ranges) or any(entry.get("CidrIpv6") == "::/0" for entry in ipv6_ranges)

    def _collect_s3_posture(self) -> Dict[str, Any]:
        client = self._client("s3", region_name="us-east-1")
        buckets = client.list_buckets().get("Buckets", [])
        public_count = 0
        unencrypted_count = 0
        issues: List[str] = []

        for bucket in buckets:
            bucket_name = bucket["Name"]
            try:
                policy_status = client.get_bucket_policy_status(Bucket=bucket_name)
                if policy_status.get("PolicyStatus", {}).get("IsPublic"):
                    public_count += 1
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code not in {"NoSuchBucketPolicy", "NoSuchBucket"}:
                    issues.append(f"{bucket_name}: policy status unavailable")

            try:
                client.get_bucket_encryption(Bucket=bucket_name)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in {"ServerSideEncryptionConfigurationNotFoundError"}:
                    unencrypted_count += 1
                elif code not in {"NoSuchBucket"}:
                    issues.append(f"{bucket_name}: encryption status unavailable")

        return {
            "bucket_count": len(buckets),
            "public_bucket_count": public_count,
            "unencrypted_bucket_count": unencrypted_count,
            "issues": issues,
        }

    def _collect_global_inventory(self) -> Dict[str, Dict[str, Any]]:
        services: Dict[str, Dict[str, Any]] = {}

        try:
            iam_client = self._client("iam", region_name="us-east-1")
            services["iam_roles"] = {
                "key": "iam_roles",
                "name": "IAM Roles",
                "icon": "IAM",
                "category": "Identity",
                "count": self._paginate_count(iam_client, "list_roles", "Roles"),
                "status": "healthy",
                "note": "Cross-account and in-account IAM roles discovered.",
            }
            services["iam_policies"] = {
                "key": "iam_policies",
                "name": "IAM Policies",
                "icon": "POL",
                "category": "Identity",
                "count": self._paginate_count(iam_client, "list_policies", "Policies", Scope="Local"),
                "status": "healthy",
                "note": "Customer-managed IAM policies only.",
            }
            services["iam_users"] = {
                "key": "iam_users",
                "name": "IAM Users",
                "icon": "USR",
                "category": "Identity",
                "count": self._paginate_count(iam_client, "list_users", "Users"),
                "status": "healthy",
                "note": "IAM users in this account.",
            }
            services["iam_groups"] = {
                "key": "iam_groups",
                "name": "IAM Groups",
                "icon": "GRP",
                "category": "Identity",
                "count": self._paginate_count(iam_client, "list_groups", "Groups"),
                "status": "healthy",
                "note": "IAM groups in this account.",
            }
        except ClientError as exc:
            message = exc.response.get("Error", {}).get("Message", str(exc))
            for key, name, icon in [
                ("iam_roles", "IAM Roles", "IAM"),
                ("iam_policies", "IAM Policies", "POL"),
                ("iam_users", "IAM Users", "USR"),
                ("iam_groups", "IAM Groups", "GRP"),
            ]:
                services[key] = {
                    "key": key,
                    "name": name,
                    "icon": icon,
                    "category": "Identity",
                    "count": 0,
                    "status": "access_denied",
                    "note": message,
                }

        try:
            s3_posture = self._collect_s3_posture()
            services["s3_buckets"] = {
                "key": "s3_buckets",
                "name": "S3 Buckets",
                "icon": "S3",
                "category": "Storage",
                "count": s3_posture["bucket_count"],
                "status": "warning" if s3_posture["public_bucket_count"] or s3_posture["unencrypted_bucket_count"] else "healthy",
                "note": f"Public: {s3_posture['public_bucket_count']} • Unencrypted: {s3_posture['unencrypted_bucket_count']}",
                "public_count": s3_posture["public_bucket_count"],
                "unencrypted_count": s3_posture["unencrypted_bucket_count"],
                "issues": s3_posture["issues"],
            }
        except ClientError as exc:
            services["s3_buckets"] = {
                "key": "s3_buckets",
                "name": "S3 Buckets",
                "icon": "S3",
                "category": "Storage",
                "count": 0,
                "status": "access_denied",
                "note": exc.response.get("Error", {}).get("Message", str(exc)),
            }

        return services

    def _service_entry(self, key: str, name: str, icon: str, category: str, count: int, note: str, status: str = "healthy") -> Dict[str, Any]:
        return {
            "key": key,
            "name": name,
            "icon": icon,
            "category": category,
            "count": count,
            "status": status,
            "note": note,
        }

    def _collect_region_inventory(self, region: str) -> Dict[str, Any]:
        region_result: Dict[str, Any] = {
            "region": region,
            "services": {},
            "warnings": [],
        }

        try:
            ec2_client = self._client("ec2", region_name=region)
            instances = 0
            paginator = ec2_client.get_paginator("describe_instances")
            for page in paginator.paginate():
                reservations = page.get("Reservations", [])
                instances += sum(len(reservation.get("Instances", [])) for reservation in reservations)
            security_groups = ec2_client.describe_security_groups().get("SecurityGroups", [])
            public_sg_count = 0
            for sg in security_groups:
                permissions = sg.get("IpPermissions", [])
                if any(self._sg_is_public(permission) for permission in permissions):
                    public_sg_count += 1
            region_result["services"]["ec2_instances"] = self._service_entry("ec2_instances", "EC2 Instances", "EC2", "Compute", instances, f"{region} compute inventory")
            region_result["services"]["security_groups"] = self._service_entry(
                "security_groups",
                "Security Groups",
                "SG",
                "Network",
                len(security_groups),
                f"Public exposure groups: {public_sg_count}",
                "warning" if public_sg_count else "healthy",
            )
            region_result["services"]["security_groups"]["public_count"] = public_sg_count
            region_result["services"]["vpcs"] = self._service_entry("vpcs", "VPCs", "VPC", "Network", len(ec2_client.describe_vpcs().get("Vpcs", [])), f"{region} VPC inventory")
            region_result["services"]["subnets"] = self._service_entry("subnets", "Subnets", "SUB", "Network", len(ec2_client.describe_subnets().get("Subnets", [])), f"{region} subnet inventory")
        except ClientError as exc:
            region_result["warnings"].append(f"EC2 inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            lambda_client = self._client("lambda", region_name=region)
            region_result["services"]["lambda_functions"] = self._service_entry(
                "lambda_functions", "Lambda Functions", "LMB", "Compute", self._paginate_count(lambda_client, "list_functions", "Functions"), f"{region} Lambda functions"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"Lambda inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            rds_client = self._client("rds", region_name=region)
            region_result["services"]["rds_instances"] = self._service_entry(
                "rds_instances", "RDS Instances", "RDS", "Database", self._paginate_count(rds_client, "describe_db_instances", "DBInstances"), f"{region} RDS databases"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"RDS inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            elb_client = self._client("elbv2", region_name=region)
            region_result["services"]["load_balancers"] = self._service_entry(
                "load_balancers", "Load Balancers", "ALB", "Network", self._paginate_count(elb_client, "describe_load_balancers", "LoadBalancers"), f"{region} ALB/NLB inventory"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"ELB inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            ecs_client = self._client("ecs", region_name=region)
            cluster_arns = []
            paginator = ecs_client.get_paginator("list_clusters")
            for page in paginator.paginate():
                cluster_arns.extend(page.get("clusterArns", []))
            service_count = 0
            for cluster_arn in cluster_arns:
                service_count += self._paginate_count(ecs_client, "list_services", "serviceArns", cluster=cluster_arn)
            region_result["services"]["ecs_clusters"] = self._service_entry("ecs_clusters", "ECS Clusters", "ECS", "Compute", len(cluster_arns), f"{region} ECS clusters")
            region_result["services"]["ecs_services"] = self._service_entry("ecs_services", "ECS Services", "SVC", "Compute", service_count, f"{region} ECS services")
        except ClientError as exc:
            region_result["warnings"].append(f"ECS inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            ecr_client = self._client("ecr", region_name=region)
            region_result["services"]["ecr_repositories"] = self._service_entry(
                "ecr_repositories", "ECR Repositories", "ECR", "Compute", self._paginate_count(ecr_client, "describe_repositories", "repositories"), f"{region} ECR repositories"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"ECR inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            kms_client = self._client("kms", region_name=region)
            region_result["services"]["kms_keys"] = self._service_entry(
                "kms_keys", "KMS Keys", "KMS", "Security", self._paginate_count(kms_client, "list_keys", "Keys"), f"{region} KMS keys"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"KMS inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            cloudtrail_client = self._client("cloudtrail", region_name=region)
            trails = cloudtrail_client.describe_trails(includeShadowTrails=False).get("trailList", [])
            enabled_trails = 0
            for trail in trails:
                try:
                    status = cloudtrail_client.get_trail_status(Name=trail["TrailARN"])
                    if status.get("IsLogging"):
                        enabled_trails += 1
                except ClientError:
                    continue
            region_result["services"]["cloudtrail_trails"] = self._service_entry(
                "cloudtrail_trails",
                "CloudTrail Trails",
                "CTL",
                "Security",
                len(trails),
                f"Logging enabled: {enabled_trails}",
                "warning" if len(trails) == 0 or enabled_trails == 0 else "healthy",
            )
            region_result["services"]["cloudtrail_trails"]["enabled_count"] = enabled_trails
        except ClientError as exc:
            region_result["warnings"].append(f"CloudTrail inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            gd_client = self._client("guardduty", region_name=region)
            detectors = gd_client.list_detectors().get("DetectorIds", [])
            region_result["services"]["guardduty_detectors"] = self._service_entry(
                "guardduty_detectors", "GuardDuty", "GDT", "Security", len(detectors), f"{region} GuardDuty detectors", "healthy" if detectors else "not_enabled"
            )
        except ClientError as exc:
            region_result["warnings"].append(f"GuardDuty inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        try:
            sh_client = self._client("securityhub", region_name=region)
            sh_client.describe_hub()
            region_result["services"]["securityhub_regions"] = self._service_entry(
                "securityhub_regions", "Security Hub", "SH", "Security", 1, f"Enabled in {region}", "healthy"
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "Unknown")
            status = "not_enabled" if code in {"InvalidAccessException", "ResourceNotFoundException"} else "access_denied"
            region_result["services"]["securityhub_regions"] = self._service_entry(
                "securityhub_regions", "Security Hub", "SH", "Security", 0, f"{region}: {code}", status
            )

        try:
            inspector_client = self._client("inspector2", region_name=region)
            inspector_client.list_findings(maxResults=1)
            region_result["services"]["inspector_regions"] = self._service_entry(
                "inspector_regions", "Inspector", "INSP", "Security", 1, f"Enabled in {region}", "healthy"
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "Unknown")
            status = "not_enabled" if code in {"AccessDeniedException", "ValidationException", "ResourceNotFoundException"} else "access_denied"
            region_result["services"]["inspector_regions"] = self._service_entry(
                "inspector_regions", "Inspector", "INSP", "Security", 0, f"{region}: {code}", status
            )

        try:
            config_client = self._client("config", region_name=region)
            recorders = config_client.describe_configuration_recorders().get("ConfigurationRecorders", [])
            region_result["services"]["config_recorders"] = self._service_entry(
                "config_recorders",
                "AWS Config",
                "CFG",
                "Security",
                len(recorders),
                f"{region} configuration recorders",
                "healthy" if recorders else "not_enabled",
            )
        except ClientError as exc:
            region_result["warnings"].append(f"AWS Config inventory unavailable in {region}: {exc.response.get('Error', {}).get('Code', 'Unknown')}")

        return region_result

    def _merge_services(self, global_services: Dict[str, Dict[str, Any]], region_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: Dict[str, Dict[str, Any]] = {key: dict(value) for key, value in global_services.items()}
        for region_result in region_results:
            region = region_result["region"]
            for key, service in region_result["services"].items():
                if key not in merged:
                    merged[key] = {**service, "regions": [region]}
                    continue
                merged_service = merged[key]
                merged_service["count"] = int(merged_service.get("count", 0)) + int(service.get("count", 0))
                merged_service["regions"] = sorted(set([*merged_service.get("regions", []), region]))
                if service.get("public_count"):
                    merged_service["public_count"] = int(merged_service.get("public_count", 0)) + int(service.get("public_count", 0))
                if service.get("unencrypted_count"):
                    merged_service["unencrypted_count"] = int(merged_service.get("unencrypted_count", 0)) + int(service.get("unencrypted_count", 0))
                if service.get("enabled_count"):
                    merged_service["enabled_count"] = int(merged_service.get("enabled_count", 0)) + int(service.get("enabled_count", 0))

                statuses = {merged_service.get("status"), service.get("status")}
                if "access_denied" in statuses:
                    merged_service["status"] = "access_denied"
                elif "warning" in statuses:
                    merged_service["status"] = "warning"
                elif "not_enabled" in statuses and merged_service.get("count", 0) == 0:
                    merged_service["status"] = "not_enabled"
                else:
                    merged_service["status"] = "healthy"

                if key == "securityhub_regions":
                    merged_service["note"] = f"Enabled in {merged_service['count']} region(s)"
                elif key == "inspector_regions":
                    merged_service["note"] = f"Enabled in {merged_service['count']} region(s)"
                elif key == "config_recorders":
                    merged_service["note"] = f"Enabled in {merged_service['count']} region(s)"
                elif key == "guardduty_detectors":
                    merged_service["note"] = f"Enabled in {merged_service['count']} region(s)"
                elif key == "cloudtrail_trails":
                    merged_service["note"] = f"Logging enabled: {merged_service.get('enabled_count', 0)}"
                elif key == "security_groups":
                    merged_service["note"] = f"Public exposure groups: {merged_service.get('public_count', 0)}"
                elif key == "s3_buckets":
                    merged_service["note"] = f"Public: {merged_service.get('public_count', 0)} • Unencrypted: {merged_service.get('unencrypted_count', 0)}"

        return sorted(merged.values(), key=lambda item: (item.get("category", ""), item.get("name", "")))

    def _build_summary(self, services: List[Dict[str, Any]], warnings: List[str], region_count: int) -> Dict[str, Any]:
        total_resources = sum(int(service.get("count", 0)) for service in services if service.get("status") != "access_denied")
        public_resources = sum(int(service.get("public_count", 0)) for service in services)
        unencrypted_resources = sum(int(service.get("unencrypted_count", 0)) for service in services)
        missing_security_services = sum(
            1 for service in services
            if service.get("key") in {"guardduty_detectors", "securityhub_regions", "inspector_regions", "config_recorders"}
            and service.get("count", 0) == 0
        )
        inaccessible_services = sum(1 for service in services if service.get("status") == "access_denied")
        return {
            "total_resources": total_resources,
            "public_resources": public_resources,
            "unencrypted_resources": unencrypted_resources,
            "missing_security_services": missing_security_services,
            "inaccessible_services": inaccessible_services,
            "regions_scanned": region_count,
            "warning_count": len(warnings),
        }

    def _collect_inventory_sync(self) -> Dict[str, Any]:
        account_name, account_id = self._workspace_scope()
        global_services = self._collect_global_inventory()
        regions = self._list_regions()

        region_results: List[Dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=REGION_WORKERS) as executor:
            futures = [executor.submit(self._collect_region_inventory, region) for region in regions]
            for future in concurrent.futures.as_completed(futures):
                try:
                    region_results.append(future.result())
                except Exception as exc:
                    logger.warning("Security inventory regional collection failed: %s", exc)

        warnings = [warning for result in region_results for warning in result.get("warnings", [])]
        services = self._merge_services(global_services, region_results)
        summary = self._build_summary(services, warnings, len(regions))

        return {
            "account_name": account_name,
            "account_id": account_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "regions": regions,
            "summary": summary,
            "services": services,
            "warnings": warnings[:40],
            "policy_note": "Inventory uses read-only AWS APIs in the selected account context.",
        }

    async def get_inventory(self, force_refresh: bool = False) -> Dict[str, Any]:
        if force_refresh:
            payload = await asyncio.to_thread(self._collect_inventory_sync)
            self._cache.set("security-inventory", self._cache_key(), payload, ttl_seconds=INVENTORY_CACHE_TTL_SECONDS)
            payload["cache"] = {"status": "refreshed", "ttl_seconds": INVENTORY_CACHE_TTL_SECONDS}
            return payload

        key = self._cache_key()

        def fetcher():
            return self._collect_inventory_sync()

        payload = await asyncio.to_thread(
            self._cache.get_or_set,
            "security-inventory",
            key,
            fetcher,
            INVENTORY_CACHE_TTL_SECONDS,
        )
        payload["cache"] = {"status": "cached", "ttl_seconds": INVENTORY_CACHE_TTL_SECONDS}
        return payload


_security_inventory_service: Optional[SecurityInventoryService] = None


def get_security_inventory_service() -> SecurityInventoryService:
    global _security_inventory_service
    if _security_inventory_service is None:
        _security_inventory_service = SecurityInventoryService()
    return _security_inventory_service
