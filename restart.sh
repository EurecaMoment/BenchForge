#!/usr/bin/env bash
# Restart BenchForge and DSH Web while keeping the PostgreSQL project running.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

"$ROOT/shutdown.sh" --for-restart
exec "$ROOT/start.sh"
