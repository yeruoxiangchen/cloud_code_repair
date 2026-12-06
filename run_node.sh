#!/usr/bin/env bash
set -euo pipefail
umask 077
if [[ $# -lt 3 || ! $1 =~ ^[0-9]+$ ]]; then
    echo '用法：bash run_node.sh 物理GPU编号 网页服务地址 Runner凭据文件 [更多凭据文件...]' >&2
    exit 2
fi
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
source "$source_dir/local_model.sh"
gpu=$1
controller=$2
shift 2
keys=("$@")
slots=${#keys[@]}
node_dir=${REPAIR_NODE_DIR:-$repair_root/nodes/gpu-$gpu}
mkdir -p "$node_dir/runs"
exec 9>"$node_dir/node.lock"
flock -n 9 || { echo '本节点目录已在使用' >&2; exit 1; }
gpu_uuid=$(repair_gpu_uuid "$gpu")
run_dir=$(mktemp -d "$node_dir/runs/node-XXXXXXXX")
model_port=$(python3 - "$controller" "$run_dir" "${keys[@]}" <<'PY'
import json, pathlib, secrets, socket, sys
from urllib.parse import urlsplit
from urllib.request import Request, ProxyHandler, HTTPRedirectHandler, build_opener
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
controller, folder, *keys = sys.argv[1:]
url=urlsplit(controller)
if url.scheme not in ("http","https") or not url.hostname or url.username or url.query or url.fragment:
    raise SystemExit("Controller 地址无效")
opener=build_opener(ProxyHandler({}), NoRedirect())
names=[]
for key in keys:
    req=Request(controller.rstrip("/")+"/runner/me",headers={"Authorization":"Bearer "+pathlib.Path(key).read_text().strip()})
    with opener.open(req,timeout=8) as res: names.append(json.load(res)["runner"])
if len(set(names))!=len(names):
    raise SystemExit("每个执行位需要独立的 Runner 身份")
with socket.socket() as sock:
    sock.bind(("127.0.0.1",0))
    port=sock.getsockname()[1]
p=pathlib.Path(folder)
(p/"model.key").write_text(secrets.token_urlsafe(32))
(p/"runtime.json").write_text(json.dumps({"controller":controller,"model_port":port,"runners":names}))
print(port)
PY
)
printf '%s\n' "$run_dir" >"$node_dir/latest-run"
cleanup() {
    local pid
    while read -r pid; do
        [[ -z "$pid" ]] || kill "$pid" 2>/dev/null || true
    done < <(jobs -pr)
    wait || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
repair_model "$gpu_uuid" "$model_port" "$run_dir/model.key" "$slots" >"$run_dir/model.log" 2>&1 &
model_pid=$!
printf '%s\n' "$model_pid" >"$run_dir/model.pid"
repair_wait_model "$model_port" "$run_dir/model.key" "$model_pid"
children=("$model_pid")
for ((i=0;i<slots;i++)); do
    slot=$((i+1))
    python3 -B "$source_dir/repair_runner.py" --controller "$controller" --key-file "${keys[i]}" \
       --work-dir "$node_dir/slot-$slot" --model-port "$model_port" --model-key-file "$run_dir/model.key" \
       --binary "$repair_binary" >"$run_dir/runner-$slot.log" 2>&1 &
    children+=("$!")
    printf '%s\n' "$!" >"$run_dir/runner-$slot.pid"
done
echo "节点已启动 · GPU $gpu · $slots 个执行位 · $run_dir"
while (( ${#children[@]} > 1 )); do
    status=0
    wait -n -p exited "${children[@]}" || status=$?
    [[ -n ${exited:-} ]] || exit 1
    if [[ $exited == "$model_pid" ]]; then exit "$status"; fi
    live=()
    for pid in "${children[@]}"; do
        [[ $pid == "$exited" ]] || live+=("$pid")
    done
    children=("${live[@]}")
done
exit "${status:-0}"
