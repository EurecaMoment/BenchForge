#!/usr/bin/env bash
set -euo pipefail
root="$HOME/GitHub/BenchForge"
export A100SIM_CONFIG="$root/config/isaac.env"
source "$root/third_party/IsaacSim4A100/a100/config.sh"
component="${1:?missing component}"
umask 077
mkdir -p "$A100SIM_LOG_DIR" "$A100SIM_LOCAL_STATE"
exec >>"$A100SIM_LOG_DIR/$component.log" 2>&1
case "$component" in
    grpc) exec bash "$A100SIM_CODE_ROOT/serve-grpc.sh" ;;
    scenes) exec bash "$A100SIM_CODE_ROOT/start-scenes.sh" ;;
    generic) exec bash "$A100SIM_CODE_ROOT/serve.sh" generic ;;
    *) printf 'Unknown Isaac component %s\n' "$component" >&2; exit 2 ;;
esac
