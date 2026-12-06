# Shared data paths and Qwen runtime for both workbench entry points.
export REPAIR_ROOT="${REPAIR_ROOT:-/data/zjr/cloud_code_repair}"
repair_root="$REPAIR_ROOT"
model_root=/data/zjr/camcat_studio
model_file="${REPAIR_MODEL_FILE:-$model_root/models/Qwen3.6-27B-GGUF/Qwen3.6-27B-Q4_K_M.gguf}"
model_bin="${REPAIR_LLAMA_BIN_DIR:-$model_root/tools/llama-native-b12375/bin}"
repair_binary="${REPAIR_OPENCODE_BIN:-$repair_root/bin/opencode}"
export TMPDIR="$repair_root/tmp" TORCH_HOME="$repair_root/cache/torch" HF_HOME="$repair_root/cache/huggingface"
export HF_HUB_CACHE="$HF_HOME/hub" TORCH_EXTENSIONS_DIR="$repair_root/cache/torch-extensions"
export MPLCONFIGDIR="$repair_root/cache/matplotlib" CUDA_CACHE_PATH="$repair_root/cache/cuda"
export XDG_CACHE_HOME="$repair_root/cache" XDG_DATA_HOME="$repair_root/state/data" XDG_CONFIG_HOME="$repair_root/state/config"
export XDG_STATE_HOME="$repair_root/state/users" PYTHONDONTWRITEBYTECODE=1
if [[ -z ${REPAIR_TEST_PACKAGES:-} ]]; then
    testing_python=$(/usr/bin/python3 -c 'import sys; print("python%d.%d" % sys.version_info[:2])')
    REPAIR_TEST_PACKAGES="$repair_root/testing-venv/lib/$testing_python/site-packages"
fi
export REPAIR_TEST_PACKAGES
mkdir -p "$TMPDIR" "$TORCH_HOME" "$HF_HUB_CACHE" "$TORCH_EXTENSIONS_DIR" "$MPLCONFIGDIR" "$CUDA_CACHE_PATH"

repair_gpu_uuid() {
    local info uuid free_mib weights
    [[ -x "$repair_binary" && -x "$model_bin/llama-server" && -r "$model_file" ]] || { echo '缺少本机 OpenCode 或模型文件' >&2; return 1; }
    info=$(nvidia-smi -i "$1" --query-gpu=uuid,memory.free --format=csv,noheader,nounits) || return 1
    IFS=, read -r uuid free_mib <<< "$info"
    weights=$(( ($(stat -Lc '%s' "$model_file") + 1048575) / 1048576 ))
    if (( free_mib < weights )); then
        echo "GPU $1 仅余 $free_mib MiB，权重约 $weights MiB" >&2
        return 1
    fi
    echo "$uuid"
}

repair_model() {
    local gpu_uuid=$1 port=$2 key_file=$3 slots=$4 predict=${5:-2048} context=${6:-16384}
    export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES="$gpu_uuid" LD_LIBRARY_PATH="$model_bin:${REPAIR_CUDA_LIB_DIR:-/home/zjr/cuda-12.1/lib64}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    exec "$model_bin/llama-server" --model "$model_file" --alias qwen --host 127.0.0.1 --port "$port" \
        --api-key-file "$key_file" --ctx-size "$((context * slots))" --parallel "$slots" --cont-batching \
        --metrics --slots --n-gpu-layers 999 --flash-attn on --fit-target 2560 --threads 4 --threads-batch 4 \
        --n-predict "$predict" --reasoning-budget 0 --jinja --no-webui
}

repair_wait_model() {
    python3 - "$1" "$2" "$3" <<'PY'
import http.client, pathlib, sys, time
port, key, pid = sys.argv[1:]
auth = "Bearer " + pathlib.Path(key).read_text().strip()
process = pathlib.Path("/proc", pid)
started = last_progress = time.monotonic()
previous_read = 0
while True:
    now = time.monotonic()
    try:
        if (process / "stat").read_text().rsplit(") ", 1)[1].startswith("Z"):
            raise SystemExit("模型启动失败，请查看 model.log")
        # Health checks cause socket traffic. Only physical disk reads count as progress.
        for line in (process / "io").read_text().splitlines():
            if line.startswith("read_bytes:"):
                disk_read = int(line.split()[1])
                if disk_read > previous_read:
                    previous_read, last_progress = disk_read, now
                break
    except FileNotFoundError:
        raise SystemExit("模型进程已退出，请查看 model.log")
    except PermissionError:
        pass
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2)
    try:
        conn.request("GET","/health",headers={"Authorization":auth})
        if conn.getresponse().status == 200:
            break
    except OSError:
        pass
    finally:
        conn.close()
    if now - last_progress >= 360:
        raise SystemExit("模型仍未就绪，连续 6 分钟无磁盘读取进展，请查看 model.log")
    if now - started >= 1800:
        raise SystemExit("模型加载超过 30 分钟，请查看 model.log")
    time.sleep(.5)
PY
}
