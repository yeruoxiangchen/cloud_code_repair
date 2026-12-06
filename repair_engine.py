"""Runner-side OpenCode execution, sandboxed model forwarding and independent replay."""

import asyncio
from functools import partial
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import aiohttp
from aiohttp import web

from repair_context import (CONTEXT_POLICIES, READ_POLICIES, SOURCE_BUDGET, compact_observations,
                            evidence_sections, filter_source_observations, pack)
from repair_snapshot import (collect_patch, git, init_workspace, project_framework, project_tests,
                             run_suite, separate_unittest_directory, stop_child, verify, workspace_io)
from repair_localize import locate
from repair_revision import prepare_parent_checks, review_location
from repair_selftest import COMMAND, generate_reproduction, source_context
from repair_symbols import SymbolCache, SymbolIndex
from repair_test_review import contract_sources, read_review, review_prompt
from repair_quality import (QualityBudgetExhausted, assess, check_manifest, strengthen,
                            targets_for_patch, verify_strengthened)

HERE = Path(__file__).resolve().parent


def local_config(token, *, test_tool=False, read_policy="legacy"):
    config = {
        "model": "localrepair/qwen",
        "small_model": "localrepair/qwen",
        "enabled_providers": ["localrepair"],
        "provider": {
            "localrepair": {
                "name": "Local Qwen",
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": "http://127.0.0.1:9412/v1", "apiKey": token},
                "models": {"qwen": {"name": "Qwen local", "limit": {"context": 16384, "output": 2048}}},
            }
        },
        "agent": {"build": {"steps": 12, "temperature": 0.1}},
        "permission": {
            "*": "deny",
            "read": "allow",
            "glob": "allow",
            "grep": "allow",
            "list": "allow",
            "edit": "allow",
            "apply_patch": "allow",
            "external_directory": {"*": "deny", "/checks": "allow", "/checks/**": "allow"},
            "bash": {"*": "deny", "python3 -m unittest*": "allow"},
        },
        "autoupdate": False,
        "lsp": False,
        "formatter": False,
        "share": "disabled",
    }
    if test_tool or read_policy != "legacy":
        config["plugin"] = ["file:///tools/repair_tools.mjs"]
    if test_tool:
        config["permission"]["run_tests"] = "allow"
    if read_policy == "related":
        config["permission"]["inspect_code"] = "allow"
    return config


class ModelBudgetExceeded(QualityBudgetExhausted):
    pass


class Engine:
    def __init__(self, socket_root, binary, model_port, model_key, max_model_calls=12, *,
                 context_policy=None, read_policy=None):
        self.socket_root, self.binary = socket_root, binary
        self.model_port, self.model_key = model_port, model_key
        self.tokens = {}
        self.test_workspaces = {}
        self.contexts = {}
        self.inspections = {}
        self.client = None
        self.max_model_calls = max_model_calls
        self.context_policy = context_policy or os.environ.get("REPAIR_CONTEXT_POLICY", "full")
        if self.context_policy not in CONTEXT_POLICIES:
            raise ValueError(f"未知的上下文策略 {self.context_policy}")
        self.read_policy = read_policy or os.environ.get("REPAIR_READ_POLICY", "auto")
        if self.read_policy not in READ_POLICIES:
            raise ValueError(f"未知的源码读取策略 {self.read_policy}")
        self.symbols = SymbolCache()

    def begin_call(self, usage, publish):
        if usage["model_calls"] >= self.max_model_calls:
            usage["budget_exhausted"] = True
            raise ModelBudgetExceeded(f"已达到每任务 {self.max_model_calls} 次模型调用上限")
        usage["model_calls"] += 1
        call = uuid4().hex
        publish("model_start", call)
        return call

    @staticmethod
    def record_usage(usage, data):
        for key in ("prompt_tokens", "completion_tokens"):
            value = (data.get("usage") or {}).get(key)
            if isinstance(value, int) and value >= 0:
                usage[key] += value

    async def complete_test(self, prompt, usage, publish):
        call = self.begin_call(usage, publish)
        started = time.monotonic()
        try:
            async with self.client.post(
                f"http://127.0.0.1:{self.model_port}/v1/chat/completions",
                json={"model": "qwen", "messages": [{"role": "user", "content": prompt}],
                      "temperature": 0.1, "max_tokens": 2048, "seed": 42},
                headers={"Authorization": "Bearer " + self.model_key},
            ) as res:
                res.raise_for_status()
                data = await res.json()
                self.record_usage(usage, data)
                return data["choices"][0]["message"]["content"] or ""
        finally:
            usage["model_seconds"] += time.monotonic() - started
            publish("model_end", call)

    async def start(self):
        self.client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=240), trust_env=False)
        bridge = web.Application(client_max_size=8 * 1024**2)
        bridge.router.add_post("/v1/chat/completions", self.forward_model)
        bridge.router.add_post("/internal/run-tests", self.run_project_tests)
        bridge.router.add_post("/internal/inspect-code", self.inspect_code)
        self.bridge = web.AppRunner(bridge, access_log=None, handler_cancellation=True)
        await self.bridge.setup()
        self.model_socket = self.socket_root / "model.sock"
        await web.UnixSite(self.bridge, str(self.model_socket)).start()

    async def close(self):
        await self.bridge.cleanup()
        await self.client.close()

    async def run_project_tests(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in self.test_workspaces:
            raise web.HTTPUnauthorized()
        body = await request.json()
        if not isinstance(body, dict) or body.keys() - {"selector"}:
            raise web.HTTPBadRequest(text="仅接受测试用例标识 selector")
        workspace, framework, separate = self.test_workspaces[token]
        async with self.tokens[token][1]:
            if token not in self.test_workspaces:
                raise web.HTTPUnauthorized()
            try:
                result = await project_tests(workspace, separate, framework=framework,
                                             selector=body.get("selector", ""))
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc)) from exc
        return web.json_response({**result, "log": result["log"][-3500:]})

    def source_read_policy(self, job):
        if self.read_policy != "auto":
            return self.read_policy
        if (index := job.get("_symbol_index")) is not None:
            sources = index.sources.values()
            # A checkout that already fits a source page needs no extra instructions or tool schema.
            if (sum(text.count("\n") + bool(text and not text.endswith("\n")) for text in sources) <= 100
                    and sum(len(text.encode()) for text in sources) <= 12_000):
                return "legacy"
        return "bounded"

    async def attach_context(self, token, job, workspace, policy):
        if "context_report" in job:
            job["context_report"]["read_policy"] = policy
            if self.context_policy == "full" or policy != "legacy":
                self.contexts[token] = job["context_report"]
        if policy == "related":
            self.inspections[token] = job.get("_symbol_index") or await workspace_io(
                SymbolIndex, workspace, self.symbols, job.get("id", ""))

    def detach_context(self, token):
        self.inspections.pop(token, None)
        self.contexts.pop(token, None)

    async def inspect_code(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        entry = self.tokens.get(token)
        if not entry or token not in self.inspections:
            raise web.HTTPUnauthorized()
        try:
            body = await request.json()
        except ValueError as exc:
            raise web.HTTPBadRequest(text="Expected a JSON object with a target.") from exc
        if not isinstance(body, dict) or body.keys() != {"target"}:
            raise web.HTTPBadRequest(text="Expected a JSON object with a target.")
        async with entry[1]:
            index = self.inspections.get(token)
            if index is None:
                raise web.HTTPUnauthorized()
            try:
                result = await workspace_io(index.inspect, body["target"])
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc)) from exc
        return web.json_response(result)

    async def forward_model(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        entry = self.tokens.get(token)
        if not entry:
            raise web.HTTPUnauthorized()
        body = await request.json()
        if not isinstance(body, dict) or body.get("model") != "qwen":
            raise web.HTTPBadRequest()
        # This worker accepts text repair tasks. In particular, a sandbox can never
        # ask the host model server to open a file URL or choose another task's slot.
        messages = body.get("messages")
        if not isinstance(messages, list):
            raise web.HTTPBadRequest()
        for msg in messages:
            if not isinstance(msg, dict):
                raise web.HTTPBadRequest()
            content = msg.get("content")
            if isinstance(content, list):
                if not all(
                    isinstance(part, dict)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                    for part in content
                ):
                    raise web.HTTPBadRequest()
            elif content is not None and not isinstance(content, str):
                raise web.HTTPBadRequest()
        allowed = (
            "model",
            "messages",
            "tools",
            "tool_choice",
            "temperature",
            "top_p",
            "stop",
            "stream",
            "stream_options",
            "parallel_tool_calls",
            "seed",
            "presence_penalty",
            "frequency_penalty",
        )
        payload = {k: body[k] for k in allowed if k in body}
        budget = body.get("max_completion_tokens", body.get("max_tokens", 2048))
        payload["max_tokens"] = min(budget, 2048) if isinstance(budget, int) and budget > 0 else 2048
        publish, gate, usage = entry
        async with gate:
            if token not in self.tokens:
                raise web.HTTPUnauthorized()
            try:
                call = self.begin_call(usage, publish)
            except ModelBudgetExceeded as exc:
                return web.json_response({"error": {"message": str(exc), "type": "model_budget_exceeded"}}, status=400)
            if token in self.contexts:
                savings = {}
                if self.context_policy == "full":
                    payload["messages"], savings = compact_observations(messages)
                if self.contexts[token]["read_policy"] != "legacy":
                    payload["messages"], overlap = filter_source_observations(payload["messages"], messages)
                    savings.update(overlap)
                self.contexts[token]["observations"].append(savings)
            return await self.stream_model(publish, request, payload, usage, call)

    async def stream_model(self, publish, request, body, usage, call):
        started, response_bytes = time.monotonic(), bytearray()
        if body.get("stream"):
            body["stream_options"] = {"include_usage": True}
        try:
            async with self.client.post(
                f"http://127.0.0.1:{self.model_port}/v1/chat/completions",
                json=body,
                headers={"Authorization": "Bearer " + self.model_key},
            ) as response:
                out = web.StreamResponse(
                    status=response.status,
                    headers={"Content-Type": response.headers.get("Content-Type", "application/json")},
                )
                await out.prepare(request)
                async for chunk in response.content.iter_any():
                    if len(response_bytes) < 1024**2:
                        response_bytes.extend(chunk)
                    await out.write(chunk)
                await out.write_eof()
                return out
        finally:
            try:
                raw = response_bytes.decode()
                if body.get("stream"):
                    for line in raw.splitlines():
                        if line.startswith("data: ") and line[6:] != "[DONE]":
                            self.record_usage(usage, json.loads(line[6:]))
                elif raw:
                    self.record_usage(usage, json.loads(raw))
            except (ValueError, UnicodeError):
                pass
            usage["model_seconds"] += time.monotonic() - started
            publish("model_end", call)

    async def count_tokens(self, text):
        try:
            async with self.client.post(
                f"http://127.0.0.1:{self.model_port}/tokenize",
                json={"content": text, "add_special": False},
                headers={"Authorization": "Bearer " + self.model_key},
                timeout=aiohttp.ClientTimeout(total=2),
            ) as response:
                response.raise_for_status()
                tokens = (await response.json()).get("tokens")
        except aiohttp.ClientError as exc:
            raise ValueError("当前模型服务没有返回可用的 tokenizer 结果") from exc
        if not isinstance(tokens, list):
            raise ValueError("当前模型服务没有返回 token 列表")
        return len(tokens)

    async def source_evidence(self, index, job, stage, *, failure="", revision="", anchor=None):
        locations = await workspace_io(index.rank, job["issue"], anchor or job.get("feedback"), failure)
        sections = evidence_sections(index, locations, stage, revision=revision, failure=failure)
        if stage == "reproduction" and not locations:
            excerpt = await workspace_io(source_context, index.workspace, 12000)
            sections.extend("--- " + part[:1800] for part in excerpt.split("\n--- ") if part)
        text, metrics = await pack(sections, self.count_tokens if self.client is not None else None,
                                   SOURCE_BUDGET[stage])
        metrics.update(candidates=[location.label() for location in locations],
                       indexed_files=len(index.sources), reused_files=index.cache_hits)
        return text, metrics

    async def run(self, job, blob, parent_patch, folder, publish):
        folder.mkdir(mode=0o700, parents=True)
        workspace = folder / "workspace"
        await workspace_io(init_workspace, blob, workspace)
        job = {**job, "project_framework": await workspace_io(project_framework, workspace),
               "separate_unittest_directory": separate_unittest_directory(workspace)}
        tree = (await workspace_io(git, workspace, "rev-parse", "HEAD^{tree}")).decode().strip()
        if parent_patch:

            def apply_parent():
                git(workspace, "apply", "--binary", "-", data=parent_patch)

            await workspace_io(apply_parent)
            publish("agent", "已载入所选版本的补丁及行级反馈")
        context = None
        index = previous = None
        revision, anchor = "", None
        scope = job.get("context_scope", job.get("id", ""))
        revision_context = bool(parent_patch) and self.context_policy in {"review", "full"}
        report = {"policy": self.context_policy, "stages": {}, "observations": []}
        job["context_report"] = report
        if self.context_policy == "baseline":
            locations = await workspace_io(locate, workspace, job["issue"], job.get("feedback"))
            if locations:
                hints = "\n".join(location.label() for location in locations)
                context = "\n\n".join(f"{location.label()}\n{location.snippet}" for location in locations)[:28000]
                job["location_hints"] = hints
                publish("agent", "源码定位候选（起始版本）\n" + hints)
            else:
                publish("agent", "问题描述未命中源码线索，使用源码摘录和仓库搜索")
        else:
            if revision_context:
                job["revision_context"] = True
                previous = await workspace_io(prepare_parent_checks, folder, job.get("parent_evidence"))
                anchor, revision = review_location(parent_patch, job.get("feedback"))
                if previous:
                    earlier = job["parent_evidence"]
                    summary = [f"Parent V{earlier['version']} test result: {earlier.get('after', {})}."]
                    summary.extend(f"Preserved user review V{item['version']}: {item['comment'][:320]}"
                                   for item in reversed(earlier["reviews"][:3]))
                    revision = "\n".join((*summary, revision))
                    job["previous"] = previous
            index = await workspace_io(SymbolIndex, workspace, self.symbols, scope)
            job["_symbol_index"] = index
            if job.get("self_test"):
                context, report["stages"]["reproduction"] = await self.source_evidence(
                    index, job, "reproduction", revision=revision, anchor=anchor)
        usage = {"model_calls": 0, "model_call_limit": self.max_model_calls,
                 "prompt_tokens": 0, "completion_tokens": 0, "model_seconds": 0.0}
        selftest = {"status": "disabled"}
        if job.get("self_test"):
            if context is None:
                context = await workspace_io(source_context, workspace)
            async def complete(prompt):
                return await self.complete_test(prompt, usage, publish)

            async def review(code):
                sources = await workspace_io(contract_sources, job, workspace, code)
                verdict = read_review(await complete(review_prompt(code, sources)), code, sources)
                publish("verify", "复现断言依据已审查 · " + (
                    "有可引用的依据" if verdict["verdict"] == "supported" else verdict["reason"][:280]))
                return verdict

            selftest = await generate_reproduction(job, workspace, folder / "selftest", complete, publish,
                                                  context=context,
                                                  review=review if self.context_policy == "full" else None)
            rejected = [attempt["contract_review"]["reason"][:450] for attempt in selftest.get("attempts", [])
                        if attempt.get("contract_review", {}).get("verdict") == "hold"]
            if rejected:
                job["reproduction_feedback"] = "Unconfirmed test assumptions:\n" + "\n".join(rejected)
        reproduction = selftest if selftest["status"] == "reproduced" else None
        if index is not None:
            failure = reproduction["baseline"]["log"] if reproduction else ""
            job["source_evidence"], metrics = await self.source_evidence(
                index, job, "repair", failure=failure, revision=revision, anchor=anchor)
            report["stages"]["repair"] = metrics
            if metrics["candidates"]:
                publish("agent", "源码定位候选（当前版本）\n" + "\n".join(metrics["candidates"]))
        answer = await self.execute_agent(job, workspace, folder, publish, usage, reproduction)
        patch = await workspace_io(collect_patch, workspace)
        publish("verify", "正在干净副本中回放补丁")
        try:
            result = await verify(blob, patch, folder, job["demo"], reproduction, parent_patch,
                                  previous=previous, require_parent_failure=revision_context)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result = {"passed": False, "note": f"补丁独立回放未完成 · {str(exc)[:150]}"}
        quality = {"status": "disabled"}
        if reproduction and result["passed"] and job.get("test_quality", True):
            checks = Path(reproduction["directory"])
            quality_runner = partial(run_suite, framework=job["project_framework"])
            try:
                quality = await strengthen(job, workspace, checks, folder / "test-quality", complete, publish,
                                           runner=quality_runner)
                if quality["status"] == "repair_required":
                    publish("verify", "补充用例发现新的失败 · 已冻结用例，交给修复 Agent 继续处理")
                    reproduction["command"] = "python3 -m unittest discover -s /checks -p 'test*.py' -v"
                    repair_job = {**job, "quality_feedback": quality.pop("repair_feedback")}
                    if index is not None:
                        current = await workspace_io(SymbolIndex, workspace, self.symbols, scope)
                        repair_job["_symbol_index"] = current
                        repair_job["source_evidence"], report["stages"]["test_feedback"] = (
                            await self.source_evidence(current, repair_job, "repair",
                                                       failure=quality["failure"]["log"]))
                    previous_patch = patch
                    answer += "\n" + await self.execute_agent(repair_job, workspace, folder / "quality-repair",
                                                               publish, usage, reproduction)
                    patch = await workspace_io(collect_patch, workspace)
                    result = await verify(blob, patch, folder, job["demo"], reproduction, parent_patch,
                                          previous=previous, require_parent_failure=revision_context)
                    final_measurement, _ = await assess(workspace, checks, folder / "test-quality/repaired",
                                                        await workspace_io(targets_for_patch, workspace),
                                                        runner=quality_runner)
                    quality.update(status="repaired" if final_measurement["status"] == "measured" else "test_failure",
                                   after=final_measurement, source_changed=patch != previous_patch,
                                   scores_comparable=patch == previous_patch)
                manifest = check_manifest(checks)
                final_checks = await verify_strengthened(blob, patch, checks, manifest, folder, runner=quality_runner)
                quality["frozen_manifest"] = manifest
                quality["independent_replay"] = final_checks
                if quality["status"] == "test_failure" or not final_checks["passed"]:
                    result.update(passed=False, note="增强测试的独立回放未通过，需复核")
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, TimeoutError) as exc:
                quality.update(status="error", error=str(exc)[:400])
                result.update(passed=False, note="自测试增强未完成，已保存补丁与执行记录")
            (folder / "test-quality.json").write_text(json.dumps(quality, ensure_ascii=False, indent=2))
        if parent_patch and patch == parent_patch:
            result.update(passed=False, note="本版与上一版补丁相同，反馈需复核")
        elif parent_patch and result["passed"]:
            result["note"] = "修订后的回归测试已通过，可查看差异并确认反馈"
        result["input_tree"] = tree
        # Host paths are runner-private; retain portable test/code/log metadata in the API.
        result["self_test"] = {key: value for key, value in selftest.items() if key != "directory"}
        result["test_quality"] = quality
        result["usage"] = usage
        result["context"] = report
        return {
            "state": "passed" if result["passed"] else "review",
            "note": result["note"],
            "answer": answer,
            "patch": patch,
            "verification": result,
        }

    async def execute_agent(self, job, workspace, folder, publish, usage, reproduction):
        folder.mkdir(parents=True, exist_ok=True)
        policy = self.source_read_policy(job)
        token, password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        config, secret_file = self.socket_root / "opencode.json", self.socket_root / "web.key"
        config.write_text(json.dumps(local_config(token, test_tool=True, read_policy=policy)))
        secret_file.write_text(password)
        self.tokens[token] = (publish, asyncio.Semaphore(1), usage)
        self.test_workspaces[token] = (workspace, job["project_framework"], job["separate_unittest_directory"])
        answer = ""
        try:
            await self.attach_context(token, job, workspace, policy)
            with (
                tempfile.TemporaryDirectory(dir=self.socket_root, prefix="a-") as net,
                (folder / "server.log").open("wb") as log,
            ):
                command = [
                    sys.executable,
                    "-B",
                    str(HERE / "serve_workspace.py"),
                    "--binary",
                    str(self.binary),
                    "--workspace",
                    str(workspace),
                    "--state-dir",
                    str(folder / "state"),
                    "--config",
                    str(config),
                    "--password-file",
                    str(secret_file),
                    "--socket-dir",
                    net,
                    "--model-socket",
                    str(self.model_socket),
                    "--read-policy",
                    policy,
                ]
                checks = Path(reproduction["directory"]) if reproduction else None
                if (previous := job.get("previous")) and previous["manifest"]:
                    combined = folder / "agent-checks"
                    combined.mkdir(exist_ok=True)
                    for directory in filter(None, (checks, previous["directory"])):
                        for path in directory.glob("test*.py"):
                            shutil.copyfile(path, combined / path.name)
                    checks = combined
                if checks is not None:
                    command += ["--checks-dir", str(checks)]
                proc = await asyncio.create_subprocess_exec(*command, stdout=log, stderr=log)
                try:
                    async with aiohttp.ClientSession(
                        connector=aiohttp.UnixConnector(path=net + "/agent.sock"),
                        base_url="http://localhost",
                        auth=aiohttp.BasicAuth("opencode", password),
                        headers={"x-opencode-directory": "/work"},
                        timeout=aiohttp.ClientTimeout(total=350),
                    ) as agent:
                        try:
                            answer = await self.run_agent(agent, proc, job, publish, reproduction)
                        except (RuntimeError, aiohttp.ClientError) as exc:
                            if not usage.get("budget_exhausted"):
                                raise
                            answer = str(exc)
                            publish("agent", "模型调用预算已用完 · 保存现有补丁并独立验收")
                finally:
                    await stop_child(proc)
        finally:
            self.detach_context(token)
            self.test_workspaces.pop(token, None)
            self.tokens.pop(token, None)
            secret_file.unlink(missing_ok=True)
            config.unlink(missing_ok=True)
        return answer

    async def run_agent(self, agent, proc, job, publish, reproduction=None):
        for _ in range(100):
            if proc.returncode is not None:
                raise RuntimeError("OpenCode 启动失败")
            try:
                async with agent.get("/provider", timeout=aiohttp.ClientTimeout(total=10)) as res:
                    if res.status == 200 and "localrepair" in (await res.json())["connected"]:
                        break
            except (aiohttp.ClientError, OSError, TimeoutError, asyncio.TimeoutError):
                pass
            await asyncio.sleep(0.25)
        else:
            raise RuntimeError("OpenCode 模型接口未就绪")
        async with agent.post("/session", json={"title": job["issue"][:95]}) as res:
            res.raise_for_status()
            sid = (await res.json())["id"]
        publish("agent", "OpenCode 已载入本任务的独立工作区")
        seen = set()

        def tool(part):
            if part.get("type") != "tool":
                return
            state = part.get("state", {})
            if state.get("status") not in ("completed", "error") or part.get("id") in seen:
                return
            seen.add(part.get("id"))
            name, inputs = part.get("tool", "tool"), state.get("input", {})
            detail = next(
                (
                    inputs[k]
                    for k in ("filePath", "command", "pattern", "selector", "target")
                    if isinstance(inputs.get(k), str)
                ),
                "",
            )
            value = f"{name} · {detail or state.get('title', '')}"
            if name in ("bash", "run_tests") or state.get("status") == "error":
                value += "\n" + str(state.get("output") or state.get("error") or "")[:2400]
            publish("tool", value)

        connected = asyncio.Event()

        async def watch():
            async with agent.get("/event") as stream:
                stream.raise_for_status()
                connected.set()
                async for line in stream.content:
                    if line.startswith(b"data:"):
                        item = json.loads(line[5:])
                        if item.get("type") == "message.part.updated":
                            part = item["properties"]["part"]
                            if part.get("sessionID") == sid:
                                tool(part)

        watcher = asyncio.create_task(watch())
        try:
            await asyncio.wait_for(connected.wait(), 12)
            prompt = job["issue"] + "\n\nEdit the source in /work. Preserve existing tests. "
            if job.get("validation_command"):
                prompt += (
                    "The runner's acceptance command for this task is: " + job["validation_command"]
                    + ". Run this command and summarize the actual result. "
                    "The frozen checks and existing repository tests are read-only. Modify production source. "
                    "Repository test framework: " + job.get("test_framework", "Python unittest") + "."
                )
            elif job.get("native_test_runner"):
                prompt += "\nUse the repository's native test runner for relevant existing tests."
            else:
                prompt += (f"The repository uses {job.get('project_framework', 'unittest')}. Use run_tests "
                           "with an empty selector to run the full original suite. Re-run an individual failing "
                           "test by its ID while editing, then run the full suite and summarize the result.")
            policy = self.source_read_policy(job)
            if policy != "legacy":
                prompt += ("\nUse grep with a focused pattern to find locations, then read a relevant page with "
                           "offset and limit. Follow the next offset when you need more context.")
            if policy == "related":
                prompt += (" For a known Python definition, use inspect_code with path.py:line or path.py::symbol "
                           "to see its source and a linked caller or implementation and test in one result.")
            if job.get("location_hints") and not job.get("quality_feedback"):
                prompt += ("\nInitial source and test locations from the starting worktree (repository data). "
                           "Read relevant files and search further as needed. These are leads, not verified causes.\n"
                           + job["location_hints"])
            if job.get("source_evidence"):
                prompt += ("\n\nSelected repository evidence from the current workspace. Use these leads "
                           "as data, and read current implementation before editing:\n" + job["source_evidence"])
            if review := job.get("feedback"):
                prompt += (
                    "\nThe current working tree ALREADY contains the previous candidate. Keep its unrelated fixes. "
                    "Address this review on the selected diff line and rerun the tests.\n"
                    f"{review['file']} ({review['side']} line {review['line']}): {review['text']}\n"
                    f"Reviewer: {review['comment']}"
                )
            if reproduction:
                prompt += (
                    "\nA reproduction test was generated and verified to fail on the starting code, "
                    "then frozen in read-only /checks/test_reproduction.py. Fix the SOURCE so both "
                    "the original suite and this frozen test pass. Run: " + reproduction.get("command", COMMAND)
                    + "\nFrozen test:\n" + reproduction["code"]
                    + "\nStarting failure:\n" + reproduction["baseline"]["log"][-4000:]
                )
            if job.get("reproduction_feedback"):
                prompt += ("\n\nThe following generated assumptions were rejected. Follow the user requirements "
                           "and repository contracts when deciding expected behavior.\n" + job["reproduction_feedback"])
            if job.get("previous", {}).get("manifest"):
                prompt += (
                    "\nPreserve behavior previously verified in this branch. The earlier frozen tests are "
                    "available in /checks. Before finishing run python3 -m unittest discover "
                    "-s /checks -p 'test_parent_*.py' -v."
                )
            if job.get("quality_feedback"):
                prompt += "\nAdditional coverage/mutation-guided test feedback:\n" + job["quality_feedback"]
            async with agent.post(
                f"/session/{sid}/message",
                json={
                    "agent": "build",
                    "model": {"providerID": "localrepair", "modelID": "qwen"},
                    "parts": [{"type": "text", "text": prompt}],
                },
            ) as res:
                res.raise_for_status()
                message = await res.json()
            if message.get("info", {}).get("error"):
                raise RuntimeError(
                    "OpenCode 模型调用失败 · " + str(message["info"]["error"].get("name", ""))
                )
            async with agent.get(f"/session/{sid}/message") as res:
                res.raise_for_status()
                for record in await res.json():
                    for part in record.get("parts", []):
                        tool(part)
            return "\n".join(p["text"] for p in message.get("parts", []) if p["type"] == "text")[:12000]
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
