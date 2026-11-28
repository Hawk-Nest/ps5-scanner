#!/bin/sh
# One scanner run on the Mac, started by launchd (see mac/install.sh).
# Unlike the cloud task, state persists between runs, so an in-stock product alerts once.
set -eu

REPO_DIR=$(cd "$(dirname "$0")/.." && pwd)
CONFIG_DIR="$HOME/.config/ps5-scanner"
DATA_DIR="$HOME/Library/Application Support/ps5-scanner"
LOG_FILE="$HOME/Library/Logs/ps5-scanner.log"
MAX_LOG_LINES=5000

mkdir -p "$DATA_DIR" "$(dirname "$LOG_FILE")"

# env holds ALERT_CHANNEL (mac or ntfy), NTFY_TOPIC, BLIND_RUNS and optionally
# MAX_PRICE and PS5_PYTHON; written by install.sh.
if [ -f "$CONFIG_DIR/env" ]; then
    set -a
    . "$CONFIG_DIR/env"
    set +a
fi
PYTHON=${PS5_PYTHON:-/opt/homebrew/bin/python3.12}
export STATE_FILE="$DATA_DIR/state.json"

"$PYTHON" "$REPO_DIR/ps5_scanner.py" "$@" >>"$LOG_FILE" 2>&1 || echo "$(date -u '+%Y-%m-%d %H:%M UTC') scanner exited with status $?" >>"$LOG_FILE"

# Keep the log bounded (about 14 lines per run).
if [ "$(wc -l <"$LOG_FILE")" -gt "$MAX_LOG_LINES" ]; then
    tail -n "$MAX_LOG_LINES" "$LOG_FILE" >"$LOG_FILE.tmp" && mv "$LOG_FILE.tmp" "$LOG_FILE"
fi
