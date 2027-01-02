#!/usr/bin/env bash
# Start PostgreSQL, BenchForge and DSH Web in order.
# Run start.sh web from systemd or a terminal to launch DSH Web in the foreground against a ready backend.
# Read config/benchforge.local.json and write logs and runtime state under .benchforge/.
# Start local or remote Isaac Sim gRPC services separately.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PY="$ROOT/.venv/bin/python"
PRESET="$ROOT/config/generated/benchforge.local.yml"
STATE="$ROOT/.benchforge"
RUN_DIR="$STATE/run"
LOG_DIR="$STATE/logs"
SERVICE_PID_FILE="$RUN_DIR/benchforge.pid"
LEGACY_PID_FILE="$RUN_DIR/spatialforge.pid"
DSH_PID_FILE="$RUN_DIR/dsh.pid"
DB_PROJECT_FILE="$RUN_DIR/database-project"

# Report startup failures on stderr and exit with a nonzero status.
die() { echo "Error: $*" >&2; exit 1; }

[ "$#" -le 1 ] && [[ "${1:-}" == "" || "$1" == web ]] || die "Usage: $0 [web]"
for path in "$PY" "$PRESET" "$STATE/runtime.json"; do
  [ -e "$path" ] || die "Missing $path. Follow the installation instructions in the README first."
done

DSH_START=("$PY" "$ROOT/benchforge.py" start --config-synced --local-database --no-open)
if [[ "${1:-}" == web ]]; then
  exec "${DSH_START[@]}"
fi

mkdir -p "$RUN_DIR" "$LOG_DIR"
SERVICE_PY="$("$PY" benchforge_app.py setting backend.python)"
[ -x "$SERVICE_PY" ] || die "Missing $SERVICE_PY. Run python benchforge_app.py setup first."

# Check whether the TCP port is listening.
port_open() { ss -ltn 2>/dev/null | grep ":$1 " > /dev/null; }

# Check the saved PID and require a restart if the process is alive but its port is unavailable.
check_previous_process() {
  local name="$1" pidfile="$2" port="$3" pid
  if [ -f "$pidfile" ]; then
    pid="$(<"$pidfile")"
    if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
      die "Invalid PID recorded for $name"
    fi
    if kill -0 "$pid" 2>/dev/null && ! port_open "$port"; then
      die "$name is running but port $port is closed. Run ./restart.sh"
    fi
  fi
}

WEB_PORT="$("$PY" benchforge_app.py setting web.port)"
SERVICE_PORT="$("$PY" benchforge_app.py setting server.port)"
if [[ ! "$WEB_PORT" =~ ^[1-9][0-9]*$ || ! "$SERVICE_PORT" =~ ^[1-9][0-9]*$ ]]; then
  die "Could not determine valid Web and BenchForge ports"
fi
check_previous_process "DSH Web" "$DSH_PID_FILE" "$WEB_PORT"
check_previous_process "BenchForge" "$SERVICE_PID_FILE" "$SERVICE_PORT"
if [ -f "$LEGACY_PID_FILE" ]; then
  LEGACY_PID="$(<"$LEGACY_PID_FILE")"
  if [[ "$LEGACY_PID" =~ ^[1-9][0-9]*$ ]] && kill -0 "$LEGACY_PID" 2>/dev/null; then
    die "An older service is running. Run ./restart.sh to complete the upgrade"
  fi
fi

PREVIOUS_PROJECT=""
if [ -f "$DB_PROJECT_FILE" ]; then
  PREVIOUS_PROJECT="$(<"$DB_PROJECT_FILE")"
else
  PREVIOUS_PROJECT="$("$PY" benchforge_app.py setting database.previous_project)"
fi
if [ -n "$PREVIOUS_PROJECT" ]; then
  DB_MANAGED="$("$PY" benchforge_app.py setting database.managed)"
  DB_PROJECT="$("$PY" benchforge_app.py setting database.project)"
  if [ "$DB_MANAGED" != true ] || [ "$DB_PROJECT" != "$PREVIOUS_PROJECT" ]; then
    die "The database project or deployment mode changed. Run ./restart.sh to apply it"
  fi
fi
"$PY" benchforge_app.py sync

"${DSH_START[@]}" --port "$WEB_PORT" --check-config

# Poll once a second until the port opens or the timeout expires.
wait_port() {
  local port="$1" timeout="$2" i
  for ((i = 0; i < timeout; i++)); do
    port_open "$port" && return 0
    sleep 1
  done
  return 1
}

# DSH prints its token only after the loader finishes, which can stall after binding the port.
# Count token lines in the DSH log. A missing log counts as zero.
token_line_count() {
  local count
  count="$(grep -c 'dsh web: .*token=' "$LOG_DIR/dsh.log" 2>/dev/null || true)"
  # The log does not exist on the first installation.
  printf '%s\n' "${count:-0}"
}

# Wait for a new token line from this startup.
wait_new_token() {
  local before="$1" timeout="$2" i
  for ((i = 0; i < timeout; i++)); do
    [ "$(token_line_count)" -gt "$before" ] && return 0
    sleep 1
  done
  return 1
}

# Find the latest local token URL matching the configured DSH port.
latest_url() {
  grep -oE "http://127.0.0.1:${WEB_PORT}/?\\?token=[A-Za-z0-9_-]+" "$LOG_DIR/dsh.log" 2>/dev/null | tail -n 1 || true
}

# Return the HTTP status of the token URL to check readiness.
url_status() { curl -s -o /dev/null -w '%{http_code}' "$1" 2>/dev/null || true; }

# Terminate the failed process group or process and remove its PID file.
fail_start() {
  local pidfile="$1" pid
  pid="$(<"$pidfile")"
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM -- "$pid" 2>/dev/null || true
  rm -f "$pidfile"
}

DB_MANAGED="$("$PY" benchforge_app.py setting database.managed)"
if [ "$DB_MANAGED" = true ]; then
  DB_PROJECT="$("$PY" benchforge_app.py setting database.project)"
  echo "[1/3] Starting PostgreSQL ($DB_PROJECT)"
  printf '%s\n' "$DB_PROJECT" > "$DB_PROJECT_FILE"
  "$PY" benchforge_app.py db --project "$DB_PROJECT"
elif [ "$DB_MANAGED" = false ]; then
  echo "[1/3] Using external PostgreSQL"
  : > "$DB_PROJECT_FILE"
else
  die "Could not determine the database deployment mode"
fi

echo "[2/3] Starting BenchForge on port $SERVICE_PORT"
if port_open "$SERVICE_PORT"; then
  echo "  Port already in use. Keeping the running process."
else
  echo "==== $(date '+%F %T') start ====" >> "$LOG_DIR/benchforge.log"
  # Detach from the terminal so the service survives logout.
  setsid "$PY" "$ROOT/benchforge_app.py" serve >> "$LOG_DIR/benchforge.log" 2>&1 < /dev/null &
  echo $! > "$SERVICE_PID_FILE"
  if ! wait_port "$SERVICE_PORT" 90; then
    tail -n 20 "$LOG_DIR/benchforge.log" >&2 || true
    fail_start "$SERVICE_PID_FILE"
    die "BenchForge failed to listen on $SERVICE_PORT within 90 seconds. See $LOG_DIR/benchforge.log"
  fi
  echo "  Started (PID $(<"$SERVICE_PID_FILE"))"
fi

echo "[3/3] Starting BenchForge DSH Web on port $WEB_PORT"
WEB_STARTED=false
if port_open "$WEB_PORT"; then
  echo "  Port already in use. Keeping the running process."
else
  TOKEN_BEFORE="$(token_line_count)"
  echo "==== $(date '+%F %T') start ====" >> "$LOG_DIR/dsh.log"
  setsid "${DSH_START[@]}" --port "$WEB_PORT" >> "$LOG_DIR/dsh.log" 2>&1 < /dev/null &
  echo $! > "$DSH_PID_FILE"
  if ! wait_port "$WEB_PORT" 240; then
    tail -n 20 "$LOG_DIR/dsh.log" >&2 || true
    fail_start "$DSH_PID_FILE"
    die "DSH failed to listen on $WEB_PORT within 240 seconds. See $LOG_DIR/dsh.log"
  fi
  # Wait for a fresh token even after the port opens.
  if ! wait_new_token "$TOKEN_BEFORE" 180; then
    tail -n 20 "$LOG_DIR/dsh.log" >&2 || true
    echo "DSH opened its port but startup stalled for 180 seconds without a new token." >&2
    echo "  inotify watch limit=$(cat /proc/sys/fs/inotify/max_user_watches 2>/dev/null || echo unknown)" >&2
    echo "  HMR can stall when file watches run out. Increase the limit and retry:" >&2
    echo "    sudo sysctl -w fs.inotify.max_user_watches=524288" >&2
    fail_start "$DSH_PID_FILE"
    die "Stopped the stalled DSH process to release the port. See $LOG_DIR/dsh.log"
  fi
  echo "  Started (PID $(<"$DSH_PID_FILE"))"
  WEB_STARTED=true
fi

echo
if "$PY" benchforge_app.py status > /dev/null 2>&1; then
  echo "  BenchForge backend is healthy"
else
  die "Backend health check failed. Check the service logs in $LOG_DIR"
fi

if [ "$WEB_STARTED" = false ]; then
  echo "  Keeping DSH Web running on port $WEB_PORT"
  exit 0
fi

URL="$(latest_url)"
WEB_STATUS=""
[ -n "$URL" ] && WEB_STATUS="$(url_status "$URL")"
if [ -z "$URL" ]; then
  die "DSH Web token URL missing. Check $LOG_DIR/dsh.log"
fi
if [ "$WEB_STATUS" != "200" ] && [ "$WEB_STATUS" != "303" ]; then
  die "DSH Web token readiness check returned $WEB_STATUS. Check $LOG_DIR/dsh.log"
fi
echo
echo "Startup complete."
echo "  Server: http://127.0.0.1:$SERVICE_PORT"
echo "  Web:    ${URL:-http://127.0.0.1:$WEB_PORT/ (see .benchforge/logs/dsh.log for the token)}"
echo "  Logs:   $LOG_DIR"
echo "  Stop:   ./shutdown.sh"
