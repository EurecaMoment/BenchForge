#!/usr/bin/env bash
# Stop DSH Web, BenchForge and PostgreSQL in order. Use --keep-db to retain the database.
# Stop local or remote Isaac Sim gRPC services separately.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
SERVER_CONFIG="$ROOT/config/generated/benchforge-server.local.json"
LEGACY_CONFIG="$ROOT/config/generated/spatialforge-server.local.json"
STATE="$ROOT/.benchforge"
RUN_DIR="$STATE/run"
SERVICE_PID_FILE="$RUN_DIR/benchforge.pid"
LEGACY_PID_FILE="$RUN_DIR/spatialforge.pid"
DSH_PID_FILE="$RUN_DIR/dsh.pid"
DB_PROJECT_FILE="$RUN_DIR/database-project"
DB_ENV="$ROOT/config/generated/database.env"
KEEP_DB=0
RESTART=0

for arg in "$@"; do
  case "$arg" in
    --keep-db) KEEP_DB=1 ;;
    --for-restart) RESTART=1 ;;
    -h | --help)
      echo "Usage: ./shutdown.sh [--keep-db]"
      exit 0
      ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# Verify the PID and command before stopping the process group. Force termination only after the timeout.
stop_process() {
  local name="$1" pidfile="$2" expected pid command group target matched=0
  shift 2
  if [ ! -f "$pidfile" ]; then
    echo "  $name was not started by this script"
    return 0
  fi
  pid="$(<"$pidfile")"
  if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
    echo "  Invalid PID for $name. Keeping the PID file." >&2
    return 1
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "  The recorded $name process has exited"
    rm -f "$pidfile"
    return 0
  fi
  command="$(ps -p "$pid" -o args= 2>/dev/null || true)"
  for expected in "$@"; do
    if [[ "$command" == *"$expected"* ]]; then
      matched=1
      break
    fi
  done
  if [ "$matched" -eq 0 ]; then
    echo "  PID mismatch for $name. Keeping the process and PID file." >&2
    return 1
  fi
  # start.sh uses setsid. Stop the owned session's process group so the Python
  # launcher does not leave its Node child listening after a restart.
  group="$(ps -p "$pid" -o pgid= 2>/dev/null | tr -d ' ' || true)"
  target="$pid"
  [ "$group" = "$pid" ] && target="-$pid"
  echo "  Stopping $name (PID: $pid)"
  kill -TERM -- "$target" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 -- "$target" 2>/dev/null || break
    sleep 1
  done
  if kill -0 -- "$target" 2>/dev/null && ! kill -KILL -- "$target" 2>/dev/null \
    && kill -0 -- "$target" 2>/dev/null; then
    echo "  $name is still running. Keeping its PID file." >&2
    return 1
  fi
  rm -f "$pidfile"
}

DB_PROJECT=""
if [ -f "$DB_PROJECT_FILE" ]; then
  DB_PROJECT="$(<"$DB_PROJECT_FILE")"
elif [ -f "$DB_ENV" ]; then
  DB_PROJECT="$("$PY" benchforge_app.py setting database.previous_project)"
fi
if [ "$RESTART" -eq 1 ] && [ -n "$DB_PROJECT" ]; then
  DB_MANAGED="$("$PY" benchforge_app.py setting database.managed)"
  if [ "$DB_MANAGED" = true ]; then
    NEXT_PROJECT="$("$PY" benchforge_app.py setting database.project)"
    if [ "$DB_PROJECT" = "$NEXT_PROJECT" ]; then KEEP_DB=1; fi
  fi
fi

echo "[1/3] Stopping BenchForge DSH Web"
stop_process "DSH Web" "$DSH_PID_FILE" "$ROOT/benchforge.py start"

echo "[2/3] Stopping BenchForge"
if [ -f "$SERVICE_PID_FILE" ] || [ ! -f "$LEGACY_PID_FILE" ]; then
  stop_process "BenchForge" "$SERVICE_PID_FILE" "$ROOT/benchforge_app.py serve" \
    "server.http_api --config $SERVER_CONFIG"
fi
if [ -f "$LEGACY_PID_FILE" ]; then
  stop_process "BenchForge" "$LEGACY_PID_FILE" "$ROOT/spatialforge_app.py serve" \
    "spatialforge.service --config $LEGACY_CONFIG"
fi

# Stop local or remote Isaac Sim gRPC services separately.

if [ "$KEEP_DB" -eq 1 ]; then
  echo "[3/3] Keeping PostgreSQL running"
  if [ -n "$DB_PROJECT" ]; then
    mkdir -p "$RUN_DIR"
    printf '%s\n' "$DB_PROJECT" > "$DB_PROJECT_FILE"
  fi
elif [ -z "$DB_PROJECT" ]; then
  echo "[3/3] No PostgreSQL project recorded for this instance"
else
  echo "[3/3] Stopping PostgreSQL ($DB_PROJECT)"
  "$PY" benchforge_app.py db --stop --project "$DB_PROJECT"
  mkdir -p "$RUN_DIR"
  : > "$DB_PROJECT_FILE"
fi

echo "Shutdown complete."
echo "Sessions persist in dsh-home/sessions. Refresh your browser tab after restarting to resume."
echo "   Only run rm -rf .benchforge/dsh-home if the session store is irreparably corrupted."
