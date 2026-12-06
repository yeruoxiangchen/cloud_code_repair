# 云端代码修复 Agent

一个可自托管的 Python 代码修复工作台。开发者在浏览器导入仓库并描述故障，远端 Runner 在独立 Git 工作区中运行 OpenCode，交回可评审、可下载的补丁和回归测试结果。

**网页首页** · [打开项目主页与图文演示](https://yeruoxiangchen.github.io/cloud_code_repair/)

**工作台首页** · 启动后在部署机打开 `http://127.0.0.1:29670/`，远端部署可以通过 SSH 转发到自己的浏览器。

## 操作演示

以 Hot 100「无重复字符的最长子串」为例，错误实现遇到 `abba` 时返回 `3`，预期为 `2`。在工作台粘贴代码并提交这个失败输入，Agent 将滑动窗口左边界改为只向前移动。回归测试全部 6 项通过，下载的补丁另与暴力解逐一对照了 1,093 个短字符串。

[![工作台中的算法修复差异和验收状态](docs/preview.jpg)](https://yeruoxiangchen.github.io/cloud_code_repair/#demo)

逐行评审也能发起下一轮修订。超时参数示例中，V1 保留显式的零值，V2 在此前提下加入负值校验。两版补丁和各自的回归结果可以并排查看。

[查看版本修订截图](docs/version-review.png)

## 功能

| 环节 | 功能 |
| --- | --- |
| 提交 | 导入指定版本的公开 GitHub 仓库、上传 ZIP 或粘贴 Python 代码，附上故障描述与测试用例 |
| 定位与修复 | 结合失败栈、BM25 和 Python AST 查找源码和调用关系。读取长文件时分页，重复源码在送入模型前去重 |
| 自动测试 | 生成最小复现用例，核对断言依据并确认修复前会失败。根据覆盖率和变异测试反馈补充边界用例 |
| 回归与版本 | 在干净的禁网沙箱内回放 pytest 或 unittest。支持逐行提意见、继承父版测试、比较版本和下载 Git 补丁 |
| 调度与追踪 | 账号独立，按任务负载分配执行位，通过租约和心跳接手失联任务。工具调用和测试进度用 SSE 推送，断线后按事件编号续读 |

核心组件是 Python / aiohttp、SQLite WAL、原生 JavaScript、OpenCode、llama.cpp 与 Bubblewrap。网页服务维护账号、任务和版本，Runner 负责执行，模型服务负责推理。

## 如何使用

### 准备运行环境

- Linux 服务器，安装 Git、Bubblewrap（`bwrap`）、ripgrep 和 Python 3.10 或以上版本。Bubblewrap 需要可创建用户与网络命名空间。
- 可用的 NVIDIA GPU 和支持 CUDA 的 `llama-server`。示例模型是 Qwen3.6-27B 的 Q4_K_M GGUF。
- 安装 OpenCode 1.19.6。下载后将可执行文件路径填入下面的配置。 [OpenCode 发行版](https://github.com/anomalyco/opencode/releases/tag/v1.19.6) · [llama.cpp](https://github.com/ggml-org/llama.cpp)

### 克隆并启动

先将三个 `/path/to/...` 替换成实际的程序和模型位置。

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

启动参数依次是 GPU 编号、网页端口和同时执行的任务数。首次启动的账号为 `alice` 和 `bob`，密码分别在 `$REPAIR_ROOT/platform/accounts/alice.password` 和 `bob.password`。终端显示执行位就绪后可以开始修复。

本机直接访问 [工作台](http://127.0.0.1:29670/)。如果服务在远端，先在自己的电脑建立转发，再打开上述地址。

```bash
ssh -N -L 29670:127.0.0.1:29670 用户名@服务器
```

### 提交一次修复

1. 登录后新建任务，选择内置的重复回执示例，或导入自己的项目并填写实际输出和期望行为。
2. 在任务详情查看工具调用、测试结果和差异。原有测试保护、最小复现与干净副本回放由 Runner 执行。
3. 点选差异的一行可提交反馈，Agent 从选中的版本继续修订。确认后采用目标版本并下载 `.patch` 文件。
4. 在与任务快照相同的本地 Git 版本中，用 `git apply --check 文件名.patch` 检查补丁，再用 `git apply 文件名.patch` 应用。

通过 Ctrl+C 停止服务，任务、版本、补丁和日志保存在 `REPAIR_ROOT` 指定的位置。遇到 Linux Unix socket 路径过长时，可将 `REPAIR_ROOT` 设成较短的数据目录。

## 开发检查

设置好上述程序和测试依赖后，可在 CPU 上运行工作台回归。OpenCode 集成用例使用本地测试模型接口检查工具调用和独立回放。

```bash
source ./local_model.sh
python3 -B -m unittest test_context test_localize test_project_tests \
  test_quality test_runner_platform test_selftest
```

可通过 `REPAIR_READ_POLICY=related` 启用按 Python 符号同时查看定义、调用方或实现以及相关测试的工具。默认按源码量选择原生读取或分页读取。大型仓库的离线评测脚本位于 `evaluate_swt.py`，运行依赖对应的容器和数据集。

复现测试参考 Agentless，覆盖率与变异测试分别使用 coverage.py 和 mutmut。 [第三方说明](THIRD_PARTY_NOTICES.md)
