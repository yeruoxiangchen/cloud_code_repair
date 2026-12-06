#!/usr/bin/env bash
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
source "$source_dir/local_model.sh"
if [[ ${1:-} == test ]]; then
    shift
    exec python3 -B "$source_dir/acceptance_all.py" "$@"
fi
if [[ $# -lt 1 || $# -gt 3 || ! $1 =~ ^[0-9]+$ ]]; then
    echo '用法：bash run_platform.sh GPU [网页端口] [执行位数]；完整验收使用 bash run_platform.sh test GPU' >&2
    exit 2
fi
gpu=$1
port=${2:-29670}
slots=${3:-2}
bind=${REPAIR_BIND:-127.0.0.1}
data=${REPAIR_DATA_DIR:-$repair_root/platform}
[[ "$slots" =~ ^[1-9][0-9]*$ ]] || { echo '并发数应为正整数' >&2; exit 2; }
mkdir -p "$data/runs"
exec 9>"$data/launcher.lock"
flock -n 9 || { echo '这个工作台的数据目录已在运行' >&2; exit 1; }
gpu_uuid=$(repair_gpu_uuid "$gpu")
run_dir=$(mktemp -d "$data/runs/server-XXXXXXXX")
model_port=$(python3 - "$bind" "$port" "$run_dir" "$gpu" "$slots" <<'PY'
import json, pathlib, secrets, socket, sys
bind, port, folder, gpu, slots = sys.argv[1:]
p = pathlib.Path(folder)
with socket.socket() as web, socket.socket() as model:
    # Match aiohttp's listener so a recently closed connection in TIME_WAIT
    # does not prevent a same-port restart.
    web.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    web.bind((bind, int(port)))
    web.listen(1)
    model.bind(("127.0.0.1", 0))
    model_port = model.getsockname()[1]
(p / "model.key").write_text(secrets.token_urlsafe(32))
(p / "runtime.json").write_text(json.dumps({"gpu":int(gpu),"workers":int(slots),"bind":bind,"port":int(port),"model_port":model_port}))
print(model_port)
PY
)
printf '%s\n' "$run_dir" > "$data/latest-run"
model_pid= web_pid=
runner_pids=()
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
repair_model "$gpu_uuid" "$model_port" "$run_dir/model.key" "$slots" > "$run_dir/model.log" 2>&1 &
model_pid=$!
printf '%s\n' "$model_pid" > "$run_dir/model.pid"
echo "GPU $gpu · $slots 个任务执行位 · $slots 个模型并行槽"
echo "运行日志 $run_dir"
cookie_args=()
if [[ "${REPAIR_HTTPS:-0}" == 1 ]]; then cookie_args+=(--secure-cookie); fi
python3 -B "$source_dir/repair_web.py" --data-dir "$data" serve --bind "$bind" --port "$port" --workers "$slots" \
    --local-runners "$slots" --lease-seconds "${REPAIR_LEASE_SECONDS:-15}" "${cookie_args[@]}" >"$run_dir/web.log" 2>&1 &
web_pid=$!
printf '%s\n' "$web_pid" > "$run_dir/web.pid"
python3 - "$bind" "$port" "$web_pid" <<'PY'
import http.client, pathlib, sys, time
host, port, pid = sys.argv[1:]
for _ in range(60):
    stat=pathlib.Path(f"/proc/{pid}/stat")
    if not stat.exists() or stat.read_text().rsplit(") ",1)[1].startswith("Z"):
        raise SystemExit("工作台启动失败，请查看 web.log")
    conn=http.client.HTTPConnection("127.0.0.1" if host=="0.0.0.0" else host,int(port),timeout=2)
    try:
        conn.request("GET","/api/me")
        if conn.getresponse().status == 401: break
    except OSError: pass
    finally: conn.close()
    time.sleep(.25)
else: raise SystemExit("工作台网页未就绪")
PY
echo "登录页已就绪 http://$bind:$port/ · 账号密码文件 $data/accounts/"
echo '模型正在准备。现在可以登录和提交任务，执行节点就绪后会领取排队任务。'
repair_wait_model "$model_port" "$run_dir/model.key" "$model_pid"
controller_host=$bind
[[ $bind != 0.0.0.0 ]] || controller_host=127.0.0.1
for ((i=1;i<=slots;i++)); do
    python3 -B "$source_dir/repair_runner.py" --controller "http://$controller_host:$port" \
        --binary "$repair_binary" --key-file "$data/runner-keys/local-$i.key" --work-dir "$data/nodes/local-$i" \
        --model-port "$model_port" --model-key-file "$run_dir/model.key" >"$run_dir/runner-$i.log" 2>&1 &
    runner_pids+=("$!")
    printf '%s\n' "$!" > "$run_dir/runner-$i.pid"
done
python3 - "$data" "$slots" "$run_dir" "${runner_pids[@]}" <<'PY'
import pathlib, sqlite3, sys, time
data, slots, directory, *pids=sys.argv[1:]
db=sqlite3.connect(pathlib.Path(data)/"workbench.sqlite3")
since=(pathlib.Path(directory)/"web.pid").stat().st_mtime
for _ in range(100):
    if any(not pathlib.Path("/proc",p,"stat").exists() for p in pids):
        raise SystemExit("Runner 启动失败，请查看 runner 日志")
    ready=db.execute("SELECT count(*) FROM runners WHERE name IN ("+
                     ",".join("?"*int(slots))+") AND last_seen>=?",
                     [*(f"local-{i+1}" for i in range(int(slots))),since]).fetchone()[0]
    if ready==int(slots): break
    time.sleep(.2)
else: raise SystemExit("Runner 登记超时，请查看 runner 日志")
PY
echo "模型和 $slots 个执行位已就绪。"
echo '按 Ctrl+C 停止；任务记录和已交付的补丁保存在数据目录。'
wait -n "$model_pid" "$web_pid"
