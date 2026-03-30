#!/bin/bash
# Auto-update loop for Eclair validator
# Checks for new commits every 5 minutes, pulls and restarts if updated
#
# Usage:
#   bash scripts/auto_update.sh
#   nohup bash scripts/auto_update.sh &
#   pm2 start bash --name eclair-autoupdate -- scripts/auto_update.sh

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INTERVAL=${1:-300}

cd "$REPO_DIR" || exit 1
echo "[auto-update] Watching $REPO_DIR (every ${INTERVAL}s)"

while true; do
    sleep "$INTERVAL"

    git fetch origin main --quiet 2>/dev/null || continue

    LOCAL=$(git rev-parse HEAD 2>/dev/null)
    REMOTE=$(git rev-parse origin/main 2>/dev/null)

    if [ "$LOCAL" != "$REMOTE" ]; then
        echo "[auto-update] New commits detected, pulling..."
        git pull origin main --quiet 2>&1

        if git diff "$LOCAL" "$REMOTE" --name-only | grep -q "pyproject.toml"; then
            echo "[auto-update] pyproject.toml changed, reinstalling..."
            pip install -e . --quiet 2>&1
        fi

        echo "[auto-update] Updated to $(git rev-parse --short HEAD). Restarting..."
        pkill -f "python3.*eclair" 2>/dev/null || true
        echo "[auto-update] Validator stopped. Should auto-restart via PM2/systemd."
    fi
done
