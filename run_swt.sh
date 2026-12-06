#!/usr/bin/env bash
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
source "$source_dir/local_model.sh"
export DOCKER_HOST="unix://$repair_root/benchmarks/swt/docker-runtime/docker.sock"
export DOCKER_CONFIG="$repair_root/benchmarks/swt/docker-config"
export PATH="$repair_root/tools/docker-rootless:$PATH"
exec "$repair_root/benchmarks/swt/venv/bin/python" -B "$source_dir/swt_control.py" "$@"
