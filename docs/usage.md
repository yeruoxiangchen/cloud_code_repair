# 自托管与架构

## 如何使用

### 自托管工作台

准备一台 Linux 服务器，安装 Git、ripgrep、Python 3.10+ 和支持用户与网络命名空间的 Bubblewrap。模型推理需要 NVIDIA GPU、支持 CUDA 的 `llama-server` 和 GGUF 权重。示例使用 Qwen3.6-27B Q4_K_M。 [OpenCode 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6) · [llama.cpp](https://github.com/ggml-org/llama.cpp)

将下方三个 `/path/to/...` 替换成自己的程序和模型路径。

```bash
git clone https://github.com/yeruoxiangchen/cloud_code_repair.git
cd cloud_code_repair

export REPAIR_ROOT="$HOME/.local/share/cloud-code-repair"
export REPAIR_OPENCODE_BIN=/path/to/opencode
export REPAIR_LLAMA_BIN_DIR=/path/to/llama.cpp/bin
export REPAIR_MODEL_FILE=/path/to/Qwen3.6-27B-Q4_K_M.gguf

python3 -m venv "$REPAIR_ROOT/app-venv"
source "$REPAIR_ROOT/app-venv/bin/activate"
python3 -m pip install -r requirements.txt
bash setup_testing.sh
bash run_platform.sh 0 29670 1
```

启动参数依次为 GPU 编号、网页端口和执行位数。第一次启动会创建 `alice` 和 `bob`，密码位于 `$REPAIR_ROOT/platform/accounts/`。终端显示执行位就绪后，可访问 [工作台首页](http://127.0.0.1:29670/) 提交任务。远端部署可在自己的电脑上建立 SSH 转发。

```bash
ssh -N -L 29670:127.0.0.1:29670 用户名@服务器
```

### 提交第一次修复

1. 登录并新建任务，粘贴 Python 代码和测试，或导入自己的 Python 项目并描述故障。
2. 在任务详情对照修复前后的测试和补丁。需要继续改动时，可点选差异行提交反馈。
3. 采用目标版本并下载 `.patch`。在与提交快照相同的 Git 版本运行 `git apply --check 文件名.patch`，再应用补丁。

按 Ctrl+C 停止服务。任务、补丁和运行记录保存在 `REPAIR_ROOT`。遇到 Linux Unix socket 路径过长时，可将它设为较短的数据目录。

## 架构与验证

```mermaid
flowchart LR
  W["浏览器工作台"] -->|"HTTP 提交与评审"| C["Controller · aiohttp"]
  C -->|"SSE 进度与结果"| W
  C --> D[("SQLite WAL")]
  R["Runner"] -->|"领取、心跳与回执"| C
  R --> O["独立 Git 工作区 · OpenCode"]
  O --> M["llama.cpp · 本地推理"]
  R --> T["Bubblewrap · 独立回放"]
```

| 入口 | 职责 |
| --- | --- |
| [repair_web.py](../repair_web.py) · [workbench/](../workbench/) | 账号、任务、事件流与版本评审 |
| [repair_runner.py](../repair_runner.py) · [repair_engine.py](../repair_engine.py) | 工作区、模型调用、预算和修复工具 |
| [repair_context.py](../repair_context.py) · [repair_symbols.py](../repair_symbols.py) | 源码上下文与 Python 调用关系 |
| [repair_snapshot.py](../repair_snapshot.py) · [repair_quality.py](../repair_quality.py) | 源码快照、测试回放与覆盖率反馈 |

设置好 OpenCode 和测试依赖后，可用 CPU 跑工作台回归。OpenCode 集成用例会接入本地测试模型接口，检查工具调用与独立回放。

```bash
source ./local_model.sh
python3 -B -m unittest test_context test_localize test_project_tests \
  test_quality test_runner_platform test_selftest
```

默认按源码量选择原生读取或分页。需要同时查看 Python 定义、调用方或实现及相关测试时，可设 `REPAIR_READ_POLICY=related`。离线仓库评测入口为 [evaluate_swt.py](../evaluate_swt.py)，使用相应的容器与数据集。

复现测试参考 Agentless，覆盖率与变异测试分别使用 coverage.py 和 mutmut。 [第三方说明](../THIRD_PARTY_NOTICES.md)
