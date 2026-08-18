#!/usr/bin/env bash
#
# Send a Telegram maintenance notice before/after a deploy restart.
# Usage: bash deploy/notify_restart.sh "About to restart..."  |  "...restarted."
# Reads TELEGRAM_* from the bot's .env.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # auto-detect
MSG="${1:-⚙️ Bot maintenance / deploy in progress…}"

# Load .env vars (token + chat id) if present
if [ -f "$REPO_DIR/.env" ]; then
  set -a; source "$REPO_DIR/.env"; set +a
fi

TOKEN="${TELEGRAM_BOT_TOKEN:-}"
CHAT="${TELEGRAM_CHAT_ID:-}"
[ -z "$TOKEN" ] && { echo "no TELEGRAM_BOT_TOKEN"; exit 0; }
[ -z "$CHAT" ] && { echo "no TELEGRAM_CHAT_ID"; exit 0; }

curl -s -X POST \
  "https://api.telegram.org/bot${TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${CHAT}" \
  --data-urlencode "text=${MSG}" \
  --data-urlencode "parse_mode=HTML" >/dev/null 2>&1 || true
echo "notified."
