#!/usr/bin/env bash
# One Conda environment and one entry point for the four BenchForge model services.
set -euo pipefail
umask 077

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
data="${BENCHFORGE_MODELS_DATA:-$HOME/benchforge-node3}"
prefix="${BENCHFORGE_MODELS_ENV:-$data/envs/models}"
conda="${BENCHFORGE_MODELS_CONDA:-${CONDA_EXE:-$(type -P conda || true)}}"
conda="${conda:-$HOME/miniconda3/bin/conda}"
cuda="${CUDA_HOME:-/usr/local/cuda-12.4}"
python="$prefix/bin/python"
requirements="$repo/config/requirements.txt"
trellis="$repo/third_party/FastTrellis2"
native="$data/native/trellis"
stamp="$native/requirements.txt"
units=(benchforge-node3-trellis benchforge-flux benchforge-sam3 benchforge-da3)
models=(trellis flux sam3 da3)

fail() { printf '%s\n' "$*" >&2; exit 1; }

native_runtime() {
    export CUDA_HOME="$cuda"
    export PATH="$prefix/bin:$cuda/bin:$PATH"
    export LD_LIBRARY_PATH="$prefix/lib:$cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
}

ready_environment() {
    local module
    [[ -x "$python" && -f "$stamp" ]] && cmp -s "$requirements" "$stamp" || return 1
    for module in libtrellis_cuda_arena trellis_xatlas_bounded_whole trellis_telea_gpu \
        trellis_telea_stream_seeded trellis_bvh_async; do
        [[ -f "$native/$module.so" ]] || return 1
    done
}

fetch_extension() {
    local name="$1" source="$2" revision="$3"
    local target="$trellis/third_party/$name"
    if [[ ! -e "$target/.git" && ( ! -d "$target" || -z "$(ls -A "$target")" ) ]]; then
        mkdir -p "$target"
        git -C "$target" init -q
        git -C "$target" remote add origin "$source"
    fi
    if [[ -e "$target/.git" ]] && ! git -C "$target" cat-file -e "$revision^{commit}" 2>/dev/null; then
        git -C "$target" fetch --no-tags --depth 1 origin "$revision"
        git -C "$target" checkout -q --detach FETCH_HEAD
    elif [[ -e "$target/.git" ]]; then
        git -C "$target" checkout -q --detach "$revision"
    fi
    if [[ -e "$target/.git" && -f "$target/.gitmodules" ]]; then
        git -C "$target" submodule update --init --recursive
    fi
}

install_environment() {
    [[ -x "$conda" ]] || fail "Conda executable missing: $conda"
    [[ -x "$cuda/bin/nvcc" ]] || fail "CUDA Toolkit 12.4 missing: $cuda"
    [[ -d "$trellis/fasttrellis2" ]] || fail "Initialize the BenchForge third_party sources first."
    local unit
    for unit in "${units[@]}"; do
        if systemctl --user is-active --quiet "$unit" &&
            systemctl --user show -p ExecStart --value "$unit" | grep -Fq 'start-models.sh serve'; then
            fail "Stop the shared model services before changing their Conda environment."
        fi
    done
    mkdir -p "$data/logs" "$native"
    if [[ ! -x "$python" ]]; then
        "$conda" create -y --prefix "$prefix" python=3.12 pip libjpeg-turbo libdeflate eigen
    fi
    native_runtime
    unset PYTHONPATH PYTHONHOME
    export PYTHONNOUSERSITE=1
    rm -f -- "$stamp"
    "$python" -m pip install -r "$requirements"
    export TORCH_CUDA_ARCH_LIST=8.0 GPU_ARCHS=8.0 MAX_JOBS="${MAX_JOBS:-6}"
    export CPATH="$prefix/include:$prefix/include/eigen3${CPATH:+:$CPATH}"
    export LIBRARY_PATH="$prefix/lib${LIBRARY_PATH:+:$LIBRARY_PATH}"
    fetch_extension CuMesh https://github.com/JeffreyXiang/CuMesh.git 12289e1062f0603f2f0d0771b02e1395d247f26f
    fetch_extension FlexGEMM https://github.com/JeffreyXiang/FlexGEMM.git 6dd94a859c26ee8246888502eada3dd8ad85532e
    fetch_extension nvdiffrast https://github.com/NVlabs/nvdiffrast.git refs/tags/v0.4.0
    fetch_extension utils3d https://github.com/EasternJournalist/utils3d.git 9a4eb15e4021b67b12c460c7057d642626897ec8
    local eigen
    for eigen in "$trellis/o-voxel/third_party/eigen" \
        "$trellis/third_party/CuMesh/third_party/cubvh/third_party/eigen"; do
        if [[ ! -f "$eigen/Eigen/Core" ]]; then
            mkdir -p "$eigen"
            ln -s "$prefix/include/eigen3/Eigen" "$eigen/Eigen"
        fi
    done
    (
        cd "$trellis"
        for component in CuMesh FlexGEMM nvdiffrast utils3d; do
            "$python" -m pip install --no-deps --no-build-isolation "./third_party/$component"
        done
        "$python" -m pip install --no-deps --no-build-isolation ./o-voxel
        "$python" fasttrellis2/build_extensions.py --cumesh-source third_party/CuMesh \
            --eigen-include "$prefix/include/eigen3" --output-dir "$native"
    )
    "$python" -m pip check
    cp -- "$requirements" "$stamp"
}

config_model() {
    local name="$1"
    local config="$data/config/$name.env"
    [[ -r "$config" ]] || fail "Missing model configuration: $config"
    set -a
    # The node's private, operator-managed model configuration supplies paths and credentials.
    source "$config"
    set +a
}

serve() {
    local name="$1"
    native_runtime
    config_model "$name"
    unset PYTHONHOME PYTHONPATH
    export CUDA_DEVICE_ORDER=PCI_BUS_ID PYTHONNOUSERSITE=1 PYTHONUNBUFFERED=1
    case "$name" in
        trellis)
            if [[ -n "${BENCHFORGE_TRELLIS_CONFIG:-}" ]]; then
                export FASTTRELLIS2_CONFIG="$BENCHFORGE_TRELLIS_CONFIG"
            fi
            export FASTTRELLIS2_CONDA_PREFIX="$prefix" CONDA_EXE="$conda"
            cd "$trellis"
            exec bash fasttrellis2/deploy/launch.sh "${FASTTRELLIS2_CONFIG:?}"
            ;;
        flux)
            export CUDA_VISIBLE_DEVICES=1 FLUX2KLEIN_CONDA_PREFIX="$prefix" FLUX2KLEIN_CONDA_EXE="$conda"
            cd "$repo/third_party/FastFLUX2Klein"
            exec bash service/run.sh serve --served-model-name flux2klein --max-batch-size 1 \
                --max-batch-size-1024 1 --text-batch-size 1 --compile none --no-compile-vae \
                --cuda-graph off --no-warm-edits
            ;;
        sam3)
            export CUDA_VISIBLE_DEVICES=2
            cd "$repo/third_party/FastSAM3"
            export PYTHONPATH="$PWD"
            exec "$python" -u -m sam3.api
            ;;
        da3)
            export CUDA_VISIBLE_DEVICES=3 PYTHON="$python"
            cd "$repo/third_party/FastDA3"
            export PYTHONPATH="$PWD/src"
            exec bash scripts/serve.sh --host 127.0.0.1 --port 5974 --max-batch-size 1 \
                --graph-batches 1 --max-gpu-memory-gb 18
            ;;
        *) fail "Unknown model: $name" ;;
    esac
}

write_units() {
    local directory="$HOME/.config/systemd/user"
    local backup="$data/unit-backups/models"
    local name source unit file index
    changed_units=()
    mkdir -p "$directory" "$backup"
    for index in "${!models[@]}"; do
        name="${models[$index]}"
        unit="${units[$index]}"
        file="$directory/$unit.service"
        case "$name" in
            trellis) source="$trellis" ;;
            flux) source="$repo/third_party/FastFLUX2Klein" ;;
            sam3) source="$repo/third_party/FastSAM3" ;;
            da3) source="$repo/third_party/FastDA3" ;;
        esac
        mkdir -p "$data/logs/$name"
        if [[ -f "$file" && ! -f "$backup/$unit.service" ]] && ! grep -Fq 'start-models.sh serve' "$file"; then
            cp -p -- "$file" "$backup/$unit.service"
        fi
        cat >"$file.new" <<EOF
[Unit]
Description=BenchForge model service - $name
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
WorkingDirectory=$source
Environment="BENCHFORGE_MODELS_DATA=$data"
Environment="BENCHFORGE_MODELS_ENV=$prefix"
Environment="BENCHFORGE_MODELS_CONDA=$conda"
Environment="CUDA_HOME=$cuda"
ExecStart=/bin/bash "$repo/start-models.sh" serve $name
Restart=on-failure
RestartSec=10
TimeoutStopSec=90
StandardOutput=append:$data/logs/$name/service.log
StandardError=inherit

[Install]
WantedBy=default.target
EOF
        if ! cmp -s "$file.new" "$file"; then
            mv -- "$file.new" "$file"
            changed_units+=("$unit")
        else
            rm -- "$file.new"
        fi
    done
    systemctl --user daemon-reload
}

wait_for_models() {
    "$python" - <<'PY'
from urllib.request import ProxyHandler, build_opener
from urllib.error import HTTPError
import json
import time

pending = {"TRELLIS": "5976/ready", "FLUX": "5973/health",
           "SAM3": "5975/healthz", "DA3": "5974/health"}
local_http = build_opener(ProxyHandler({}))
deadline = time.monotonic() + 720
while pending and time.monotonic() < deadline:
    for name, route in tuple(pending.items()):
        try:
            with local_http.open(f"http://127.0.0.1:{route}", timeout=3) as response:
                health = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    health = json.load(error)
                except ValueError:
                    continue
        except (OSError, ValueError):
            continue
        if health.get("state") == "failed" or health.get("error"):
            raise SystemExit(f"{name} startup failed. See its service log.")
        if health.get("ready") is True or health.get("state") == "ready":
            print(f"{name} ready at 127.0.0.1:{route.split('/')[0]}", flush=True)
            del pending[name]
    if pending:
        time.sleep(3)
if pending:
    raise SystemExit("Startup deadline exceeded: " + ", ".join(pending))
PY
}

stop_models() {
    local unit
    local loaded=()
    for unit in "${units[@]}"; do
        if [[ "$(systemctl --user show -p LoadState --value "$unit")" == loaded ]]; then
            loaded+=("$unit")
        fi
    done
    if (( ${#loaded[@]} )); then
        systemctl --user stop "${loaded[@]}"
    fi
}

start_models() {
    ready_environment || install_environment
    local name
    for name in "${models[@]}"; do
        [[ -r "$data/config/$name.env" ]] || fail "Missing model configuration: $data/config/$name.env"
    done
    local build="$trellis/fasttrellis2/build"
    if [[ "$(readlink -f -- "$build" || true)" != "$native" ]]; then
        [[ ! -e "$data/native/trellis-previous" ]] || fail "Previous TRELLIS build already backed up."
        stop_models
        if [[ -e "$build" || -L "$build" ]]; then
            mkdir -p "$data/native"
            mv -- "$build" "$data/native/trellis-previous"
        fi
        ln -s -- "$native" "$build"
    fi
    write_units
    systemctl --user enable "${units[@]}"
    if (( ${#changed_units[@]} )); then
        systemctl --user try-restart "${changed_units[@]}"
    fi
    systemctl --user start "${units[@]}"
    wait_for_models
}

case "${1:-start}" in
    install|start|stop|restart)
        mkdir -p "$data"
        exec 9>"$data/models-deployment.lock"
        flock -n 9 || fail "Another model deployment command is already running."
        ;;
esac

case "${1:-start}" in
    install)
        if ! ready_environment; then install_environment; fi
        ;;
    start) start_models ;;
    stop) stop_models ;;
    restart)
        stop_models
        start_models
        ;;
    status) systemctl --user --no-pager status "${units[@]}" ;;
    serve) serve "${2:?Specify a model}" ;;
    -h|--help)
        printf '%s\n' 'Usage: bash start-models.sh [start|install|stop|restart|status]' \
            'Uses existing model weights and private configuration in ~/benchforge-node3/config.' \
            'The first start installs config/requirements.txt and builds TRELLIS CUDA extensions.' \
            'GPU assignment: TRELLIS 0, FLUX 1, SAM3 2, DA3 3.'
        ;;
    *) fail "Unknown command: $1. See bash start-models.sh --help." ;;
esac
