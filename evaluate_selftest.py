"""Paired real-model checks on a frozen HumanEvalPack Python repair subset.

Only buggy source and public examples enter the workbench. Canonical solutions
and full checks stay in the evaluator and are used only after task completion.
"""

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import statistics
import tempfile
import textwrap
from urllib.request import urlopen
from uuid import uuid4

from acceptance_recovery import Client
from repair_selftest import reproduction_tests
from repair_snapshot import apply_candidate, init_workspace, pasted_snapshot, run_suite

DATASET_URL = "https://huggingface.co/datasets/bigcode/humanevalpack/resolve/main/python/test-00000-of-00001.parquet"


def suite(row, field, name):
    return ("import unittest\nfrom app import *\n" + row["test_setup"]
            + f"\nclass {name}(unittest.TestCase):\n    def test_behavior(self):\n"
            + textwrap.indent(row[field].strip(), "        ") + "\n")


def percentile(values, fraction):
    import math
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def summarize(records, total):
    result = {}
    for arm in ("baseline", "self_test"):
        rows = [row for row in records if row["arm"] == arm]
        times = [row["seconds"] for row in rows]
        usage = [row["verification"].get("usage", {}) for row in rows]
        result[arm] = {
            "completed": len(rows), "total": total,
            "hidden_passed": sum(row["hidden"]["exit"] == 0 and row["hidden"]["count"] > 0 for row in rows),
            "platform_passed": sum(row["state"] == "passed" for row in rows),
            "execution_failed": sum(row["state"] == "failed" for row in rows),
            "false_acceptances": sum(row["state"] == "passed" and row["hidden"]["exit"] != 0 for row in rows),
            "budget_exhausted": sum(bool(v.get("budget_exhausted")) for v in usage),
            "median_seconds": statistics.median(times) if times else None,
            "p95_seconds": percentile(times, .95), "max_seconds": max(times) if times else None,
            "mean_model_calls": sum(v.get("model_calls", 0) for v in usage) / len(rows) if rows else None,
            "prompt_tokens": sum(v.get("prompt_tokens", 0) for v in usage),
            "completion_tokens": sum(v.get("completion_tokens", 0) for v in usage),
        }
        if arm == "self_test":
            reproduced = [row for row in rows if row["verification"].get("self_test", {}).get("status") == "reproduced"]
            result[arm].update(reproduced=len(reproduced),
                unreproduced=len(rows) - len(reproduced),
                generated_test_passes_canonical=sum(row.get("canonical_selftest", {}).get("exit") == 0 for row in reproduced))
    return result


async def main(args):
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    dataset = root / "humanevalpack-python.parquet"
    if not dataset.exists():
        with urlopen(DATASET_URL, timeout=40) as response:
            dataset.write_bytes(response.read(2000000))
    import pyarrow.parquet as pq
    rows = pq.read_table(dataset).to_pylist()[:args.limit]
    manifest = {"dataset": "bigcode/humanevalpack, Python, original ordered first N tasks",
                "url": DATASET_URL, "sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
                "ids": [row["task_id"] for row in rows], "trials": 1,
                "model_call_limit_per_arm": 12, "task_timeout_seconds": 480,
                "model": "Qwen3.6-27B Q4_K_M via local llama.cpp",
                "repair_engine": "OpenCode 1.19.6",
                "temperature": 0.1, "generation_seed": 42, "repair_seed": "backend default",
                "hidden_and_canonical_not_sent_to_agent": True}
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    records, inputs, preflight = [], [], []
    client = Client(args.port)
    client.login(args.platform.resolve(), "alice")
    report = {"status": "preflight", "started_at": datetime.now(timezone.utc).isoformat(),
              "manifest": manifest, "preflight": preflight, "records": records}

    def save():
        report["summary"] = summarize(records, len(rows))
        path = root / "comparison.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        temp.replace(path)

    for row in rows:
        name = row["task_id"].replace("/", "-")
        case = root / "heldout" / name
        case.mkdir(parents=True, exist_ok=True)
        checks = case / "checks"
        checks.mkdir(exist_ok=True)
        (checks / "test_hidden.py").write_text(suite(row, "test", "Heldout"))
        public = suite(row, "example_test", "Examples")
        blob = pasted_snapshot("app.py", row["prompt"] + row["buggy_solution"], public)
        for label, code in (("buggy", row["buggy_solution"]), ("canonical", row["canonical_solution"])):
            workspace = case / label
            init_workspace(pasted_snapshot("app.py", row["prompt"] + code), workspace)
            result = await run_suite(workspace, ["discover", "-s", "/checks", "-p", "test_hidden.py", "-v"], checks)
            preflight.append({"task_id": row["task_id"], "version": label, **result})
            runtime_timeout = result["exit"] in (124, 137, -9, -24) and "test_behavior" in result["log"]
            if (label == "canonical" and (result["exit"] != 0 or not result["count"])) or (
                    label == "buggy" and (result["exit"] == 0 or (not result["count"] and not runtime_timeout))):
                save()
                raise RuntimeError(f"Dataset label preflight failed: {name}/{label}; see comparison.json")
        inputs.append((row, case, blob, public))
    save()
    report["status"] = "evaluation"
    pending = []
    for index, (row, case, blob, public) in enumerate(inputs):
        arms = ("baseline", "self_test") if index % 2 == 0 else ("self_test", "baseline")
        for arm in arms:
            request = {"project": "paste", "filename": "app.py",
                       "code": row["prompt"] + row["buggy_solution"], "tests": public,
                       "issue": "Repair app.py to satisfy the function specification and its examples. "
                                "Preserve the public tests. Specification:\n" + row["instruction"],
                       "self_test": arm == "self_test", "request_key": uuid4().hex}
            task = await asyncio.to_thread(client.request, "tasks", request)
            pending.append((task["id"], arm, row, case, blob))
    save()
    try:
        while pending:
            for item in list(pending):
                key, arm, row, case, blob = item
                task = await asyncio.to_thread(client.request, "tasks/" + key)
                if task["state"] in ("queued", "running", "cancelling"):
                    continue
                pending.remove(item)
                with tempfile.TemporaryDirectory(dir=case, prefix="final-") as tmp:
                    workspace = Path(tmp)
                    init_workspace(blob, workspace)
                    if task["has_patch"]:
                        patch = client.http.open(client.base + "tasks/" + key + "/patch", timeout=10).read()
                        protected = apply_candidate(workspace, patch)
                        (case / f"{arm}.patch").write_bytes(patch)
                    else:
                        protected = True
                    hidden = await run_suite(workspace, ["discover", "-s", "/checks", "-p", "test_hidden.py", "-v"], case / "checks")
                record = {"task_id": row["task_id"], "arm": arm, "id": key,
                          "state": task["state"], "note": task["note"],
                          "seconds": task["finished"] - task["started"],
                          "verification": task["verification"] or {}, "original_tests_preserved": protected,
                          "hidden": hidden}
                test = record["verification"].get("self_test", {})
                if test.get("status") == "reproduced":
                    checks = case / (arm + "-generated")
                    checks.mkdir(exist_ok=True)
                    (checks / "test_reproduction.py").write_text(test["code"])
                    record["canonical_selftest"] = await reproduction_tests(case / "canonical", checks)
                records.append(record)
                print(json.dumps({"completed": len(records), "total": len(rows) * 2,
                                  "task": row["task_id"], "arm": arm, "hidden_passed": hidden["exit"] == 0}), flush=True)
                save()
            if pending:
                await asyncio.sleep(2)
        report["status"] = "complete"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        save()
        print(json.dumps(report["summary"], indent=2), flush=True)
    finally:
        for key, *_ in pending:
            await asyncio.to_thread(client.request, "tasks/" + key + "/cancel", {})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--platform", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    if not 1 <= args.limit <= 164:
        parser.error("limit must be 1..164")
    asyncio.run(main(args))
