"""
Cron-friendly monitoring runner.

Examples:
  python scripts/monitoring_runner.py run-due
  python scripts/monitoring_runner.py run-once
  python scripts/monitoring_runner.py render-crontab
"""

from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = ROOT / "backend"
for candidate in (ROOT, BACKEND_ROOT):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

os.environ.setdefault("PYTHONUNBUFFERED", "1")

from app.services.monitoring_service import get_monitoring_service  # noqa: E402


DEFAULT_CRON = "*/5 * * * *"
METADATA_BASE = "http://169.254.169.254/latest"


def _fetch_imds_token() -> str | None:
    request = urllib.request.Request(f"{METADATA_BASE}/api/token", method="PUT")
    request.add_header("X-aws-ec2-metadata-token-ttl-seconds", "21600")
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.read().decode("utf-8")
    except Exception:
        return None


def _fetch_metadata(path: str, token: str | None = None) -> str | None:
    request = urllib.request.Request(f"{METADATA_BASE}/{path}")
    if token:
        request.add_header("X-aws-ec2-metadata-token", token)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _build_worker_heartbeat() -> dict[str, str | int]:
    token = _fetch_imds_token()
    hostname = socket.gethostname()
    private_ip = None
    try:
        private_ip = socket.gethostbyname(hostname)
    except OSError:
        private_ip = None

    return {
        "worker_type": "ec2-cron",
        "hostname": hostname,
        "instance_id": _fetch_metadata("meta-data/instance-id", token) or os.getenv("EC2_INSTANCE_ID") or "",
        "instance_name": os.getenv("MONITORING_WORKER_NAME", ""),
        "availability_zone": _fetch_metadata("meta-data/placement/availability-zone", token) or "",
        "region": os.getenv("AWS_REGION") or "",
        "private_ip": _fetch_metadata("meta-data/local-ipv4", token) or private_ip or "",
        "public_ip": _fetch_metadata("meta-data/public-ipv4", token) or "",
        "app_root": str(ROOT),
        "python_bin": sys.executable,
        "command": "monitoring_runner.py run-due",
        "expected_interval_minutes": 5,
    }


async def run_due() -> None:
    service = get_monitoring_service()
    await service.record_worker_heartbeat(_build_worker_heartbeat())
    result = await service.evaluate_due(actor="cron")
    print(result)


async def run_once() -> None:
    service = get_monitoring_service()
    await service.record_worker_heartbeat(
        {
            **_build_worker_heartbeat(),
            "worker_type": "manual-cli",
            "command": "monitoring_runner.py run-once",
        }
    )
    result = await service.evaluate_now(actor="manual-cli")
    print(result)


def render_crontab(venv_python: str | None = None) -> None:
    python_bin = venv_python or sys.executable
    runner = ROOT / "scripts" / "monitoring_runner.py"
    print(f"{DEFAULT_CRON} {python_bin} {runner} run-due >> /var/log/msp-monitoring.log 2>&1")


def main() -> None:
    parser = argparse.ArgumentParser(description="MSP monitoring cron runner")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run-due")
    sub.add_parser("run-once")
    render = sub.add_parser("render-crontab")
    render.add_argument("--python", dest="python_bin", default=None)
    args = parser.parse_args()

    if args.command == "run-due":
        asyncio.run(run_due())
    elif args.command == "run-once":
        asyncio.run(run_once())
    else:
        render_crontab(args.python_bin)


if __name__ == "__main__":
    main()
