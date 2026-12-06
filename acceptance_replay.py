"""Independently check both conflicting fixes and correlate native inference slots."""

import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

from repair_snapshot import git, init_workspace, run_suite

NEGATIVE_TESTS = {
    "alice": """self.assertEqual(billed_tokens([("a", -4), ("a", 10), ("b", 1)]), -3)""",
    "bob": """with self.assertRaises(ValueError):\n            billed_tokens([("a", 1), ("a", -4)])""",
}


async def main():
    directory = Path(sys.argv[1]).resolve()
    path = directory / "acceptance.json"
    report = json.loads(path.read_text())
    db = sqlite3.connect(directory / "platform/workbench.sqlite3")
    db.row_factory = sqlite3.Row
    jobs, hashes, checks = {}, {}, {}
    for name, requirement in NEGATIVE_TESTS.items():
        job = db.execute("SELECT * FROM tasks WHERE id=?", (report["tasks"][name],)).fetchone()
        jobs[name] = job
        archive = db.execute(
            "SELECT archive FROM projects WHERE id=? AND owner=?", (job["project"], job["owner"])
        ).fetchone()[0]
        for candidate in ("baseline", "alice", "bob"):
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                folder = Path(tmp)
                init_workspace(archive, folder)
                if candidate == "baseline":
                    hashes[name] = git(folder, "rev-parse", "HEAD^{tree}").decode().strip()
                    assert hashes[name] == json.loads(job["verification"])["input_tree"]
                (folder / "test_business_policy.py").write_text(
                    "import unittest\nfrom usage import billed_tokens\n\n"
                    "class PrivateBusinessPolicy(unittest.TestCase):\n"
                    "    def test_negative_receipt(self):\n        " + requirement + "\n"
                )
                if candidate != "baseline":
                    git(
                        folder,
                        "apply",
                        "--binary",
                        "-",
                        data=(directory / (candidate + ".patch")).read_bytes(),
                    )
                checks[name + "/" + candidate] = await run_suite(folder, ["discover", "-v"])
    for owner in ("alice", "bob"):
        assert checks[owner + "/baseline"]["exit"] == 1
        assert checks[owner + "/" + owner]["exit"] == 0
        other = "alice" if owner == "bob" else "bob"
        assert checks[owner + "/" + other]["exit"] == 1
    # source equality is based on file content; ZIP packaging timestamps can differ.
    assert jobs["alice"]["owner"] != jobs["bob"]["owner"]
    assert hashes["alice"] == hashes["bob"]
    overlap = min(j["finished"] for j in jobs.values()) - max(j["started"] for j in jobs.values())
    assert overlap > 0
    model_proof = []
    for sample in report["two_slot_samples"]:
        clock = sample["time"]
        rows = db.execute(
            "SELECT task FROM model_calls WHERE started<=? AND finished>=?", (clock, clock)
        ).fetchall()
        ids = [r["task"] for r in rows]
        if len(ids) == 2 and set(ids) == {j["id"] for j in jobs.values()}:
            model_proof.append({**sample, "tasks": sorted(ids)})
    assert model_proof, (
        "no sample has both native slots processing with exactly one request from each job"
    )
    report.update(
        state="passed",
        identical_input_git_tree=hashes["alice"],
        task_overlap_s=round(overlap, 3),
        simultaneous_model_samples=len(model_proof),
        first_model_overlap=model_proof[0],
        independent_business_tests=checks,
    )
    report["checks"].extend(
        [
            "相同 Git 输入树上两个补丁各自通过自己的独立业务断言，交换后都失败",
            "模型原生 /slots 与两个独立任务的请求区间同时匹配",
        ]
    )
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"PASS: {overlap:.2f}s task overlap; {len(model_proof)} matched dual-slot samples; {path}")


if __name__ == "__main__":
    asyncio.run(main())
