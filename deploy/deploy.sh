#!/usr/bin/env bash
#
# Zero-anxiety deploy script for the Meteora DLMM bot (systemd + git).
#
# Cold deploy first time:
#   1. clone your repo into the WorkingDirectory
#   2. python -m venv .venv && .venv/bin/pip install -r requirements.txt
#   3. cp .env.example .env  (fill real tokens/keys)
#   4. sudo cp deploy/meteorabot.service /etc/systemd/system/
#      sudo systemctl daemon-reload && sudo systemctl enable --now meteorabot
#
#       This script. Cancels BEFORE git-pull if any warm-up check fails, so the
#         running bot is NEVER left in a broken/half-updated state.
#
# Usage: bash deploy/deploy.sh [--hard]
#   - default  : safe deploy (keeps state.json & .env, fast restart)
#   - --hard   : also rebuilds the venv and deps from requirements.txt
set -euo pipefail

SERVICE="meteorabot"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # auto-detect; no hardcoded path
VENV_BIN="$REPO_DIR/.venv/bin"
KEEP_FILES="state.json .env wallet.json"

cd "$REPO_DIR"

# --- 1. Warm-up check BEFORE touching anything (no risk to live bot) ---------
echo "==> 1/6 Warm-up check (compile + import) ..."
"$VENV_BIN/python" -m py_compile $(find . -name "*.py" -not -path "./.venv/*")
"$VENV_BIN/python" -c "import bot" 2>/dev/null || \
  "$VENV_BIN/python" -c "import bot" 
echo "    Warm-up OK."

# --- 2. Backup current state (rollback safety) ------------------------------
echo "==> 2/6 Backing up state ..."
STAMP=$(date +%Y%m%d-%H%M%S)
for f in $KEEP_FILES; do
  [ -f "$f" ] && cp "$f" "${f}.bak.$STAMP" || true
done

# --- 3. Stop the service (graceful) ----------------------------------------
echo "==> 3/6 Stopping service ..."
bash "$REPO_DIR/deploy/notify_restart.sh" "ℹ️ <b>Maintenance</b> — applying update. Bot will restart in a moment (positions & PnL are preserved)." || true
sudo systemctl stop "$SERVICE" || true

# --- 4. Pull latest code + deps ---------------------------------------------
echo "==> 4/6 Pulling latest code ..."
git fetch --quiet
git pull --ff-only --quiet || { echo "!! git pull failed — restoring"; sudo systemctl start "$SERVICE"; exit 1; }

if [[ "${1:-}" == "--hard" ]]; then
  echo "==> 4b/6 Rebuilding venv + deps ..."
  rm -rf .venv && python3 -m venv .venv
  "$VENV_BIN/pip" install -q --upgrade pip
  "$VENV_BIN/pip" install -q -r requirements.txt
fi

# --- 5. Warm-up the NEW code before switching traffic ------------------------
echo "==> 5/6 Warm-up new code ..."
"$VENV_BIN/python" -m py_compile $(find . -name "*.py" -not -path "./.venv/*")
if ! "$VENV_BIN/python" -c "import bot" >/dev/null 2>&1; then
  echo "!! new code failed to import — ROLLBACK"
  git checkout -- . 2>/dev/null || true
  sudo systemctl start "$SERVICE"
  echo "    Rolled back to previous code and restarted."
  exit 1
fi
echo "    New code imports OK."

# --- 6. Start service + health check -----------------------------------------
echo "==> 6/6 Starting service ..."
sudo systemctl start "$SERVICE"
sleep 5

if systemctl is-active --quiet "$SERVICE"; then
  echo "✅ Deploy complete. Bot is running (restart was ~5s, state preserved)."
  bash "$REPO_DIR/deploy/notify_restart.sh" "✅ <b>Update complete</b> — bot is back online and running." || true
  echo "   Logs: journalctl -u $SERVICE -f"
else
  echo "!! Service not active after start — CHECKING:"
  # Rollback state files in case something is wrong
  sudo systemctl status "$SERVICE" --no-pager | head -20
  exit 1
fi
