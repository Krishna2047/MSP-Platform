#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="${1:-/opt/msp-assistant}"
PYTHON_BIN="${2:-$ROOT_DIR/.venv/bin/python}"

cd "$ROOT_DIR"

CRON_CONTENT="$("$PYTHON_BIN" scripts/billing_automation_runner.py render-crontab --install-root "$ROOT_DIR" --python-bin "$PYTHON_BIN" | python -c 'import json,sys; payload=json.load(sys.stdin); print("\n".join(payload["entries"]))')"

TMP_CRON="$(mktemp)"
printf "%s\n" "$CRON_CONTENT" > "$TMP_CRON"
crontab "$TMP_CRON"
rm -f "$TMP_CRON"

echo "Installed billing automation crontab:"
printf "%s\n" "$CRON_CONTENT"
