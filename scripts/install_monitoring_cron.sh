#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="${1:-/opt/msp-assistant}"
PYTHON_BIN="${2:-$APP_ROOT/.venv/bin/python}"
RUNNER="$APP_ROOT/scripts/monitoring_runner.py"
CRON_LINE="*/5 * * * * $PYTHON_BIN $RUNNER run-due >> /var/log/msp-monitoring.log 2>&1"

tmpfile="$(mktemp)"
crontab -l 2>/dev/null | grep -v "monitoring_runner.py run-due" > "$tmpfile" || true
echo "$CRON_LINE" >> "$tmpfile"
crontab "$tmpfile"
rm -f "$tmpfile"

echo "Installed monitoring cron:"
echo "$CRON_LINE"
