"""Private, bounded source snapshots and independent project test replay."""

import asyncio
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import zipfile

from verify_demo import EXAMPLE, INDEPENDENT_TESTS

MAX_ZIP = 6 * 1024 * 1024
MAX_SOURCE = 16 * 1024 * 1024
MAX_PATCH = 2 * 1024 * 1024
PRIVATE_META = {".git", ".opencode", ".claude", ".codex", "__pycache__", ".venv"}
CONFIG_FILES = {"opencode.json", "opencode.jsonc", ".env", ".gitmodules"}
PYTEST_INI = {"pytest.ini", ".pytest.ini"}
PYTEST_SECTIONS = {"pyproject.toml": r"tool\.pytest\.ini_options",
                   "setup.cfg": "tool:pytest", "tox.ini": "pytest"}


def pytest_configuration(root):
    settings = {}
    for name in (*PYTEST_INI, *PYTEST_SECTIONS):
        path = root / name
        if path.is_symlink():
            settings[name] = None
        elif path.is_file():
            if name in PYTEST_INI:
                settings[name] = path.read_bytes()
            else:
                # Keep unrelated packaging/build sections editable.
                section = re.search(r"(?ms)^[ \t]*\[" + PYTEST_SECTIONS[name]
                                    + r"\][^\n]*(?:\n.*?(?=^[ \t]*\[[\w.\"'-]+\]|\Z)|\Z)",
                                    path.read_text(errors="replace"))
                if section:
                    settings[name] = section[0]
    return settings


def project_framework(root):
    if pytest_configuration(root):
        return "pytest"
    for path in root.rglob("*.py"):
        if not path.is_file() or path.is_symlink():
            continue
        if path.name == "conftest.py" or path.name.endswith("_test.py"):
            return "pytest"
        if path.name.startswith("test_"):
            source = path.read_text(errors="replace")
            if (re.search(r"(?m)^(?:async\s+)?def\s+test\w*\s*\(|^\s*(?:import\s+pytest\b|from\s+pytest\b)", source)
                    or (re.search(r"(?m)^class\s+Test\w*\s*[:(]", source)
                        and "unittest" not in source and "TestCase" not in source)):
                return "pytest"
    return "unittest"


def separate_unittest_directory(root):
    return (root / "tests").is_dir() and not (root / "tests/__init__.py").is_file()


def example_blob():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(EXAMPLE.glob("*.py")):
            z.writestr(path.name, path.read_bytes())
    return out.getvalue()


def pasted_snapshot(filename, code, tests=""):
    if (
        not isinstance(filename, str)
        or not re.fullmatch(r"[\w-]+\.py", filename)
        or len(filename.encode("utf-8")) > 250
    ):
        raise ValueError("请输入单个 Python 文件名，例如 app.py，可使用字母、数字、下划线和连字符")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("请粘贴要修复的 Python 代码")
    if not isinstance(tests, str) or "\0" in code or "\0" in tests:
        raise ValueError("源码和测试须为不含空字符的文本")
    files = {filename: code}
    if tests.strip():
        files["test_" + filename.replace("-", "_")] = tests
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, contents in files.items():
            # Fixed metadata and stored UTF-8 bytes give identical input the same project identity.
            archive.writestr(zipfile.ZipInfo(name), contents.encode("utf-8"))
    if stream.tell() > MAX_ZIP:
        raise ValueError("粘贴的源码和测试超出 6 MiB 项目容量")
    return stream.getvalue()


def normalize(blob, github_archive=False):
    if not blob or len(blob) > MAX_ZIP:
        raise ValueError("ZIP 须在 6 MiB 以内")
    files, names = [], set()
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as source:
            entries = source.infolist()
            if len(entries) > 2000 or sum(x.file_size for x in entries) > MAX_SOURCE:
                raise ValueError("仓库展开后超过 16 MiB 或条目超过 2000")
            for entry in entries:
                name = entry.filename
                parts = name.rstrip("/").split("/")
                if (
                    not name
                    or len(name) > 400
                    or "\\" in name
                    or any(p in ("", ".", "..") or ":" in p for p in parts)
                    or any(ord(ch) < 32 for ch in name)
                ):
                    raise ValueError("ZIP 含无效路径")
                if entry.is_dir() or any(p.lower() in PRIVATE_META for p in parts):
                    continue
                if parts[-1].lower() in CONFIG_FILES or parts[-1].lower().startswith(".env."):
                    continue
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if mode not in (0, stat.S_IFREG) or entry.flag_bits & 1:
                    raise ValueError("只接受普通、未加密的源码文件")
                if name in names:
                    raise ValueError("ZIP 中有重名文件")
                names.add(name)
                files.append((parts, source.read(entry)))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
        raise ValueError("无法读取 ZIP") from exc
    if not any(p[-1].endswith(".py") for p, _ in files):
        raise ValueError("仓库至少需要一个 Python 源文件")
    top = files[0][0][0]
    single_folder = all(len(parts) > 1 and parts[0] == top for parts, _ in files)
    is_python_layout = top in {"src", "tests", "test"} or top + "/__init__.py" in names
    strip = single_folder and (github_archive or not is_python_layout)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dest:
        for parts, data in files:
            parts = parts[1:] if strip else parts
            dest.writestr("/".join(parts), data)
    # A file cannot also serve as another file's parent after stripping a root folder.
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as z:
        paths = set(z.namelist())
        if any(str(p) in paths for name in paths for p in PurePosixPath(name).parents):
            raise ValueError("文件和目录同名")
    return out.getvalue()


def unpack(blob, dest):
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for name in z.namelist():
            p = dest / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(z.read(name))


def git(workspace, *args, data=None):
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.autocrlf=false",
            "-C",
            str(workspace),
            *args,
        ],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        timeout=45,
        env=env,
    ).stdout


def init_workspace(blob, folder):
    unpack(blob, folder)
    git(folder, "init", "-q", "-b", "main")
    git(folder, "add", "--force", "--all")
    git(
        folder,
        "-c",
        "user.name=Workbench",
        "-c",
        "user.email=local@localhost",
        "commit",
        "-qm",
        "Submitted snapshot",
    )


async def workspace_io(function, *args, **kwargs):
    # A cancelled worker must not release its slot or remove a replay directory
    # while a background thread is still writing files in that directory.
    action = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(action)
    except asyncio.CancelledError:
        await asyncio.gather(action, return_exceptions=True)
        raise


def collect_patch(folder, *, max_source=MAX_SOURCE, max_entries=4500, allowed_symlinks=None):
    total = count = 0
    for parent, dirs, files in os.walk(folder):
        if Path(parent) == folder:
            dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs + files:
            p = Path(parent, name)
            info = p.lstat()
            existing_link = (stat.S_ISLNK(info.st_mode) and allowed_symlinks
                and allowed_symlinks.get(p.relative_to(folder).as_posix()) == os.readlink(p)
                and p.resolve().is_relative_to(folder.resolve()))
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode) or existing_link):
                raise ValueError("产物包含非普通文件，请人工复核")
            count += 1
            total += info.st_size
            if total > 2 * max_source or count > max_entries:
                raise ValueError("产物超过本工作台的源码容量")
    git(folder, "add", "-A", "-f", "--", ".")
    patch = git(folder, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")
    if len(patch) > MAX_PATCH:
        raise ValueError("候选补丁超过 2 MiB")
    return patch


async def stop_child(proc):
    if proc and proc.returncode is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), 4)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


async def run_suite(root, args, checks=None, *, measure=False, bundle=False,
                    overrides=None, cpu_seconds=30, wall_seconds=40, coverage_targets=None,
                    framework=None, outcomes=None):
    if checks is not None and not bundle:
        framework = "unittest"  # Generated, frozen checks use the unittest contract.
    elif framework is None:
        framework = await workspace_io(project_framework, root) if bundle else "unittest"
    cmd = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            cmd += ["--ro-bind", path, path]
    if checks is not None:
        cmd += ["--ro-bind", str(checks), "/checks"]
    report_dir = None
    if measure or framework == "pytest":
        packages = Path(os.environ.get("REPAIR_TEST_PACKAGES", "/data/zjr/cloud_code_repair/testing-venv/lib/python3.10/site-packages"))
        if framework == "pytest" and not (packages / "pytest").is_dir():
            return {"framework": "pytest", "status": "dependency_error", "exit": 4, "count": 0,
                    "completed": False, "failures": 0, "errors": 1, "skipped": 0,
                    "log": "Runner 缺少 pytest，请在该节点运行 bash setup_testing.sh"}
        if measure and not (packages / "coverage").is_dir():
            raise RuntimeError("缺少 coverage.py，请运行 setup_testing.sh")
        report_dir = tempfile.TemporaryDirectory(dir=root.parent, prefix="test-report-")
        cmd += ["--ro-bind", str(packages), "/quality-packages",
                "--bind", report_dir.name, "/reports"]
    if measure:
        cmd += ["--setenv", "REPAIR_COVERAGE", "1"]
        if coverage_targets is not None:
            cmd += ["--setenv", "REPAIR_COVERAGE_INCLUDE", json.dumps(["/work/" + t["path"] for t in coverage_targets])]
    if framework == "pytest":
        cmd += ["--setenv", "REPAIR_PROJECT_PYTEST", "1", "--ro-bind",
                str(Path(__file__).with_name("pytest_probe.py")), "/tools/pytest_probe.py"]
        if outcomes is not None:
            cmd += ["--setenv", "REPAIR_TEST_OUTCOMES", "1"]
    if bundle:
        if checks is None:
            raise ValueError("bundle requires a frozen checks directory")
        cmd += ["--setenv", "REPAIR_BUNDLE", "1"]
    cmd += ["--ro-bind", str(Path(__file__).with_name("unittest_probe.py")), "/tools/unittest_probe.py"]
    cmd += ["--ro-bind", str(root), "/work"]
    for relative, value in (overrides or {}).items():
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or not (root / relative).is_file():
            raise ValueError("无效的变异覆盖路径")
        cmd += ["--ro-bind", str(value), "/work/" + relative]
    cmd += [
        "--chdir",
        "/work",
        "--setenv",
        "PYTHONPATH",
        "/work/src:/work",
        "/usr/bin/prlimit",
        "--as=805306368",
        f"--cpu={cpu_seconds}",
        "--fsize=2097152",
        "--nofile=128",
        "--",
        "/usr/bin/python3",
        "-B",
        "-I",
        "/tools/unittest_probe.py",
        *args,
    ]
    with (report_dir or nullcontext()), tempfile.TemporaryFile(dir=root.parent) as output:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=output, stderr=subprocess.STDOUT)
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), wall_seconds)
        except asyncio.TimeoutError:
            timed_out = True
        finally:
            await stop_child(proc)
        size = output.tell()
        output.seek(max(0, size - 12000))
        log = output.read().decode(errors="replace")
        counts = re.findall(r"^Ran (\d+) tests? in ", log, re.MULTILINE)
        summary = re.search(r"^FAILED \(([^\n]+)\)", log, re.MULTILINE)
        values = dict(re.findall(r"(failures|errors|skipped)=(\d+)", summary[1] if summary else log))
        events = []
        for line in log.splitlines():
            if line.startswith("REPAIR_TEST_EVENT "):
                try:
                    event = json.loads(line.removeprefix("REPAIR_TEST_EVENT "))
                    if isinstance(event, dict):
                        events.append(event)
                except ValueError:
                    pass
        final = next((event for event in reversed(events) if event.get("completed")), {})
        real_started = max((event.get("real_started", 0) for event in events), default=0)
        timeout = timed_out or proc.returncode in (-9, -24, 137, 152)
        log = "\n".join(line for line in log.splitlines() if not line.startswith("REPAIR_TEST_EVENT "))
        if timeout:
            log += "\n测试执行达到 CPU 或墙钟时间限制，已回收测试进程。"
        result = {"exit": 124 if timed_out else proc.returncode,
                "count": final.get("count", real_started if timeout else int(counts[-1]) if counts else 0),
                "log": log, "completed": bool(final), "real_started": real_started,
                "timed_out": timeout, "project_errors": final.get("project_errors", 0),
                **{key: int(final.get(key, values.get(key, 0))) for key in ("failures", "errors", "skipped")}}
        result["framework"] = framework
        if framework == "unittest":
            result["status"] = unittest_status(result)
        if framework == "pytest":
            report = read_report(Path(report_dir.name, "pytest.json"))
            if not report or "status" not in report or timeout:
                result.update(completed=False, status="timeout" if timeout else "runner_error")
            else:
                if outcomes is not None:
                    outcomes.update(report.get("outcomes", {}))
                for key in ("completed", "count", "real_started", "project_errors", "failures", "errors",
                            "skipped", "status", "diagnostics"):
                    if key in report:
                        result[key] = report[key]
                if result.get("status") == "collection_error" and (
                    "ModuleNotFoundError: No module named" in log or "Missing required plugins:" in log
                ):
                    result["status"] = "dependency_error"
        if measure:
            coverage = read_report(Path(report_dir.name, "coverage.json"))
            if coverage is not None:
                result["coverage"] = coverage
        return result


def unittest_status(result):
    if result.get("timed_out"):
        return "timeout"
    if not result["completed"]:
        return "runner_error"
    if result["errors"] and result["real_started"] < result["count"]:
        return "dependency_error" if "ModuleNotFoundError: No module named" in result["log"] else "collection_error"
    if result["exit"]:
        return "tests_failed"
    return "passed" if result["count"] else "no_tests"


def read_report(path):
    # A submitted test can write arbitrary entries into its private report directory.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_size <= 2 * 1024**2:
                report = json.load(stream)
                if isinstance(report, dict):
                    return report
    except (OSError, ValueError):
        pass
    return None


def prepare_replay(blob, root, demo):
    init_workspace(blob, root)
    if demo:
        (root / "test_independent.py").write_text(INDEPENDENT_TESTS)
    # unittest on the system Python skips non-package directories in root discovery.
    return separate_unittest_directory(root)


async def project_tests(root, separate_tests_dir, *, framework=None, selector="", outcomes=None):
    framework = framework or await workspace_io(project_framework, root)
    if not isinstance(selector, str) or len(selector) > 1000 or any(ord(c) < 32 for c in selector):
        raise ValueError("用例标识格式无效")
    if selector:
        path, *parts = selector.split("::")
        if not path or path.startswith(("-", "@", "/")) or "\\" in path or ".." in PurePosixPath(path).parts:
            raise ValueError("请选择仓库内的测试文件或用例")
        if framework == "pytest":
            if not path.endswith(".py"):
                raise ValueError("pytest 用例请使用 tests/test_file.py::test_name 格式")
            return await run_suite(root, ["--", selector], framework=framework)
        dotted = ".".join([path.removesuffix(".py").replace("/", "."), *parts])
        if not all(part.isidentifier() for part in dotted.split(".")):
            raise ValueError("unittest 用例请使用模块、类与方法名")
        return await run_suite(root, ["-v", dotted])
    if framework == "pytest":
        return await run_suite(root, [], framework=framework, outcomes=outcomes)
    main = await run_suite(root, ["discover", "-v"])
    if not separate_tests_dir:
        return main
    other = await run_suite(root, ["discover", "-s", "tests", "-v"])
    result = {
        "framework": framework,
        "exit": main["exit"] or other["exit"],
        "count": main["count"] + other["count"],
        "log": main["log"] + "\n" + other["log"],
        "completed": main.get("completed", False) and other.get("completed", False),
        "timed_out": main.get("timed_out", False) or other.get("timed_out", False),
        **{key: main.get(key, 0) + other.get(key, 0) for key in ("failures", "errors", "skipped", "real_started")},
    }
    result["status"] = unittest_status(result)
    return result


def apply_candidate(root, patch, test_files=(), *, pytest_project=False):
    # A replacement/removal of an original test cannot turn a candidate into a verified fix.
    protected = {
        p.relative_to(root): p.read_bytes()
        for p in root.rglob("*.py")
        if (p.name.startswith("test") or p.name.endswith("_test.py") or p.name == "conftest.py"
            or "tests" in p.relative_to(root).parts or p.relative_to(root).as_posix() in test_files)
    }
    if pytest_project:
        settings = pytest_configuration(root)
        original_hooks = {p for p in protected if p.name == "conftest.py"}
    git(root, "apply", "--check", "--binary", "-", data=patch)
    git(root, "apply", "--binary", "-", data=patch)
    if pytest_project and (settings != pytest_configuration(root) or
                           original_hooks != {p.relative_to(root) for p in root.rglob("conftest.py")}):
        return False
    return all(
        not (root / path).is_symlink() and (root / path).is_file() and (root / path).read_bytes() == data
        for path, data in protected.items()
    )


async def verify(blob, patch, job_dir, demo, reproduction=None, parent_patch=b"", *, previous=None,
                 require_parent_failure=False):
    with tempfile.TemporaryDirectory(dir=job_dir, prefix="replay-") as tmp:
        root = Path(tmp)
        separate_tests_dir = await workspace_io(prepare_replay, blob, root, demo)
        framework = await workspace_io(project_framework, root)
        original_outcomes, patched_outcomes = {}, {}
        before = await project_tests(root, separate_tests_dir, framework=framework, outcomes=original_outcomes)
        result = {"before": before, "after": None, "passed": False}
        baseline_before = before
        if reproduction is not None:
            from repair_selftest import digest_test, reproduction_tests, reproduced
            checks = Path(reproduction["directory"])
            if digest_test(checks) != reproduction["sha256"]:
                return {**result, "note": "冻结的复现测试发生变化，停止验收"}
            # Review tasks reproduce against the selected parent, not the original upload.
            with tempfile.TemporaryDirectory(dir=job_dir, prefix="baseline-") as baseline_tmp:
                baseline = Path(baseline_tmp)
                await workspace_io(init_workspace, blob, baseline)
                if parent_patch:
                    await workspace_io(git, baseline, "apply", "--binary", "-", data=parent_patch)
                repro_before = await reproduction_tests(baseline, checks)
            result["reproduction_before"] = repro_before
            if not reproduced(repro_before):
                return {**result, "note": "冻结测试未在起始版本复现断言失败，需复核"}
        elif parent_patch and require_parent_failure:
            # The original upload can still fail V1's bug. It is not evidence for V2's feedback.
            with tempfile.TemporaryDirectory(dir=job_dir, prefix="baseline-") as baseline_tmp:
                baseline = Path(baseline_tmp)
                separate_parent = await workspace_io(prepare_replay, blob, baseline, demo)
                await workspace_io(git, baseline, "apply", "--binary", "-", data=parent_patch)
                baseline_before = await project_tests(baseline, separate_parent, framework=framework)
            result["parent_before"] = baseline_before
        if not patch:
            return {**result, "note": "没有产生代码补丁"}
        test_files = {nodeid.partition("::")[0] for nodeid in original_outcomes}
        if not await workspace_io(apply_candidate, root, patch, test_files, pytest_project=framework == "pytest"):
            return {**result, "note": "补丁修改了原有测试或其收集配置，需人工复核"}
        after = await project_tests(root, separate_tests_dir, framework=framework, outcomes=patched_outcomes)
        same_cases = all(nodeid in patched_outcomes and
                         (status in ("skipped", "not_run") or patched_outcomes[nodeid] == "passed")
                         for nodeid, status in original_outcomes.items())
        passed = (
            baseline_before["exit"] == 1
            and baseline_before.get("completed", False)
            and baseline_before.get("status", "tests_failed") == "tests_failed"
            and baseline_before["count"] > 0
            and after["exit"] == 0
            and after["count"] >= max(before["count"], baseline_before["count"])
            and after.get("completed", False)
        )
        if reproduction is not None:
            repro_after = await reproduction_tests(root, checks)
            result["reproduction_after"] = repro_after
            clean_original = after["exit"] == 0 or (before.get("status") == after.get("status") == "no_tests")
            passed = (clean_original and after["count"] >= before["count"]
                      and after.get("completed", False)
                      and repro_after["exit"] == 0 and repro_after["count"] > 0
                      and repro_after.get("completed", False)
                      and repro_after.get("skipped", 0) == 0
                      and digest_test(checks) == reproduction["sha256"])
        passed = passed and same_cases
        if previous:
            from repair_quality import all_passed, check_manifest

            directory, manifest = previous["directory"], previous["manifest"]
            inherited = {"version": previous["version"], "checks": len(manifest),
                         "complete": previous["complete"], "passed": None}
            if manifest:
                replay = await run_suite(root, ["discover", "-s", "/checks", "-p", "test_parent_*.py", "-v"],
                                         checks=directory)
                inherited.update(result=replay, passed=all_passed(replay) and replay["count"] >= len(manifest)
                                 and check_manifest(directory) == manifest)
            result["parent_regression"] = inherited
            if not inherited["complete"] or inherited["passed"] is False:
                return {**result, "after": after, "passed": False,
                        "note": "父版冻结用例未全部通过或回放材料不完整，需复核"}
        return {
            **result,
            "after": after,
            "passed": passed,
            "note": ("原始故障已复现，独立回放通过" if passed else
                     "候选补丁已保存，当前反馈缺少在父版上失败的验收用例"
                     if "parent_before" in result and baseline_before["exit"] == 0 else
                     "已保存候选补丁，测试结果需复核"),
        }
