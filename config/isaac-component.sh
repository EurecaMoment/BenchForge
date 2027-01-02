#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if [[ -z "${A100SIM_CONFIG:-}" && -f "$root/config/isaac.env" ]]; then
    export A100SIM_CONFIG="$root/config/isaac.env"
fi
source "$root/third_party/IsaacSim4A100/a100/config.sh"
export A100SIM_LOG_DIR="${A100SIM_LOG_DIR:-$A100SIM_ROOT/logs}"
component="${1:?missing component}"
case "$component" in
    grpc) command=("$A100SIM_CODE_ROOT/serve-grpc.sh") ;;
    scenes) command=("$A100SIM_CODE_ROOT/start-scenes.sh") ;;
    generic) command=("$A100SIM_CODE_ROOT/serve.sh" generic) ;;
    *) printf 'Unknown Isaac component %s\n' "$component" >&2; exit 2 ;;
esac
umask 077
mkdir -p "$A100SIM_LOG_DIR" "$A100SIM_LOCAL_STATE"
exec bash "${command[@]}" >>"$A100SIM_LOG_DIR/$component.log" 2>&1
