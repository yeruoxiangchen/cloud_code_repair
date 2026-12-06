<h1 align="center">云端代码修复 Agent</h1>

<p align="center">一个可自托管的 Python 代码修复工作台。提交源码和故障描述，获得经过测试回放的 Git 补丁。</p>

<p align="center">
  <img src="docs/media/badge-python.png" alt="Python 3.10+" height="23">
  <img src="docs/media/badge-aiohttp.png" alt="aiohttp API" height="23">
  <img src="docs/media/badge-opencode.png" alt="OpenCode 1.19.6" height="23">
  <img src="docs/media/badge-llama.png" alt="llama.cpp GGUF" height="23">
  <img src="docs/media/badge-sqlite.png" alt="SQLite WAL" height="23">
  <img src="docs/media/badge-bubblewrap.png" alt="Bubblewrap Sandbox" height="23">
</p>

## 工作台首页

登录后可查看任务状态、打开历史修复，或点击「新建任务」提交一次修复。

<img src="docs/screenshots/workbench.png" alt="工作台首页展示任务列表、状态和新建任务入口" width="880">

## 主要功能

- **导入源码** 支持指定版本的公开 GitHub 仓库、ZIP 和粘贴 Python 代码，可一并提供故障描述和已有测试。
- **定位与修复** Agent 结合失败堆栈、源码检索和 Python AST 查找相关代码，在独立 Git 工作区生成补丁。
- **独立验收** Runner 在禁网沙箱中复现故障，再在干净副本中应用补丁并回放测试。
- **进度与评审** 网页通过 SSE 展示执行进度，断线后可续读。用户可对修改行提交反馈、比较版本并下载补丁。
- **任务调度** 按账号隔离项目和任务，多个 Runner 可并行领取任务，失联任务在租约到期后重新排队。

网页服务负责账号、任务和版本，SQLite WAL 保存状态。Runner 调用 OpenCode 执行修复，llama.cpp 提供本地模型推理。

## 如何使用

### 提交代码和问题

在「新建修复任务」里选择已有项目，或选「粘贴代码」填入 Python 源码。写清实际行为、预期结果和失败输入，再提交任务。

<img src="docs/screenshots/new-task.png" alt="新建修复任务时粘贴 Python 代码和失败样例" width="660">

### 查看修复结果

打开任务详情查看验收状态和代码差异。需要继续修改时可点选对应代码行填写反馈，也可以采用满意的版本并下载 `.patch` 文件。

<img src="docs/screenshots/repair-result.png" alt="任务详情展示验收结果和红绿代码差异" width="660">

## 部署与运行

### 准备环境

- Linux、Git、ripgrep 和带 `venv` 的 Python 3.10+。
- Bubblewrap（`bwrap`），系统需支持用户与网络命名空间。
- OpenCode 1.19.6、NVIDIA GPU、支持 CUDA 的 `llama-server` 和可用的 GGUF 模型权重。

### 启动服务

把下面的 `/path/to/...` 换成实际的数据目录、程序和模型路径。

```bash
git clone https://github.com/yeruoxiangchen/cloud_code_repair.git
cd cloud_code_repair

export REPAIR_ROOT=/path/to/data/cloud-code-repair
export REPAIR_OPENCODE_BIN=/path/to/opencode
export REPAIR_LLAMA_BIN_DIR=/path/to/llama.cpp/bin
export REPAIR_MODEL_FILE=/path/to/model.gguf

mkdir -p "$REPAIR_ROOT"
python3 -m venv "$REPAIR_ROOT/app-venv"
source "$REPAIR_ROOT/app-venv/bin/activate"
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt
bash setup_testing.sh
bash run_platform.sh 0 29670 1
```

上面的启动参数依次是 GPU 编号、网页端口和执行位数。

### 打开工作台

终端提示执行位就绪后，在浏览器打开 `http://127.0.0.1:29670/`。首次启动会创建 `alice` 和 `bob`，密码文件位于 `$REPAIR_ROOT/platform/accounts/`。

如果部署在远端，在自己的电脑上执行 SSH 转发，再打开同一地址。

```bash
ssh -N -L 29670:127.0.0.1:29670 用户名@服务器地址
```

按 `Ctrl+C` 停止服务。任务、版本和补丁保存在 `REPAIR_ROOT` 下。

### 应用下载的补丁

在与任务快照一致的 Git 工作区中检查并应用补丁。

```bash
git apply --check 文件名.patch
git apply 文件名.patch
```
