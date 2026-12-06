#!/usr/bin/env bash
set -euo pipefail
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
source "$source_dir/local_model.sh"
export PIP_CACHE_DIR="$repair_root/cache/pip"
testing_env="$repair_root/testing-venv"
/usr/bin/python3 -m venv --without-pip "$testing_env"
python3 -m pip --python "$testing_env" install -r "$source_dir/requirements-testing.txt"
"$testing_env/bin/python" -B -c 'from importlib.metadata import version; print(*(f"{name} {version(name)}" for name in ("coverage", "mutmut", "pytest")))'
