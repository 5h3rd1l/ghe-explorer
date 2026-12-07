#!/bin/bash
# Start (or restart) the GHE Explorer dashboard in the background.
# Safe to re-run: it stops its own previous instance (by PID, tracked
# in ghe-explorer.pid) before starting a new one.
#
# Usage:
#   export GHE_HOST=github.yourcompany.com
#   export GHE_TOKEN=ghp_yourtoken
#   ./run.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [ -z "${GHE_HOST:-}" ] || [ -z "${GHE_TOKEN:-}" ]; then
  echo "Error: set GHE_HOST and GHE_TOKEN before running."
  echo "  export GHE_HOST=github.yourcompany.com"
  echo "  export GHE_TOKEN=ghp_yourtoken"
  exit 1
fi

LOG="$DIR/ghe-explorer.log"
PIDFILE="$DIR/ghe-explorer.pid"

if [ -f "$PIDFILE" ]; then
  OLD_PID="$(cat "$PIDFILE")"
  if kill -0 "$OLD_PID" 2>/dev/null; then
    echo "Stopping previous instance (pid $OLD_PID)..."
    kill "$OLD_PID"
    sleep 1
  fi
  rm -f "$PIDFILE"
fi

nohup python3 -u app.py > "$LOG" 2>&1 &
echo $! > "$PIDFILE"
sleep 1

if kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "GHE Explorer running at http://127.0.0.1:5000"
  echo "  pid: $(cat "$PIDFILE")   log: $LOG"
  echo "  stop with: kill \$(cat $PIDFILE)"
else
  echo "Failed to start - check $LOG"
  exit 1
fi
