#!/usr/bin/env bash
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
if [[ ${1:-} == --multi ]]; then
    shift
    exec bash "$source_dir/run_platform.sh" "$@"
fi

if [[ $# -lt 1 || $# -gt 2 || ! $1 =~ ^[0-9]+$ ]]; then
    echo '用法：bash run_demo.sh [--multi] 物理GPU编号 [网页端口，默认29670]' >&2
    exit 2
fi
gpu_index=$1
web_port=${2:-29670}
source "$source_dir/local_model.sh"
root=$repair_root
mkdir -p "$root/runs"
gpu_uuid=$(repair_gpu_uuid "$gpu_index")
run_dir=$(mktemp -d "$root/runs/demo-XXXXXXXX")
mkdir "$run_dir/workspace"
cp "$source_dir"/example/*.py "$run_dir/workspace/"
git -C "$run_dir/workspace" init -q -b main
git -C "$run_dir/workspace" add -- usage.py test_usage.py
git -C "$run_dir/workspace" -c user.name=demo -c user.email=demo@localhost commit -qm baseline

model_port=$(python3 - "$run_dir" "$web_port" <<'PY'
import json, pathlib, secrets, socket, sys
p = pathlib.Path(sys.argv[1])
with socket.socket() as web, socket.socket() as model:
    web.bind(("127.0.0.1", int(sys.argv[2])))
    model.bind(("127.0.0.1", 0))
    port = model.getsockname()[1]
key = secrets.token_urlsafe(32)
(p / "model.key").write_text(key)
(p / "web.key").write_text(secrets.token_urlsafe(32))
config = {
    "model": "localrepair/qwen", "small_model": "localrepair/qwen", "enabled_providers": ["localrepair"],
    "provider": {"localrepair": {"name": "Local Qwen", "npm": "@ai-sdk/openai-compatible",
        "options": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": key},
        "models": {"qwen": {"name": "Qwen local", "limit": {"context": 16384, "output": 1536}}}}},
    "agent": {"build": {"steps": 8, "temperature": 0.1}},
    "permission": {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow",
                   "edit": "allow", "apply_patch": "allow", "bash": {"*": "deny", "python3 -m unittest*": "allow"}},
    "autoupdate": False, "lsp": False, "formatter": False, "share": "disabled",
}
(p / "opencode.json").write_text(json.dumps(config))
print(port)
PY
)

model_pid= web_pid=
cleanup() {
    for pid in "$web_pid" "$model_pid"; do
        if [[ -n "$pid" ]]; then kill "$pid" 2>/dev/null || true; fi
    done
    wait || true
    git -C "$run_dir/workspace" diff --binary HEAD > "$run_dir/candidate.patch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
repair_model "$gpu_uuid" "$model_port" "$run_dir/model.key" 1 1536 >"$run_dir/model.log" 2>&1 &
model_pid=$!
python3 "$source_dir/serve_workspace.py" --binary "$repair_binary" --workspace "$run_dir/workspace" \
    --state-dir "$run_dir/app-state" --config "$run_dir/opencode.json" --password-file "$run_dir/web.key" \
    --port "$web_port" >"$run_dir/server.log" 2>&1 &
web_pid=$!
echo "运行目录 $run_dir"
python3 - "$run_dir" "$model_port" "$web_port" "$model_pid" "$web_pid" <<'PY'
import base64, http.client, json, pathlib, sys, time
p = pathlib.Path(sys.argv[1])
model_port, web_port, model_pid, web_pid = map(int, sys.argv[2:])
model_auth = "Bearer " + (p / "model.key").read_text()
web_auth = "Basic " + base64.b64encode(("opencode:" + (p / "web.key").read_text()).encode()).decode()
def request(port, method, path, auth, data=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        conn.request(method, path, data, {"Authorization": auth, "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()
for port, path, auth in [(model_port, "/health", model_auth), (web_port, "/provider?directory=%2Fwork", web_auth)]:
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        for kind, pid in [("model", model_pid), ("server", web_pid)]:
            entry = pathlib.Path(f"/proc/{pid}/stat")
            if not entry.exists() or entry.read_text().rsplit(") ", 1)[1].startswith("Z"):
                raise SystemExit(f"{kind} 已退出，日志在 {p}")
        try:
            status, body = request(port, "GET", path, auth)
            if status == 200 and (port == model_port or "localrepair" in json.loads(body)["connected"]):
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise SystemExit(f"服务启动超时，日志在 {p}")
status, body = request(web_port, "POST", "/session?directory=%2Fwork", web_auth,
                       json.dumps({"title": "Repair duplicate receipt accounting"}))
if status != 200:
    raise SystemExit(f"创建会话返回 HTTP {status}")
session = json.loads(body)["id"]
print(f"浏览器地址 http://127.0.0.1:{web_port}/L3dvcms/session/{session}")
print(f"用户名 opencode，密码文件 {p / 'web.key'}")
PY
echo 'Ctrl+C 停止模型和网页，并导出 candidate.patch'
wait -n "$model_pid" "$web_pid"
