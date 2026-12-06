<h1 align="center">云端代码修复 Agent</h1>

<p align="center">提交 Python 代码和故障描述，获得可下载的 Git 补丁与回归测试结果。</p>

<p align="center">
  <a href="https://yeruoxiangchen.github.io/cloud_code_repair/"><strong>网页首页</strong></a>
  · <a href="#实际演示">实际演示</a>
  · <a href="#如何使用">快速开始</a>
  · <a href="#架构与验证">架构</a>
</p>

<p align="center">
  <img src="docs/media/badge-python.png" alt="Python 3.10+" height="23">
  <img src="docs/media/badge-aiohttp.png" alt="aiohttp API" height="23">
  <img src="docs/media/badge-opencode.png" alt="OpenCode 1.19.6" height="23">
  <img src="docs/media/badge-llama.png" alt="llama.cpp GGUF" height="23">
  <img src="docs/media/badge-sqlite.png" alt="SQLite WAL" height="23">
  <img src="docs/media/badge-bubblewrap.png" alt="Bubblewrap Sandbox" height="23">
</p>

## 实际演示

**Hot 100 · 无重复字符的最长子串**

### 输入题目、代码和测试

在工作台新建任务，选择「粘贴代码」。将原题解填入「Python 代码」，将下面这段话填入「问题描述」，再添加原有测试并提交。

> 求无重复字符的最长子串长度。输入 `abba` 应返回 `2`，当前代码却返回 `3`。请修复算法，保留 `O(n)` 时间复杂度，并运行原有测试。

[查看提交的原始代码](docs/examples/hot100/solution.py.txt) · [查看提交的 6 个测试用例](docs/examples/hot100/test_solution.py.txt)

### 输出补丁和回归结果

Runner 先运行测试复现故障。Agent 找到滑动窗口左边界回退的问题，改动 `solution.py` 中的一行。随后 Runner 在干净的禁网副本中应用补丁，回放同一组测试。

```diff
- left = last_seen[char] + 1
+ left = max(left, last_seen[char] + 1)
```

| 检查项 | 修复前 | 修复后 |
| --- | --- | --- |
| `abba` 的返回值 | `3` | **`2`** |
| 原有测试通过数 | 4 / 6 | **6 / 6** |

任务页可查看代码差异和测试日志，并下载可用 `git apply` 应用的补丁。示例补丁另外与暴力解逐一对照了 1,093 个短字符串，结果全部一致。

[查看实际补丁](docs/examples/hot100/repair.patch) · [打开图文演示](https://yeruoxiangchen.github.io/cloud_code_repair/#demo)

<details>
<summary>查看工作台截图与版本评审</summary>

[查看本次修复的工作台截图](docs/preview.jpg)

在超时参数修订案例中，V1 保留显式零值，用户点选差异行追加要求后，V2 增加负值校验并回放父版的冻结用例。 [查看版本对比截图](docs/media/workbench-review.png)

</details>

## 功能

| 从提交到交付 | 工作台提供的能力 |
| --- | --- |
| 导入与提交 | 从指定版本的公开 GitHub 仓库、ZIP 或粘贴的 Python 代码创建源码快照，附上故障描述和测试 |
| 定位与修复 | 用失败栈、BM25 与 Python AST 定位实现和调用关系。大型仓库读取分页，同一版本的重复源码在送入模型前去重 |
| 独立验收 | 冻结能复现故障且有需求依据的用例，在禁网沙箱回放 pytest 或 unittest。覆盖率和变异测试结果可用于补测 |
| 审阅与交付 | 逐行反馈、版本对比、父版回归和 Git 补丁下载。执行进度沿 SSE 推送，断线后按事件序号续读 |
| 多用户运行 | 账号隔离，各 Runner 领取任务并上报心跳。租约到期的任务可由其他执行位接手 |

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

1. 登录并新建任务，按[上面的演示](#实际演示)粘贴原始代码和测试，或导入自己的 Python 项目并描述故障。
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
| [repair_web.py](repair_web.py) · [workbench/](workbench/) | 账号、任务、事件流与版本评审 |
| [repair_runner.py](repair_runner.py) · [repair_engine.py](repair_engine.py) | 工作区、模型调用、预算和修复工具 |
| [repair_context.py](repair_context.py) · [repair_symbols.py](repair_symbols.py) | 源码上下文与 Python 调用关系 |
| [repair_snapshot.py](repair_snapshot.py) · [repair_quality.py](repair_quality.py) | 源码快照、测试回放与覆盖率反馈 |

设置好 OpenCode 和测试依赖后，可用 CPU 跑工作台回归。OpenCode 集成用例会接入本地测试模型接口，检查工具调用与独立回放。

```bash
source ./local_model.sh
python3 -B -m unittest test_context test_localize test_project_tests \
  test_quality test_runner_platform test_selftest
```

默认按源码量选择原生读取或分页。需要同时查看 Python 定义、调用方或实现及相关测试时，可设 `REPAIR_READ_POLICY=related`。离线仓库评测入口为 [evaluate_swt.py](evaluate_swt.py)，使用相应的容器与数据集。

复现测试参考 Agentless，覆盖率与变异测试分别使用 coverage.py 和 mutmut。 [第三方说明](THIRD_PARTY_NOTICES.md)
