"""Coverage/mutation-guided test strengthening on a verified repair candidate."""

import ast
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from repair_snapshot import apply_candidate, git, init_workspace, run_suite, stop_child, workspace_io
from repair_test_review import contract_sources, read_review, review_prompt
from repair_selftest import extract_test_module, reproduced

HERE = Path(__file__).resolve().parent
PACKAGES = Path(os.environ.get("REPAIR_TEST_PACKAGES", "/data/zjr/cloud_code_repair/testing-venv/lib/python3.10/site-packages"))


class QualityBudgetExhausted(RuntimeError):
    pass


def check_manifest(checks):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(checks.glob("test*.py")) if p.is_file() and not p.is_symlink()}


def targets_for_patch(workspace):
    names = git(workspace, "diff", "--cached", "--name-only", "-z", "HEAD").decode().split("\0")
    targets = []
    for name in names:
        path = Path(name)
        if (not name.endswith(".py") or path.name.startswith("test") or "tests" in path.parts
                or not (workspace / path).is_file()):
            continue
        source = (workspace / path).read_text()
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        diff = git(workspace, "diff", "--cached", "--unified=0", "HEAD", "--", name).decode()
        changed = set()
        for start, count in re.findall(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff):
            changed.update(range(int(start), int(start) + max(1, int(count or 1))))
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        selected, labels = set(), []
        for node in functions:
            scope = set(range(node.lineno, node.end_lineno + 1))
            if changed & scope:
                selected.update(scope)
                labels.append(node.name)
        if not selected:
            selected = changed
        targets.append({"path": name, "lines": sorted(selected), "functions": labels})
        if len(targets) == 4:
            break
    return targets


def coverage_summary(raw, targets):
    result = {"lines_total": 0, "lines_covered": 0, "branches_total": 0, "branches_covered": 0, "files": []}
    files = raw.get("files", {})
    for target in targets:
        data = files.get("/work/" + target["path"], files.get(target["path"], {}))
        scope = set(target["lines"])
        hit = set(data.get("executed_lines", [])) & scope
        missing = set(data.get("missing_lines", [])) & scope
        executed_branches = {tuple(pair) for pair in data.get("executed_branches", []) if pair[0] in scope}
        missing_branches = {tuple(pair) for pair in data.get("missing_branches", []) if pair[0] in scope}
        result["lines_total"] += len(hit | missing)
        result["lines_covered"] += len(hit)
        result["branches_total"] += len(executed_branches | missing_branches)
        result["branches_covered"] += len(executed_branches)
        result["files"].append({"path": target["path"], "functions": target["functions"],
            "missing_lines": sorted(missing)[:30], "missing_branches": sorted(missing_branches)[:30]})
    result["line_coverage"] = result["lines_covered"] / result["lines_total"] if result["lines_total"] else None
    result["branch_coverage"] = result["branches_covered"] / result["branches_total"] if result["branches_total"] else None
    return result


async def mutation_bank(workspace, targets, folder, limit=16):
    if not (PACKAGES / "mutmut").is_dir():
        raise RuntimeError("缺少 mutmut，请运行 setup_testing.sh")
    spec = folder / "mutation-spec.json"
    spec.write_text(json.dumps({"targets": targets, "limit": limit, "max_module_bytes": 262144}))
    command = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--cap-drop", "ALL",
               "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            command += ["--ro-bind", path, path]
    command += ["--ro-bind", str(workspace), "/work", "--ro-bind", str(PACKAGES), "/quality-packages",
                "--ro-bind", str(HERE / "mutation_probe.py"), "/tools/mutation_probe.py",
                "--ro-bind", str(spec), "/spec.json", "--chdir", "/work",
                "--setenv", "HOME", "/tmp", "--setenv", "XDG_CACHE_HOME", "/tmp/cache",
                "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
                "/usr/bin/prlimit", "--as=805306368", "--cpu=25", "--fsize=16777216", "--",
                "/usr/bin/python3", "-I", "-B", "/tools/mutation_probe.py"]
    with tempfile.TemporaryFile(dir=folder) as output:
        proc = await asyncio.create_subprocess_exec(*command, stdout=output, stderr=subprocess.STDOUT)
        try:
            await asyncio.wait_for(proc.wait(), 35)
        finally:
            await stop_child(proc)
        output.seek(0)
        raw = output.read(16 * 1024**2)
    if proc.returncode:
        raise RuntimeError("mutmut 变异生成失败 · " + raw.decode(errors="replace")[-300:])
    data = json.loads(raw)
    (folder / "mutation-bank.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
    return data


def all_passed(result, *, allow_skipped=False):
    return (result["exit"] == 0 and result["count"] > 0 and result.get("completed", False)
            and (allow_skipped or not result.get("skipped", 0)))


async def assess(workspace, checks, folder, targets, bank=None, *, runner=None):
    runner = runner or run_suite
    folder.mkdir(parents=True, exist_ok=True)
    base_started = time.monotonic()
    base = await runner(workspace, [], checks, bundle=True, measure=True, coverage_targets=targets)
    baseline_seconds = time.monotonic() - base_started
    coverage = coverage_summary(base.pop("coverage", {}), targets)
    if not all_passed(base, allow_skipped=True):
        return {"status": "test_failure", "tests": base, "coverage": coverage, "mutants": []}, bank
    if bank is None:
        bank = await mutation_bank(workspace, targets, folder)
    # Mutants execute the full frozen suite. A fixed 2s CPU/3s wall limit
    # incorrectly timed out suites whose unmodified baseline already took 8s.
    cpu_seconds = max(2, min(30, math.ceil(baseline_seconds * 2)))
    wall_seconds = max(3, min(40, math.ceil(baseline_seconds * 2 + 1)))
    bank_seconds = min(180, max(45, len(bank["bank"]) * wall_seconds))
    limits = {"baseline_seconds": baseline_seconds, "cpu_seconds": cpu_seconds,
              "wall_seconds": wall_seconds, "bank_seconds": bank_seconds}
    results, deadline = [], time.monotonic() + bank_seconds
    for mutant in bank["bank"]:
        if time.monotonic() >= deadline:
            results.append({"id": mutant["id"], "status": "not_run"})
            continue
        value = folder / (mutant["id"] + ".py")
        value.write_text(mutant["source"])
        run = await runner(workspace, [], checks, bundle=True, overrides={mutant["path"]: value},
                              cpu_seconds=cpu_seconds, wall_seconds=wall_seconds)
        if run.get("timed_out"):
            status = "timeout"
        elif all_passed(run, allow_skipped=True):
            status = "survived"
        elif (run.get("completed") and run["count"] >= base["count"]
              and run.get("real_started", 0) >= base.get("real_started", 0)
              and (run.get("failures") or run.get("errors"))):
            status = "killed"
        else:
            status = "invalid"
        results.append({"id": mutant["id"], "path": mutant["path"], "line": mutant["line"],
                        "status": status, "diff": mutant["diff"]})
    counts = {key: sum(item["status"] == key for item in results)
              for key in ("killed", "survived", "timeout", "invalid", "not_run")}
    denominator = counts["killed"] + counts["survived"]
    report = {"status": "measured", "coverage": coverage, "tests": base, "mutants": results,
              "execution_limits": limits,
              "mutation": {**counts, "total": len(results), "generated": bank["generated"],
                           "generated_kind": bank.get("generated_kind", "materialized_candidates"),
                           "materialized": bank.get("materialized", len(bank["bank"])),
                           "score": counts["killed"] / denominator if denominator else None,
                           "generation_errors": bank["errors"], "invalid_generated": bank["invalid"]}}
    (folder / "quality.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report, bank


def gaps(report):
    cov = report["coverage"]
    return (cov["lines_covered"] < cov["lines_total"] or cov["branches_covered"] < cov["branches_total"]
            or any(item["status"] == "survived" for item in report["mutants"]))


def improvement(before, after):
    old = {item["id"] for item in before["mutants"] if item["status"] == "killed"}
    new = {item["id"] for item in after["mutants"] if item["status"] == "killed"}
    return (after["coverage"]["lines_covered"] > before["coverage"]["lines_covered"]
            or after["coverage"]["branches_covered"] > before["coverage"]["branches_covered"]
            or bool(new - old))


def mutation_complete(report):
    counts = report.get("mutation", {})
    return not any(counts.get(key, 0) for key in ("timeout", "invalid", "not_run"))


def supplement_prompt(job, workspace, checks, report, feedback=""):
    locations, source = [], []
    for file in report["coverage"]["files"]:
        locations.append(file)
        path = workspace / file["path"]
        source.append(f"--- {file['path']} ---\n" + path.read_text()[:10000])
    surviving = [item for item in report["mutants"] if item["status"] == "survived"][:4]
    tests = "\n".join(f"--- {p.name} ---\n{p.read_text()}" for p in checks.glob("test*.py"))[:10000]
    issue = job["issue"]
    if job.get("feedback"):
        issue += "\nReviewer requirement: " + job["feedback"]["comment"]
    return (
        "Write ONE additional unittest.TestCase method that improves the tests of this repair. "
        "Import the real project function. Derive expected results ONLY from the explicit issue, "
        "examples and existing contracts. Current code is a candidate, not an oracle. "
        "Use missing branches/lines and surviving mutation diffs to select a useful boundary input. "
        "Surviving mutations may be equivalent; do not invent requirements to kill them. "
        "Avoid repeating existing assertions. Return a single ```python module with ONE test_* method. "
        "Use standard-library unittest, no file writes, network, subprocesses, skips, exit, "
        "or catching AssertionError; no unittest.main(). /work and /work/src are importable.\n"
        f"Issue:\n{issue}\nCoverage gaps:\n{json.dumps(locations)}\n"
        f"Surviving mutation examples:\n{json.dumps(surviving)}\n"
        f"Candidate source:\n{''.join(source)[:24000]}\nExisting generated tests:\n{tests}\n"
        f"Previous rejection:\n{feedback[:3000]}"
    )


async def strengthen(job, workspace, checks, folder, complete, publish, max_rounds=2, *, runner=None):
    runner = runner or run_suite
    folder.mkdir(parents=True, exist_ok=True)
    targets = await workspace_io(targets_for_patch, workspace)
    if not targets:
        return {"status": "no_python_targets", "rounds": [], "supplements": []}
    before, bank = await assess(workspace, checks, folder / "before", targets, runner=runner)
    report = {"status": "adequate", "engine": {"coverage": "7.10.7", "mutmut": "2.5.1"},
              "targets": targets, "before": before, "after": before, "rounds": [], "supplements": [],
              "mutation_bank_sha256": hashlib.sha256(json.dumps(bank, sort_keys=True).encode()).hexdigest()}
    if before["status"] != "measured":
        report["status"] = "test_failure"
        return report
    current, feedback = before, job.get("reproduction_feedback", "")
    # Ignore formatting and comments when retrying a previously examined test.
    seen = {ast.dump(ast.parse(path.read_text())) for path in checks.glob("test*.py")}
    for number in range(1, max_rounds + 1):
        if not gaps(current):
            break
        publish("verify", f"自测试增强 · 第 {number}/{max_rounds} 轮 · 根据覆盖缺口与存活变异补测")
        trial = folder / f"round-{number}"
        trial.mkdir()
        candidate_checks = trial / "checks"
        shutil.copytree(checks, candidate_checks)
        record = {"round": number}
        try:
            raw = await complete(supplement_prompt(job, workspace, checks, current, feedback))
            (trial / "response.txt").write_text(raw)
            code = extract_test_module(raw)
            filename = f"test_quality_{number:02d}.py"
            signature = ast.dump(ast.parse(code))
            if signature in seen:
                raise ValueError("This test has already been examined. Choose a distinct input or assertion.")
            seen.add(signature)
            (candidate_checks / filename).write_text(code)
            own = await runner(workspace, ["discover", "-s", "/checks", "-p", filename, "-v"], candidate_checks)
            if not (all_passed(own) or reproduced(own)):
                raise ValueError("补测未独立执行有效断言 · " + own.get("log", "")[-2000:])
            run = await runner(workspace, [], candidate_checks, bundle=True)
            record["tests"] = run
            if all_passed(own) and all_passed(run, allow_skipped=True):
                after, _ = await assess(workspace, candidate_checks, trial / "assessment", targets, bank, runner=runner)
                record["assessment"] = after
                if after["status"] != "measured" or not improvement(current, after):
                    raise ValueError("Tests pass without increasing scoped coverage or mutation detection.")
                kind = "quality_gain"
            elif reproduced(own) and reproduced(run):
                kind = "new_failure"
            else:
                raise ValueError("Isolated and combined test runs do not agree; inspect test interactions.")
            sources = await workspace_io(contract_sources, job, workspace, code)
            prompt = review_prompt(code, sources)
            raw_review = await complete(prompt)
            (trial / "contract-review.json").write_text(json.dumps(
                {"sources": sources, "response": raw_review}, ensure_ascii=False, indent=2))
            review = read_review(raw_review, code, sources)
            record["contract_review"] = review
            if review["verdict"] != "supported":
                raise ValueError("Pending contract review: " + review["reason"])
            (checks / filename).write_text(code)
            report["supplements"].append({"filename": filename, "code": code, "kind": kind})
            record["accepted"] = kind
            report["rounds"].append(record)
            if kind == "new_failure":
                report.update(status="repair_required", failure=run,
                              repair_feedback=f"Additional frozen test /checks/{filename} found a failure.\n{code}\n{run['log'][-4000:]}")
                return report
            current = after
            report.update(status="improved", after=current)
            publish("verify", "已采纳有依据且增加检测能力的补测")
            continue
        except (ValueError, SyntaxError) as exc:
            feedback = str(exc)
        except QualityBudgetExhausted as exc:
            record["accepted"] = False
            record["rejection"] = str(exc)
            report["rounds"].append(record)
            report["status"] = "budget_exhausted"
            break
        record["accepted"] = False
        record["rejection"] = feedback
        report["rounds"].append(record)
    if gaps(current) and not report["supplements"] and report["status"] == "adequate":
        report["status"] = ("pending_review" if any(r.get("contract_review", {}).get("verdict") == "hold"
                                                      for r in report["rounds"]) else "no_gain")
    if report["status"] == "adequate" and not mutation_complete(current):
        report["status"] = "measurement_incomplete"
    report["mutation_measurement_complete"] = mutation_complete(current)
    report["after"] = current
    return report


async def verify_strengthened(blob, patch, checks, manifest, folder, *, runner=run_suite):
    with tempfile.TemporaryDirectory(dir=folder, prefix="quality-replay-") as tmp:
        root = Path(tmp)
        await workspace_io(init_workspace, blob, root)
        if not await workspace_io(apply_candidate, root, patch):
            return {"passed": False, "note": "原有测试发生变化"}
        if check_manifest(checks) != manifest:
            return {"passed": False, "note": "增强测试集合哈希发生变化"}
        generated = await runner(root, ["discover", "-s", "/checks", "-p", "test*.py", "-v"], checks)
        result = await runner(root, [], checks, bundle=True)
        return {"passed": all_passed(generated) and all_passed(result, allow_skipped=True)
                and check_manifest(checks) == manifest, "tests": result, "generated_tests": generated}
