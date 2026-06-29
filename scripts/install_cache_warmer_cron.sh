#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="${1:-/opt/msp-assistant}"
PYTHON_BIN="${2:-$APP_ROOT/.venv/bin/python}"
RUNNER="$APP_ROOT/scripts/cache_warmer.py"
CRON_LINE="*/15 * * * * $PYTHON_BIN $RUNNER warm-defaults >> /var/log/msp-cache-warmer.log 2>&1"

tmpfile="$(mktemp)"
crontab -l 2>/dev/null | grep -v "cache_warmer.py warm-defaults" > "$tmpfile" || true
echo "$CRON_LINE" >> "$tmpfile"
crontab "$tmpfile"
rm -f "$tmpfile"

echo "Installed cache warmer cron:"
echo "$CRON_LINE"
