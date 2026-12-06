"""Paired SWT-Bench Lite reproduction-script pilot with real repository images.

Initial tests and the non-oracle repair candidate are shared between arms.
The enhanced arm reuses production coverage.py/mutmut feedback. Official fixes
and tests are evaluator-only; no oracle output enters a model prompt.
"""

import argparse
import ast
import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import random
import re
import secrets
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from uuid import uuid4

import aiohttp
import docker
import pyarrow.parquet as pq

from repair_engine import Engine, local_config
from repair_quality import all_passed, assess, check_manifest, strengthen, targets_for_patch
from repair_selftest import generate_reproduction, reproduced
from repair_snapshot import collect_patch, git, stop_child
from swt_dependencies import prepare_dependency_image, profile_manifest

HERE = Path(__file__).resolve().parent
DATA = Path("/data/zjr/cloud_code_repair")
BENCH = DATA / "benchmarks/swt"
ROOT = DATA / "checks/swt_20261124"
DOCKER = DATA / "tools/docker-rootless/docker"
SOCKET = BENCH / "docker-runtime/docker.sock"
DATASET_URL = "https://huggingface.co/datasets/nmuendler/SWT-Bench_Lite_bm25_27k_zsb"
QUOTAS = {"psf/requests": 1, "pallets/flask": 2, "sympy/sympy": 6,
          "pytest-dev/pytest": 5, "django/django": 6}


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temp.replace(path)


def identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return fields[19] if fields[0] != "Z" else None
    except FileNotFoundError:
        return None


def run_label(output):
    return "swt-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:16]


def select_rows(rows):
    """Select by repository/version/seed only, before reading any model result."""
    selected = []
    rng = random.Random(42)
    for repo, count in QUOTAS.items():
        choices = sorted((row for row in rows if row["repo"] == repo
                          and (repo != "django/django" or row["version"] in {"4.1", "4.2"})),
                         key=lambda row: row["instance_id"])
        chosen = rng.sample(choices, count)
        selected.extend(sorted(chosen, key=lambda row: row["instance_id"]))
    return selected


def clean_patch(row):
    text = row["patch"]
    return text[len("<patch>\n"):-len("\n</patch>")] if text.startswith("<patch>\n") else text


def context_for(row, limit=32000):
    # Select only filenames from the released BM25 retrieval. Read no gold patch.
    text = row["text"].split("</issue>", 1)[-1]
    sections = re.findall(r"\[start of ([^\n]+)\]\n(.*?)\[end of [^\n]+\]", text, re.S)
    pieces = []
    for name, body in sections:
        if name.startswith("demo/") or not name.endswith(".py"):
            continue
        body = re.sub(r"(?m)^\d+ ", "", body)
        pieces.append(f"\n--- {name} ---\n{body}")
    return "".join(pieces)[:limit]


def unpack_archive(blob, destination, runtime_blob=None):
    destination.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Unsafe repository archive path")
            target = destination / member.name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.extractfile(member).read())
                target.chmod(member.mode & 0o777)
            elif member.issym():
                resolved = (target.parent / member.linkname).resolve()
                if not resolved.is_relative_to(destination.resolve()):
                    raise ValueError("Repository symlink escapes snapshot")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(member.linkname)
            else:
                raise ValueError("Unsupported repository archive entry")
    if runtime_blob:
        with tarfile.open(fileobj=io.BytesIO(runtime_blob)) as archive:
            for member in archive:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts or not member.isfile():
                    raise ValueError("Unsafe runtime metadata archive")
                target = destination / member.name
                if target.exists():
                    raise ValueError("Runtime metadata would replace tracked source")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.extractfile(member).read())
    git(destination, "init", "-q")
    git(destination, "config", "gc.auto", "0")
    git(destination, "config", "maintenance.auto", "false")
    # git archive contains tracked fixtures even if current .gitignore patterns
    # ignore them. Preserve that baseline, including Flask's .env test fixtures.
    git(destination, "add", "--all", "--force")
    git(destination, "-c", "user.name=SWT evaluation", "-c", "user.email=swt@local.invalid",
        "commit", "-qm", "Frozen benchmark starting source")


def clone_snapshot(source, destination):
    """Transfer an immutable Git snapshot through Git's object protocol.

    Copying .git with shutil races automatic repacking, which can remove loose
    objects while copytree is traversing them. --no-local also avoids hardlinks.
    """
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="clone-") as tmp:
        stage = Path(tmp) / "repository"
        git(source, "clone", "--quiet", "--no-local", "--no-hardlinks", str(source), str(stage))
        git(stage, "config", "gc.auto", "0")
        git(stage, "config", "maintenance.auto", "false")
        git(stage, "remote", "remove", "origin")
        stage.rename(destination)


def repository_patch(workspace):
    links = {}
    for entry in git(workspace, "ls-tree", "-r", "-z", "HEAD").decode().split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        if metadata.startswith("120000 "):
            links[name] = git(workspace, "show", "HEAD:" + name).decode()
    return collect_patch(workspace, max_source=128 * 1024**2, max_entries=30000, allowed_symlinks=links)


def parse_probe(raw, code, timed_out=False):
    events = []
    for line in raw.splitlines():
        if line.startswith("REPAIR_TEST_EVENT "):
            try:
                events.append(json.loads(line[len("REPAIR_TEST_EVENT "):]))
            except ValueError:
                pass
    final = next((e for e in reversed(events) if e.get("completed")), {})
    started = max((e.get("real_started", 0) for e in events), default=0)
    return {"exit": code, "completed": bool(final), "count": final.get("count", started),
            "real_started": started, "timed_out": timed_out,
            **{key: int(final.get(key, 0)) for key in ("failures", "errors", "skipped", "project_errors", "api_callsite_errors")},
            "log": "\n".join(x for x in raw.splitlines() if not x.startswith("REPAIR_TEST_EVENT "))[-12000:]}


class Repository:
    def __init__(self, image, repo, run_label):
        self.image, self.repo, self.run_label = image, repo, run_label
        self.client = docker.DockerClient(base_url="unix://" + str(SOCKET), timeout=120)
        self.containers = set()

    def mounts(self, workspace, checks=None, reports=None, overrides=None):
        # /testbed preserves image-installed editable paths; /work is the product
        # runner's canonical import path. Mutant overlays cover both aliases.
        result = {str(workspace.resolve()): {"bind": "/work", "mode": "ro"},
                  str(HERE / "swt_probe.py"): {"bind": "/tools/swt_probe.py", "mode": "ro"},
                  str(HERE / "unittest_probe.py"): {"bind": "/tools/unittest_probe.py", "mode": "ro"},
                  str(BENCH / "portable-coverage"): {"bind": "/quality-packages", "mode": "ro"}}
        result[str(DATA / "bin/rg")] = {"bind": "/tools/rg", "mode": "ro"}
        result[str(HERE / "swt_python.sh")] = {"bind": "/tools/python3", "mode": "ro"}
        result[str(HERE / "swt_django.py")] = {"bind": "/tools/swt_django.py", "mode": "ro"}
        if checks is not None:
            result[str(checks.resolve())] = {"bind": "/checks", "mode": "ro"}
        if reports is not None:
            result[str(reports.resolve())] = {"bind": "/reports", "mode": "rw"}
        mounts = [docker.types.Mount(target="/testbed", source=str(workspace.resolve()), type="bind", read_only=True)]
        for relative, value in (overrides or {}).items():
            path = PurePosixPath(relative)
            if path.is_absolute() or ".." in path.parts or not (workspace / relative).is_file():
                raise ValueError("Unsafe mutation overlay")
            for prefix in ("/work/", "/testbed/"):
                mounts.append(docker.types.Mount(target=prefix + relative, source=str(value.resolve()), type="bind", read_only=True))
        return result, mounts

    def create(self, workspace, checks=None, reports=None, overrides=None, *, writable=False,
               command=None, environment=None, extra_volumes=None):
        volumes, mounts = self.mounts(workspace, checks, reports, overrides)
        if writable:
            volumes[str(workspace.resolve())]["mode"] = "rw"
            mounts[0] = docker.types.Mount(target="/testbed", source=str(workspace.resolve()), type="bind")
            mounts.append(docker.types.Mount(target="/work/.git", source=str((workspace / ".git").resolve()), type="bind", read_only=True))
            # Freeze existing tests/fixtures at the filesystem boundary. New
            # test files outside these tracked roots remain ordinary additions.
            tracked = git(workspace, "ls-files", "-z").decode().split("\0")
            protected = set()
            for name in tracked:
                if not name:
                    continue
                path = PurePosixPath(name)
                root = next((str(PurePosixPath(*path.parts[:i + 1])) for i, part in enumerate(path.parts[:-1])
                             if part in {"tests", "testing"}), None)
                if root:
                    protected.add(root)
                elif path.name.startswith("test"):
                    protected.add(name)
            protected = {name for name in protected if not any(str(parent) in protected for parent in PurePosixPath(name).parents)}
            for name in sorted(protected):
                for prefix in ("/work/", "/testbed/"):
                    mounts.append(docker.types.Mount(target=prefix + name,
                        source=str((workspace / name).resolve()), type="bind", read_only=True))
        volumes.update(extra_volumes or {})
        env = {"PATH": "/tools:/opt/miniconda3/envs/testbed/bin:/opt/miniconda3/bin:/usr/local/bin:/usr/bin:/bin",
               "PYTHONPATH": "/work/src:/work:/work/tests", "PYTHONDONTWRITEBYTECODE": "1",
               "SWT_REPO": self.repo, "HOME": "/tmp/home", "TMPDIR": "/tmp",
               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        env.update(environment or {})
        container = self.client.containers.create(self.image, command=command,
            entrypoint=[], working_dir="/work", network_mode="none", read_only=True,
            volumes=volumes, mounts=mounts, tmpfs={"/tmp": "rw,size=256m", "/root": "rw,size=32m"},
            environment=env, cap_drop=["ALL"], security_opt=["no-new-privileges"], pids_limit=128,
            labels={"cloud-code-repair.swt": self.run_label}, detach=True)
        self.containers.add(container.id)
        return container

    def _run(self, workspace, args, checks, *, measure=False, overrides=None,
             cpu_seconds=30, wall_seconds=40, action="tests", coverage_targets=None):
        with tempfile.TemporaryDirectory(dir=workspace.parent, prefix="probe-") as tmp:
            reports = Path(tmp)
            container = self.create(workspace, checks, reports, overrides,
                command=["python3", "-B", "/tools/swt_probe.py", *args],
                environment={"SWT_CPU_SECONDS": str(cpu_seconds), "SWT_MEASURE": "1" if measure else "0", "SWT_ACTION": action,
                    "REPAIR_COVERAGE_INCLUDE": json.dumps(["/work/" + t["path"] for t in coverage_targets]) if coverage_targets is not None else "null"})
            timed_out = False
            try:
                container.start()
                try:
                    code = container.wait(timeout=wall_seconds)["StatusCode"]
                except Exception as exc:
                    import requests
                    if not isinstance(exc, (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError)):
                        raise
                    timed_out, code = True, 124
                    with contextlib.suppress(docker.errors.APIError):
                        container.kill()
                raw = container.logs().decode(errors="replace")
                result = parse_probe(raw, code, timed_out or code in (137, 152))
                if action == "tools":
                    for line in raw.splitlines():
                        if line.startswith("SWT_TOOL_EVENT "):
                            result["tools"] = json.loads(line[len("SWT_TOOL_EVENT "):])
                cov = reports / "coverage.json"
                if measure and cov.exists():
                    result["coverage"] = json.loads(cov.read_text())
                if action == "gold_tests":
                    junit = reports / "gold-tests.xml"
                    if junit.exists():
                        import xml.etree.ElementTree as ET
                        suites = list(ET.parse(junit).getroot().iter("testsuite"))
                        result.update(completed=True,
                            count=sum(int(s.get("tests", 0)) for s in suites),
                            failures=sum(int(s.get("failures", 0)) for s in suites),
                            errors=sum(int(s.get("errors", 0)) for s in suites),
                            skipped=sum(int(s.get("skipped", 0)) for s in suites))
                    elif self.repo == "sympy/sympy":
                        parser_path = BENCH / "upstream/src/log_parsers.py"
                        spec = importlib.util.spec_from_file_location("swt_native_log_parsers", parser_path)
                        parsers = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(parsers)
                        outcomes = parsers.parse_log_sympy(raw)
                        result.update(completed=bool(outcomes), count=len(outcomes),
                            failures=sum(v == "FAILED" for v in outcomes.values()),
                            errors=sum(v == "ERROR" for v in outcomes.values()),
                            native_test_outcomes=outcomes)
                    else:
                        counts = re.findall(r"Ran (\d+) tests? in ", raw)
                        if counts:
                            result.update(completed=True, count=int(counts[-1]))
                            for key in ("failures", "errors", "skipped"):
                                hits = re.findall(key + r"=(\d+)", raw)
                                result[key] = int(hits[-1]) if hits else 0
                return result
            finally:
                with contextlib.suppress(docker.errors.APIError):
                    container.remove(force=True)
                self.containers.discard(container.id)

    async def run_suite(self, workspace, args, checks=None, *, bundle=False, **kwargs):
        if bundle or not args:
            args = ["discover", "-s", "/checks", "-p", "test*.py", "-v"]
        return await asyncio.to_thread(self._run, workspace, args, checks, **kwargs)

    def close(self):
        for key in list(self.containers):
            with contextlib.suppress(docker.errors.APIError):
                self.client.containers.get(key).remove(force=True)
        self.client.close()


class RepositoryEngine(Engine):
    """Use the product OpenCode loop inside the benchmark dependency image."""
    def __init__(self, *args, repository, context_policy="baseline", context_tokens=32768,
                 read_policy="legacy", **kwargs):
        super().__init__(*args, context_policy=context_policy, read_policy=read_policy, **kwargs)
        self.repository = repository
        self.context_tokens = context_tokens

    async def execute_agent(self, job, workspace, folder, publish, usage, reproduction):
        folder.mkdir(parents=True, exist_ok=True)
        policy = self.source_read_policy(job)
        token, password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        config = folder / "opencode.json"
        settings = local_config(token, read_policy=policy)
        settings["provider"]["localrepair"]["models"]["qwen"]["limit"]["context"] = self.context_tokens
        # The benchmark profile uses OpenCode's normal command tool inside the
        # offline container. Original tests/checks remain read-only mounts.
        settings["permission"]["bash"] = "allow"
        config.write_text(json.dumps(settings))
        bridge = self.socket_root / ("bridge-" + uuid4().hex[:8])
        bridge.mkdir()
        state = folder / "state"
        for name in ("share", "config", "state", "cache"):
            (state / name).mkdir(parents=True)
        self.tokens[token] = (publish, asyncio.Semaphore(1), usage)
        environment = {"OPENCODE_SERVER_PASSWORD": password, "OPENCODE_CONFIG": "/settings/opencode.json",
            "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1", "XDG_DATA_HOME": "/state/share",
            "XDG_STATE_HOME": "/state/state", "XDG_CONFIG_HOME": "/state/config", "XDG_CACHE_HOME": "/state/cache",
            "REPAIR_READ_POLICY": policy}
        checks = Path(reproduction["directory"]) if reproduction else None
        volumes = {str(self.binary.resolve()): {"bind": "/tools/opencode", "mode": "ro"},
            str(HERE / "sandbox_links.py"): {"bind": "/tools/links.py", "mode": "ro"},
            str(self.model_socket): {"bind": "/model.sock", "mode": "ro"},
            str(config): {"bind": "/settings/opencode.json", "mode": "ro"},
            str(bridge): {"bind": "/bridge", "mode": "rw"},
            str(state): {"bind": "/state", "mode": "rw"}}
        if policy != "legacy":
            volumes[str(HERE / "repair_tools.mjs")] = {"bind": "/tools/repair_tools.mjs", "mode": "ro"}
        class LiveContainer:
            returncode = None
        container = None
        try:
            await self.attach_context(token, job, workspace, policy)
            container = self.repository.create(workspace, checks, writable=True,
                command=["/usr/bin/python3", "-I", "-B", "/tools/links.py"], environment=environment,
                extra_volumes=volumes)
            await asyncio.to_thread(container.start)
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(bridge / "agent.sock")),
                    base_url="http://localhost", auth=aiohttp.BasicAuth("opencode", password),
                    headers={"x-opencode-directory": "/work"}, timeout=aiohttp.ClientTimeout(total=350)) as agent:
                try:
                    return await self.run_agent(agent, LiveContainer(), job, publish, reproduction)
                except (RuntimeError, aiohttp.ClientError) as exc:
                    if not usage.get("budget_exhausted"):
                        raise
                    publish("agent", "模型调用预算已用完 · 保存候选并独立验收")
                    return str(exc)
        finally:
            self.detach_context(token)
            self.tokens.pop(token, None)
            if container is not None:
                with contextlib.suppress(docker.errors.APIError):
                    (folder / "server.log").write_bytes(await asyncio.to_thread(container.logs))
                    await asyncio.to_thread(container.remove, force=True)
                self.repository.containers.discard(container.id)


def prepare_case(row, directory, log, label):
    directory.mkdir(parents=True, exist_ok=True)
    image = "swebench/sweb.eval.x86_64." + row["instance_id"].replace("__", "_1776_").lower() + ":latest"
    client = docker.DockerClient(base_url="unix://" + str(SOCKET), timeout=120)
    try:
        try:
            info = client.images.get(image)
        except docker.errors.ImageNotFound:
            with (directory / "image-pull.log").open("w") as stream:
                for event in client.api.pull(image, stream=True, decode=True):
                    if event.get("error"):
                        raise RuntimeError(event["error"])
                    if event.get("status") not in ("Downloading", "Extracting"):
                        stream.write(json.dumps(event) + "\n"); stream.flush()
            info = client.images.get(image)
        official_image = image
        info, dependency_proof = prepare_dependency_image(client, info, row, BENCH, label, log)
        image = info.id
        log("environment", "image ready: " + row["instance_id"])
        original = directory / "original"
        if not original.exists():
            # No repository code is executed on the host. git only serializes it.
            archive_container = client.containers.create(image, network_mode="none", entrypoint=[],
                command=["bash", "-c", 'git -C /testbed archive --output=/tmp/swt-source.tar "$1" && /usr/bin/python3 -B /metadata.py',
                         "swt-archive", row["base_commit"]],
                volumes={str(HERE / "swt_image_metadata.py"): {"bind": "/metadata.py", "mode": "ro"}},
                labels={"cloud-code-repair.swt": label})
            try:
                archive_container.start()
                code = archive_container.wait(timeout=60)["StatusCode"]
                if code:
                    raise RuntimeError(archive_container.logs().decode(errors="replace")[-1000:])
                # Docker logs are text-oriented and can truncate/corrupt binary
                # archives. Transfer through the archive API, never the log API.
                chunks, _ = archive_container.get_archive("/tmp/swt-source.tar")
                with tarfile.open(fileobj=io.BytesIO(b"".join(chunks))) as outer:
                    blob = outer.extractfile("swt-source.tar").read()
                chunks, _ = archive_container.get_archive("/tmp/swt-runtime.tar")
                with tarfile.open(fileobj=io.BytesIO(b"".join(chunks))) as outer:
                    runtime_blob = outer.extractfile("swt-runtime.tar").read()
                chunks, _ = archive_container.get_archive("/tmp/swt-runtime.json")
                with tarfile.open(fileobj=io.BytesIO(b"".join(chunks))) as outer:
                    metadata = json.loads(outer.extractfile("swt-runtime.json").read())
                unpack_archive(blob, original, runtime_blob)
                save(directory / "runtime-metadata.json", metadata)
            finally:
                archive_container.remove(force=True)
        save(directory / "environment.json", {"image": image, "image_id": info.id,
             "repo_digests": info.attrs.get("RepoDigests"), "base_commit": row["base_commit"],
             "official_image": official_image, "dependency_profile": dependency_proof,
             "repository_version": row["version"], "network": "none", "read_only_verifier": True})
        return image
    finally:
        client.close()


def gold_directives(row):
    # Same test-patch path selection and Django normalization as SWT-Bench
    # src/utils.py:get_test_directives; non-Python fixtures are not test modules.
    paths = re.findall(r"(?m)^diff --git a/.* b/(.*\.py)$", row["test_patch"])
    paths = list(dict.fromkeys(paths))
    if row["repo"] == "django/django":
        paths = [p.removeprefix("tests/").removesuffix(".py").replace("/", ".") for p in paths]
    return paths


async def label_preflight(row, directory, repository):
    checks = directory / "oracle-checks"
    checks.mkdir(exist_ok=True)
    save(checks / "gold-spec.json", {"selectors": json.loads(row["FAIL_TO_PASS"]), "directives": gold_directives(row)})
    results = {"tools": await asyncio.to_thread(repository._run, directory / "original", [], checks, action="tools")}
    for label in ("buggy", "fixed"):
        workspace = directory / ("oracle-" + label)
        if not workspace.exists():
            await asyncio.to_thread(clone_snapshot, directory / "original", workspace)
            git(workspace, "apply", "-", data=row["test_patch"].encode())
            if label == "fixed":
                git(workspace, "apply", "-", data=clean_patch(row).encode())
        results[label] = await asyncio.to_thread(repository._run, workspace, [], checks,
            action="gold_tests", cpu_seconds=80, wall_seconds=100)
    results["passed"] = (results["buggy"]["exit"] == 1 and all_passed(results["fixed"])
                         and results["buggy"]["count"] > 0 and not results["buggy"]["skipped"]
                         and not results["buggy"]["timed_out"] and not results["fixed"]["timed_out"]
                         and results["tools"]["exit"] == 0)
    save(directory / "label-preflight.json", results)
    return results


def summary(records, total):
    result = {"completed": len(records), "total": total,
        "environment_failures": sum(r.get("status") == "environment_failure" for r in records),
        "runtime_errors": sum(r.get("status") == "runtime_error" for r in records),
        "execution_errors": sum(r.get("quality", {}).get("status") == "repair_or_quality_error" for r in records)}
    for arm in ("minimal", "quality"):
        scored = [r["arms"][arm] for r in records if arm in r.get("arms", {})]
        result[arm] = {"scored": len(scored), "valid_reproductions": sum(r["valid"] for r in scored),
            "success_rate_over_frozen_tasks": sum(r["valid"] for r in scored) / total,
            "reference_passed": sum(r["reference_passed"] for r in scored),
            "median_seconds": statistics.median(r["seconds"] for r in scored) if scored else None,
            "p95_seconds": sorted(r["seconds"] for r in scored)[max(0, __import__("math").ceil(len(scored) * .95) - 1)] if scored else None,
            "model_calls": sum(r["usage"]["model_calls"] for r in scored),
            "prompt_tokens": sum(r["usage"]["prompt_tokens"] for r in scored),
            "completion_tokens": sum(r["usage"]["completion_tokens"] for r in scored)}
    paired = [r["quality"] for r in records if r.get("quality", {}).get("before", {}).get("status") == "measured"
              and r["quality"].get("after", {}).get("status") == "measured" and not r["quality"].get("mutation_bank_changed")]
    result["same_candidate_quality_pairs"] = len(paired)
    result["quality_statuses"] = {key: sum(r.get("quality", {}).get("status") == key for r in records)
        for key in sorted({r["quality"]["status"] for r in records if r.get("quality")})}
    result["same_bank_measurements"] = {}
    for label in ("before", "after"):
        result["same_bank_measurements"][label] = {
            "mutation": {key: sum(r[label]["mutation"][key] for r in paired)
                         for key in ("killed", "survived", "timeout", "invalid", "not_run")},
            "coverage": {key: sum(r[label]["coverage"][key] for r in paired)
                         for key in ("lines_total", "lines_covered", "branches_total", "branches_covered")}}
    return result


async def evaluate_case(row, directory, image, args, publish, cached=None):
    repository = Repository(image, row["repo"], run_label(args.output))
    engine = None
    record = {"instance_id": row["instance_id"], "status": "running", "arms": {}}
    try:
        labels = await label_preflight(row, directory, repository)
        if not labels["passed"]:
            record.update(status="environment_failure", reason="official gold FAIL_TO_PASS preflight failed",
                          preflight="label-preflight.json")
            return record
        if args.prepare_only:
            record["status"] = "environment_ready"
            return record
        workspace = directory / "candidate"
        if workspace.exists():
            raise RuntimeError("A candidate directory already exists; use a new run or inspect the interrupted case")
        await asyncio.to_thread(clone_snapshot, directory / "original", workspace)
        socket_temp = tempfile.TemporaryDirectory(dir=DATA / "tmp", prefix="swt-")
        socket_root = Path(socket_temp.name)
        engine = RepositoryEngine(socket_root, DATA / "bin/opencode", args.model_port,
            Path(args.model_key).read_text().strip(), repository=repository, max_model_calls=12)
        await engine.start()
        usage = {"model_calls": 0, "model_call_limit": 12, "prompt_tokens": 0,
                 "completion_tokens": 0, "model_seconds": 0.0}
        frameworks = {"sympy/sympy": "SymPy native bin/test", "django/django": "Django tests/runtests.py"}
        job = {"issue": row["problem_statement"],
               "validation_command": "python3 -m unittest discover -s /checks -p 'test*.py' -v",
               "test_framework": frameworks.get(row["repo"], "repository-version pytest")}
        started = time.monotonic() - (cached["seconds"] if cached else 0)
        async def bounded(coro):
            return await asyncio.wait_for(coro, timeout=max(.01, 480 - (time.monotonic() - started)))
        async def complete(prompt):
            return await bounded(engine.complete_test(prompt, usage, publish))
        if cached:
            publish("verify", "复用相同输入下的测试生成记录 · " + row["instance_id"])
            await asyncio.to_thread(shutil.copytree, cached["directory"], directory / "generation")
            reproduction = dict(cached["reproduction"])
            if reproduction["status"] == "reproduced":
                reproduction["directory"] = str(directory / "generation/frozen")
            usage.update(cached["usage"])
            record["generation_cache"] = {"from": str(cached["directory"]), "cost_seconds": cached["seconds"]}
        else:
            reproduction = await generate_reproduction(job, workspace, directory / "generation", complete, publish,
                runner=repository.run_suite, context=context_for(row))
        record["reproduction"] = {k: v for k, v in reproduction.items() if k != "directory"}
        initial_usage, initial_seconds = dict(usage), time.monotonic() - started
        minimal = directory / "minimal-checks"
        minimal.mkdir()
        quality_checks = directory / "quality-checks"
        quality_checks.mkdir()
        quality = {"status": "unreproduced"}
        if reproduction["status"] == "reproduced":
            for checks in (minimal, quality_checks):
                (checks / "test_reproduction.py").write_text(reproduction["code"])
            # This candidate is generated by the product engine; it never receives
            # the official patch, tests, affected-file list, or oracle outcomes.
            try:
                answer = await bounded(engine.execute_agent(job, workspace, directory / "repair", publish, usage, reproduction))
                (directory / "repair-answer.txt").write_text(answer)
                patch = repository_patch(workspace)
                (directory / "candidate.patch").write_bytes(patch)
                candidate = await repository.run_suite(workspace, [], quality_checks, bundle=True)
                record["candidate_validation"] = candidate
                changed = git(workspace, "diff", "--cached", "--name-only", "--diff-filter=DMRT").decode().splitlines()
                protected = not any(PurePosixPath(p).name.startswith("test") or "tests" in PurePosixPath(p).parts
                                    or "testing" in PurePosixPath(p).parts for p in changed)
                record["original_tests_preserved"] = protected
                if all_passed(candidate) and protected:
                    quality = await bounded(strengthen(job, workspace, quality_checks, directory / "quality", complete,
                                               publish, runner=repository.run_suite))
                    if quality["status"] == "repair_required":
                        feedback = quality.pop("repair_feedback")
                        followup = {**reproduction, "directory": str(quality_checks),
                                    "command": "python3 -m unittest discover -s /checks -p 'test*.py' -v"}
                        await bounded(engine.execute_agent({**job, "quality_feedback": feedback}, workspace,
                            directory / "repair-feedback", publish, usage, followup))
                        (directory / "candidate.patch").write_bytes(repository_patch(workspace))
                        final, _ = await assess(workspace, quality_checks, directory / "quality/repaired",
                            targets_for_patch(workspace), runner=repository.run_suite)
                        quality.update(status="repaired" if final["status"] == "measured" else "test_failure",
                                       after_repair=final, mutation_bank_changed=True)
                else:
                    quality = {"status": "candidate_did_not_pass" if protected else "original_tests_modified"}
            except asyncio.TimeoutError:
                quality = {"status": "budget_exhausted", "max_seconds": 480}
            except (RuntimeError, aiohttp.ClientError) as exc:
                quality = {"status": "repair_or_quality_error", "error": str(exc)[:800]}
        record["quality"] = quality
        total_seconds = time.monotonic() - started
        record["shared_initial_usage"] = initial_usage
        # Oracle access begins only after the last Agent/model call.
        for arm, checks, seconds, arm_usage in [("minimal", minimal, initial_seconds, initial_usage),
                ("quality", quality_checks, total_seconds, dict(usage))]:
            if not list(checks.glob("test*.py")):
                record["arms"][arm] = {"valid": False, "reference_passed": False, "seconds": seconds,
                    "usage": arm_usage, "reason": "no frozen reproduction"}
                continue
            frozen = check_manifest(checks)
            before = await repository.run_suite(directory / "original", [], checks, bundle=True)
            after = await repository.run_suite(directory / "oracle-fixed", [], checks, bundle=True)
            valid = before["exit"] == 1 and reproduced(before) and all_passed(after)
            record["arms"][arm] = {"valid": valid, "reference_passed": all_passed(after),
                "seconds": seconds, "usage": arm_usage, "before": before, "after": after,
                "frozen_test_sha256": frozen}
            sources = [path.read_text() for path in sorted(checks.glob("test*.py"))]
            code = ("import types, unittest\nsuite = unittest.TestSuite()\n"
                    + "\n".join("module = types.ModuleType('frozen_%d')\nexec(compile(%r, 'frozen_%d.py', 'exec'), module.__dict__)\n"
                        "suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))\n" % (i, text, i)
                        for i, text in enumerate(sources))
                    + "result = unittest.TextTestRunner(verbosity=2).run(suite)\nraise SystemExit(0 if result.wasSuccessful() else 1)\n")
            # Both arms export ordinary SWT reproduction-script-mode submissions.
            (directory / (arm + "-reproduce.py")).write_text(code)
        record["status"] = "complete"
        return record
    finally:
        if engine is not None:
            await engine.close()
            socket_temp.cleanup()
        repository.close()


def ensure_portable_coverage():
    rg = DATA / "bin/rg"
    if not rg.exists():
        source = shutil.which("rg")
        if not source:
            raise RuntimeError("A static ripgrep binary is required for the repository Agent")
        shutil.copy2(source, rg)
    subprocess.run([str(rg), "--version"], check=True, stdout=subprocess.DEVNULL)
    target = BENCH / "portable-coverage/coverage"
    if not target.exists():
        import coverage
        shutil.copytree(Path(coverage.__file__).parent, target,
                        ignore=shutil.ignore_patterns("*.so", "*.pyc", "__pycache__"))


def generation_cache(folder, manifest):
    previous = json.loads((folder / "report.json").read_text())
    keys = ("dataset", "dataset_sha256", "instances", "model", "temperature", "seed",
            "context_tokens", "initial_generation_attempts", "bm25_context_character_limit", "dependency_profiles")
    for key in keys:
        if previous["manifest"].get(key) != manifest.get(key):
            raise RuntimeError("Test-generation cache profile mismatch: " + key)
    def function_text(source, name):
        node = next(n for n in ast.walk(ast.parse(source))
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        return ast.get_source_segment(source, node)
    hashes = {}
    with zipfile.ZipFile(folder.parent / "source-snapshot.zip") as archive:
        for name in ("repair_selftest.py", "unittest_probe.py", "swt_probe.py", "swt_python.sh", "swt_image_metadata.py", "swt_django.py", "swt_dependencies.py"):
            old, current = archive.read(name), (HERE / name).read_bytes()
            if old != current:
                raise RuntimeError("Test-generation cache source mismatch: " + name)
            hashes[name] = hashlib.sha256(current).hexdigest()
        for name, function in (("repair_engine.py", "complete_test"), ("repair_engine.py", "start"),
                               ("evaluate_swt.py", "context_for")):
            old = function_text(archive.read(name).decode(), function)
            current = function_text((HERE / name).read_text(), function)
            if old != current:
                raise RuntimeError("Test-generation cache function mismatch: " + function)
            hashes[name + ":" + function] = hashlib.sha256(current.encode()).hexdigest()
    cached = {}
    for record in previous["records"]:
        if not record.get("reproduction") or not record.get("shared_initial_usage"):
            continue
        directory = folder / "cases" / record["instance_id"] / "generation"
        reproduction = record["reproduction"]
        if reproduction["status"] == "reproduced":
            code = (directory / "frozen/test_reproduction.py").read_bytes()
            if code.decode() != reproduction["code"] or hashlib.sha256(code).hexdigest() != reproduction["sha256"]:
                raise RuntimeError("Frozen generation asset was modified")
        cached[record["instance_id"]] = {"reproduction": reproduction,
            "usage": record["shared_initial_usage"], "seconds": record["arms"]["minimal"]["seconds"],
            "directory": directory}
    return cached, {"from": str(folder), "cases": list(cached), "profile_keys": list(keys), "source_hashes": hashes,
                    "selection": "all completed generation assets, including failed candidates; no oracle-based filtering"}


async def main(args):
    import fcntl
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    lock = (args.output / "run.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    records, started = [], time.time()
    state = {"pid": os.getpid(), "start_ticks": identity(os.getpid()), "status": "running",
        "stage": "prepare", "started_at": started, "completed": 0, "total": 20,
        "gpu": os.environ.get("SWT_GPU"), "resources_released": False}
    def publish(stage, message):
        state.update(stage=stage, message=str(message)[:300], updated_at=time.time())
        save(args.output / "status.json", state)
        print(json.dumps({"stage": stage, "message": message}, ensure_ascii=False), flush=True)
    ensure_portable_coverage()
    rows = select_rows(pq.read_table(BENCH / "lite.parquet").to_pylist())
    manifest = {"dataset": DATASET_URL, "dataset_sha256": hashlib.sha256((BENCH / "lite.parquet").read_bytes()).hexdigest(),
        "upstream_commit": git(BENCH / "upstream", "rev-parse", "HEAD").decode().strip(),
        "scope": "fixed 20-task, 5-repository SWT-Bench Lite reproduction-script-mode pilot",
        "selection": {"seed": 42, "repository_quotas": QUOTAS, "django_versions": ["4.1", "4.2"]},
        "instances": [{k: r[k] for k in ("instance_id", "repo", "base_commit", "version")} for r in rows],
        "model": "Qwen3.6-27B Q4_K_M", "temperature": .1, "seed": 42, "trials": 1,
        "context_tokens": 32768, "runtime_metadata_preserved": True, "static_ripgrep": True,
        "dependency_profiles": {r["instance_id"]: profile_manifest(r) for r in rows if profile_manifest(r)},
        "django_generated_suites": "native application registry and DiscoverRunner database lifecycle; apps from submitted test imports only",
        "project_api_errors": "statically resolve unknown-keyword call sites to actual project functions",
        "snapshot_fixtures_force_tracked": True,
        "generation_assets_from": str(args.generation_from.resolve()) if args.generation_from else None,
        "model_call_budget": 12, "model_and_feedback_seconds": 480, "total_task_seconds": 900,
        "initial_generation_attempts": 2, "feedback_rounds": 2,
        "candidate_repair": "production OpenCode engine, gold-free, shared with both arms",
        "gold_patch_and_tests_model_input": False, "bm25_context_character_limit": 32000,
        "quality_targets": "functions changed in model-generated candidate; never official patch locations",
        "mutation_limit": 16, "mutation_module_bytes": 262144,
        "mutation_materialization": "bounded to selected candidates before rebuilding full modules",
        "mutation_timeouts": "separate from killed/survived",
        "agent_tools": "OpenCode command execution in offline container with immutable existing tests",
        "candidate_acceptance": "explicit frozen unittest task contract",
        "original_suite": "official FAIL_TO_PASS selectors for label/environment preflight; generated suite for module scoring",
        "budget_note": "minimal records generation cost; quality records generation+non-oracle repair+feedback cost",
        "environment_failures": "kept in frozen task denominator; no substitutions", "full_swe_bench_run": False}
    manifest_path = args.output / "manifest.json"
    if manifest_path.exists() and json.loads(manifest_path.read_text()) != manifest:
        raise RuntimeError("Frozen manifest mismatch")
    save(manifest_path, manifest)
    cached = {}
    if args.generation_from:
        cached, cache_proof = generation_cache(args.generation_from.resolve(), manifest)
        state["cached_test_generations"] = len(cached)
        save(args.output / "generation-cache.json", cache_proof)
    if args.resume and (args.output / "report.json").exists():
        records = json.loads((args.output / "report.json").read_text())["records"]
    if args.inherit_from:
        previous = json.loads((args.inherit_from / "report.json").read_text())
        if previous["manifest"] != manifest:
            raise RuntimeError("Inherited run's frozen protocol differs")
        for record in previous["records"]:
            # This repair changes only OpenCode startup exception handling. Reuse
            # only cases which never entered the candidate repair/quality loop.
            if record.get("status") == "complete" and record.get("quality", {}).get("status") == "unreproduced":
                copy = dict(record, inherited_from=str(args.inherit_from / "cases" / record["instance_id"]))
                records.append(copy)
        state["inherited_trials"] = len(records)
    def report():
        state.update(completed=len(records), summary=summary(records, len(rows)), updated_at=time.time())
        save(args.output / "report.json", {"manifest": manifest, "records": records, "summary": state["summary"]})
        save(args.output / "status.json", state)
    report()
    try:
        for row in rows:
            if any(r["instance_id"] == row["instance_id"] for r in records):
                continue
            state["instance_id"] = row["instance_id"]
            directory = args.output / "cases" / row["instance_id"]
            publish("environment", "pull/check official repository image: " + row["instance_id"])
            try:
                image = await asyncio.to_thread(prepare_case, row, directory, publish, run_label(args.output))
                publish("evaluation", row["instance_id"])
                record = await asyncio.wait_for(evaluate_case(row, directory, image, args, publish,
                    cached=cached.get(row["instance_id"])), timeout=900)
            except (docker.errors.APIError, subprocess.CalledProcessError) as exc:
                record = {"instance_id": row["instance_id"], "status": "environment_failure", "error": str(exc)[:1500]}
            except asyncio.TimeoutError:
                record = {"instance_id": row["instance_id"], "status": "runtime_error", "error": "900 second task deadline"}
            save(directory / "result.json", record)
            records.append(record)
            report()
            publish("case_complete", {"task": row["instance_id"], "status": record["status"], "arms": {k: v["valid"] for k, v in record.get("arms", {}).items()}})
            if args.first_only:
                break
        if args.prepare_only and any(r["status"] != "environment_ready" for r in records):
            raise RuntimeError("Repository environment gate failed; inspect per-case label-preflight.json before starting models")
        if not args.prepare_only and any(summary(records, len(rows))[name] for name in ("environment_failures", "runtime_errors", "execution_errors")):
            raise RuntimeError("Repository execution gate failed; inspect per-case errors before accepting the benchmark result")
        state.update(status="prepare_complete" if args.prepare_only else "complete_review_required", stage="complete", finished_at=time.time())
        report()
    except BaseException as exc:
        state.update(status="cancelled" if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)) else "failed",
                     error=f"{type(exc).__name__}: {exc}", finished_at=time.time())
        report()
        raise
    finally:
        # Only this run's containers are ever touched; unrelated services remain.
        client = docker.DockerClient(base_url="unix://" + str(SOCKET), timeout=15)
        try:
            for container in client.containers.list(all=True, filters={"label": "cloud-code-repair.swt=" + run_label(args.output)}):
                container.remove(force=True)
        finally:
            client.close()
        state["resources_released"] = True
        report()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT)
    parser.add_argument("--model-port", type=int, default=0)
    parser.add_argument("--model-key", type=Path)
    parser.add_argument("--first-only", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--inherit-from", type=Path)
    parser.add_argument("--generation-from", type=Path)
    args = parser.parse_args()
    if not args.prepare_only and (not args.model_port or not args.model_key):
        parser.error("model port and key are required for real-model evaluation")
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        raise SystemExit(130)
