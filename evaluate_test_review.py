"""Evaluate assertion admission on frozen supplements, without regenerating repairs."""
import argparse
import asyncio
import json
from pathlib import Path
import time

import aiohttp
import pyarrow.parquet as pq

from quality_cases import custom_cases
from repair_engine import Engine
from repair_quality import all_passed
from repair_selftest import reproduced
from repair_snapshot import init_workspace, pasted_snapshot, run_suite
from repair_test_review import contract_sources, read_review, review_prompt


async def main(args):
    frozen = [
        ("django__django-15789", 1, "hold"),
        ("django__django-15790", 2, "hold"),
        ("sympy__sympy-13971", 1, "supported"),
        ("pytest-dev__pytest-5227", 1, "supported"),
    ]
    tasks = {row["instance_id"]: row["problem_statement"] for row in
             pq.read_table(args.dataset, columns=["instance_id", "problem_statement"]).to_pylist()}
    cases = []
    for uid, number, label in frozen:
        folder = args.pilot / "evaluation/cases" / uid
        code = (folder / f"quality-checks/test_quality_{number:02d}.py").read_text()
        cases.append((uid, tasks[uid], folder / "original", code, label, {}))
    contracts = {case["id"]: case for case in custom_cases()}
    for uid, contract, expr, verdict in [
        ("inclusive_boundary", "business_shipping", "fee(100), 0", "supported"),
        ("zero_timeout", "solution_timeout", "Solution().resolveTimeout(0, 9), 0", "supported"),
        ("preserved_timeout", "solution_timeout", "Solution().resolveTimeout(12, 9), 12", "supported"),
        ("invented_discount", "business_shipping", "fee(50), 5", "hold"),
    ]:
        case = contracts[contract]
        workspace = args.output / uid
        workspace.mkdir()
        init_workspace(pasted_snapshot("app.py", case["source"]), workspace)
        checks = args.output / (uid + "-test")
        checks.mkdir()
        imp = "from app import " + ("fee" if contract == "business_shipping" else "Solution")
        code = f"import unittest\n{imp}\nclass Check(unittest.TestCase):\n    def test_case(self):\n        self.assertEqual({expr})\n"
        (checks / "test_case.py").write_text(code)
        command = ["discover", "-s", "/checks", "-v"]
        before = await run_suite(workspace, command, checks)
        (workspace / "app.py").write_text(case["canonical"])
        fixed = await run_suite(workspace, command, checks)
        if not (all_passed(before) or reproduced(before)) or not (all_passed(fixed) or reproduced(fixed)):
            raise RuntimeError(f"Fixture execution error: {uid}, {before}, {fixed}")
        outcomes = {"before_pass": all_passed(before), "fixed_pass": all_passed(fixed)}
        expected_before = uid == "preserved_timeout"
        if outcomes != {"before_pass": expected_before, "fixed_pass": verdict == "supported"}:
            raise RuntimeError(f"Fixture does not implement expected contrast: {uid}, {outcomes}")
        cases.append((uid, case["issue"], workspace, code, verdict, outcomes))
    usage = dict(model_calls=0, prompt_tokens=0, completion_tokens=0, model_seconds=0)
    engine = Engine(args.output, None, args.port, args.key.read_text().strip())
    results = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=240), trust_env=False) as client:
        engine.client = client
        for uid, issue, workspace, code, label, outcomes in cases:
            started = time.monotonic()
            sources = contract_sources({"issue": issue}, workspace, code)
            answer = await engine.complete_test(review_prompt(code, sources), usage, lambda *_: None)
            decision = read_review(answer, code, sources)
            results.append({"id": uid, "label": label, "review": decision, "match": decision["verdict"] == label,
                            "fixture": outcomes, "seconds": time.monotonic() - started})
            (args.output / f"{uid}-review.json").write_text(json.dumps(
                {"code": code, "sources": sources, "response": answer}, ensure_ascii=False, indent=2))
            (args.output / "report.json").write_text(json.dumps(
                {"cases": results, "usage": usage}, ensure_ascii=False, indent=2))
            print(uid, label, decision["verdict"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--pilot", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--key", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
