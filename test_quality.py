"""Actual coverage.py/mutmut checks for feedback-driven test strengthening."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from repair_quality import (assess, check_manifest, gaps, improvement, mutation_bank,
                            strengthen, targets_for_patch, verify_strengthened)
from repair_test_review import contract_sources, read_review
from repair_snapshot import collect_patch, git, init_workspace, pasted_snapshot, run_suite
from repair_store import Store

ORIGINAL = "def fee(amount):\n    return 10\n"
CORRECT = "def fee(amount):\n    if amount >= 100:\n        return 0\n    return 10\n"
BASE = """import unittest
from app import fee
class Reproduction(unittest.TestCase):
    def test_fee(self):
        self.assertEqual(fee(150), 0)
"""


def case(amount, expected):
    return f"""import unittest
from app import fee
class Additional(unittest.TestCase):
    def test_boundary(self):
        self.assertEqual(fee({amount}), {expected})
"""


def supported(passage="E1"):
    return json.dumps({"verdict": "supported", "reason": "Explicit fee rule",
                       "evidence": [{"lines": [5], "passage": passage,
                                     "why": "Apply the inclusive threshold to the supplied amount."}]})


class QualityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.blob = pasted_snapshot("app.py", ORIGINAL)
        init_workspace(self.blob, self.workspace)
        (self.workspace / "app.py").write_text(CORRECT)
        self.patch = collect_patch(self.workspace)
        self.checks = self.root / "checks"
        self.checks.mkdir()
        (self.checks / "test_reproduction.py").write_text(BASE)
        self.job = {"issue": "Shipping fee is zero for amount >= 100, otherwise 10. Preserve this exact boundary."}

    async def test_real_coverage_and_mutmut_expose_missing_else_and_boundary(self):
        targets = targets_for_patch(self.workspace)
        before, bank = await assess(self.workspace, self.checks, self.root / "before", targets)
        self.assertEqual(before["coverage"]["branch_coverage"], .5, before)
        self.assertEqual(before["mutation"]["killed"], 1)
        self.assertEqual(before["mutation"]["total"], 4)
        self.assertTrue(any(">= 100" in m["diff"] and "> 100" in m["diff"] for m in bank["bank"]))
        (self.checks / "test_quality_01.py").write_text(case(50, 10))
        half, _ = await assess(self.workspace, self.checks, self.root / "half", targets, bank)
        self.assertEqual(half["coverage"]["branch_coverage"], 1)
        self.assertEqual(half["mutation"]["score"], .5)
        (self.checks / "test_quality_02.py").write_text(case(100, 0))
        after, _ = await assess(self.workspace, self.checks, self.root / "after", targets, bank)
        self.assertEqual(after["mutation"]["score"], 1)
        self.assertTrue(improvement(before, after))
        self.assertEqual([m["id"] for m in before["mutants"]], [m["id"] for m in after["mutants"]])
        self.assertEqual((self.workspace / "app.py").read_text(), CORRECT)

    async def test_feedback_drives_two_distinct_useful_tests_and_independent_replay(self):
        complete = AsyncMock(side_effect=[case(50, 10), supported(),
                                          case(100, 0), supported()])
        events = []
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality", complete,
                                  lambda *event: events.append(event))
        self.assertEqual(result["status"], "improved", result)
        self.assertEqual(len(result["supplements"]), 2)
        self.assertEqual(result["after"]["mutation"]["score"], 1)
        self.assertIn("Surviving mutation examples", complete.call_args_list[0].args[0])
        self.assertIn("test_quality_01.py", complete.call_args_list[2].args[0])
        replay = await verify_strengthened(self.blob, self.patch, self.checks, check_manifest(self.checks), self.root)
        self.assertTrue(replay["passed"], replay)
        self.assertEqual(replay["tests"]["count"], 3)

    async def test_duplicate_tests_rejected_without_inflating_quality(self):
        complete = AsyncMock(return_value=case(150, 0))
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality", complete, lambda *_: None)
        self.assertEqual(result["status"], "no_gain")
        self.assertEqual(result["supplements"], [])
        self.assertEqual(complete.await_count, 2)
        self.assertEqual(len(list(self.checks.glob("test*.py"))), 1)

    async def test_invalid_import_rejected_then_useful_test_accepted(self):
        complete = AsyncMock(side_effect=[case(50, 10).replace("from app", "from missing_module"), case(100, 0), supported()])
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality", complete, lambda *_: None)
        self.assertFalse(result["rounds"][0]["accepted"])
        self.assertEqual(len(result["supplements"]), 1)
        self.assertEqual(result["status"], "improved")

    async def test_new_real_failure_frozen_and_returned_for_repair(self):
        (self.workspace / "app.py").write_text(CORRECT.replace(">=", ">"))
        collect_patch(self.workspace)
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality",
                                  AsyncMock(side_effect=[case(100, 0), supported()]), lambda *_: None)
        self.assertEqual(result["status"], "repair_required", result)
        self.assertGreater(result["failure"]["failures"], 0)
        self.assertTrue((self.checks / "test_quality_01.py").is_file())
        (self.workspace / "app.py").write_text(CORRECT)
        patch = collect_patch(self.workspace)
        result = await verify_strengthened(self.blob, patch, self.checks, check_manifest(self.checks), self.root)
        self.assertTrue(result["passed"], result)

    async def test_unsupported_failure_is_saved_for_review_without_requesting_repair(self):
        hold = json.dumps({"verdict": "hold", "reason": "No special discount for 50."})
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality",
                                  AsyncMock(side_effect=[case(50, 5), hold]), lambda *_: None, max_rounds=1)
        self.assertEqual(result["status"], "pending_review", result)
        self.assertEqual(result["supplements"], [])
        self.assertEqual(set(check_manifest(self.checks)), {"test_reproduction.py"})
        self.assertTrue((self.root / "quality/round-1/contract-review.json").is_file())

    async def test_measured_gain_with_untraceable_citation_is_not_frozen(self):
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality",
                                  AsyncMock(side_effect=[case(50, 10), supported("E9999")]),
                                  lambda *_: None, max_rounds=1)
        self.assertIn("assessment", result["rounds"][0])
        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["after"], result["before"])
        self.assertEqual(result["supplements"], [])

    async def test_strong_suite_stops_before_another_model_call(self):
        (self.checks / "test_quality_01.py").write_text(case(50, 10))
        (self.checks / "test_quality_02.py").write_text(case(100, 0))
        complete = AsyncMock()
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality", complete, lambda *_: None)
        self.assertEqual(result["status"], "adequate")
        complete.assert_not_awaited()

    async def test_real_slow_baseline_sets_a_sufficient_mutant_deadline(self):
        (self.workspace / "app.py").write_text(
            CORRECT.replace("    if amount", "    import time\n    time.sleep(3.2)\n    if amount"))
        collect_patch(self.workspace)
        targets = targets_for_patch(self.workspace)
        folder = self.root / "slow-mutations"
        folder.mkdir()
        # The same delay is present in both versions; only the business
        # boundary changes. This must exercise the suite rather than time out.
        mutant = (self.workspace / "app.py").read_text().replace(">= 100", ">= 101")
        bank = {"bank": [{"id": "slow-boundary", "path": "app.py", "line": 4,
                           "source": mutant, "diff": "boundary 100 -> 101; shared 3.2s fixture"}],
                "generated": 1, "errors": [], "invalid": 0}
        result, _ = await assess(self.workspace, self.checks, folder / "assessment", targets, bank)
        self.assertEqual(result["mutation"]["timeout"], 0, result)
        self.assertEqual(result["mutation"]["killed"] + result["mutation"]["survived"], 1, result)
        self.assertGreater(result["execution_limits"]["wall_seconds"], 3.2)

    async def test_all_timed_out_mutants_never_claim_adequate_testing(self):
        measured = {"status": "measured", "coverage": {"lines_total": 1, "lines_covered": 1,
                    "branches_total": 0, "branches_covered": 0},
                    "mutants": [{"id": "timeout", "status": "timeout"}],
                    "mutation": {"timeout": 1, "invalid": 0, "not_run": 0, "score": None}}
        complete = AsyncMock()
        with patch("repair_quality.assess", new=AsyncMock(return_value=(measured, {"bank": []}))):
            result = await strengthen(self.job, self.workspace, self.checks, self.root / "incomplete",
                                      complete, lambda *_: None)
        self.assertEqual(result["status"], "measurement_incomplete")
        self.assertFalse(result["mutation_measurement_complete"])
        complete.assert_not_awaited()

    async def test_manifest_tampering_rejected(self):
        manifest = check_manifest(self.checks)
        (self.checks / "test_reproduction.py").write_text(BASE + "\n# changed")
        result = await verify_strengthened(self.blob, self.patch, self.checks, manifest, self.root)
        self.assertFalse(result["passed"])

    async def test_skipped_supplement_cannot_pass_final_replay(self):
        code = case(100,0).replace("    def test_boundary", "    @unittest.skip('not exercised')\n    def test_boundary")
        (self.checks / "test_quality_01.py").write_text(code)
        result = await verify_strengthened(self.blob,self.patch,self.checks,check_manifest(self.checks),self.root)
        self.assertFalse(result["passed"])
        self.assertEqual(result["generated_tests"]["skipped"],1)

    async def test_mutation_budget_is_bounded_and_original_source_is_unchanged(self):
        folder = self.root / "generation"
        folder.mkdir()
        bank = await mutation_bank(self.workspace, targets_for_patch(self.workspace), folder, limit=2)
        self.assertEqual(len(bank["bank"]), 2)
        self.assertEqual(bank["generated"], 4)
        self.assertEqual((self.workspace / "app.py").read_text(), CORRECT)

    async def test_original_test_filename_can_match_generated_filename(self):
        (self.workspace / "test_reproduction.py").write_text(BASE)
        result = await run_suite(self.workspace, [], self.checks, bundle=True, measure=True)
        self.assertEqual(result["exit"], 0, result)
        self.assertEqual(result["count"], 2)

    async def test_model_budget_exhaustion_preserves_already_measured_results(self):
        from repair_quality import QualityBudgetExhausted
        result = await strengthen(self.job, self.workspace, self.checks, self.root / "quality",
                                  AsyncMock(side_effect=QualityBudgetExhausted("budget")), lambda *_: None)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["before"], result["after"])


class ReviewEvidenceTests(unittest.TestCase):
    def test_evidence_comes_from_original_docs_even_after_local_edits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            init_workspace(pasted_snapshot("app.py", ORIGINAL), root)
            readme = root / "README.md"
            readme.write_text("fee is zero at the inclusive threshold.")
            git(root, "add", "README.md")
            git(root, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                "commit", "-qm", "Original documented contract")
            readme.write_text("fee always costs 99.")
            sources = contract_sources({"issue": "Fix shipping."}, root, case(100, 0))
            self.assertEqual(sources["HEAD:README.md"], "fee is zero at the inclusive threshold.")
            self.assertIn("import:app:fee", sources)

    def test_citation_must_cover_every_assertion_and_justify_behavior(self):
        code = case(100, 0) + "        assert fee(99) == 10\n"
        sources = {"issue": "The fee is zero from 100.", "import:app:fee": "app.py contains fee."}
        self.assertEqual(read_review(supported(), code, sources)["verdict"], "hold")
        self.assertEqual(read_review(supported("E2"), case(100, 0), sources)["verdict"], "hold")
        valid = read_review("discarded analysis</think>:\n" + supported(), case(100, 0), sources)
        self.assertEqual(valid["evidence"][0]["quote"], sources["issue"])


class QualityModeTests(unittest.TestCase):
    def test_default_control_retry_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            self.addCleanup(store.db.close)
            store.db.execute("INSERT INTO users VALUES(1,'test','test')")
            request = uuid4().hex
            first = store.submit(1, "example", "fix", request, self_test=True)
            self.assertEqual(store.owned_task(1, first)["test_quality"], 1)
            retry = store.submit(1, "example", "fix", uuid4().hex, parent=first)
            self.assertEqual(store.owned_task(1, retry)["test_quality"], 1)
            control = store.submit(1, "example", "fix", uuid4().hex, self_test=True, test_quality=False)
            self.assertEqual(store.owned_task(1, control)["test_quality"], 0)
            with self.assertRaises(ValueError):
                store.submit(1, "example", "fix", request, self_test=True, test_quality=False)
            with self.assertRaises(ValueError):
                store.submit(1, "example", "fix", uuid4().hex, self_test=False, test_quality=True)


class RepairFeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def run_feedback_case(self, repair_changes_source):
        from repair_engine import Engine
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            engine = Engine(root, Path("/unused"), 0, "unused", context_policy="baseline")
            engine.complete_test = AsyncMock(side_effect=[BASE, case(100,0), supported()])
            calls = []
            async def execute(job, workspace, folder, publish, usage, reproduction):
                calls.append(job)
                content = CORRECT if len(calls)>1 and repair_changes_source else CORRECT.replace(">=", ">")
                (workspace / "app.py").write_text(content)
                return "candidate"
            engine.execute_agent = execute
            result = await engine.run({"issue":"fee(amount) is 0 for amount >= 100, else 10.",
                "demo":False,"self_test":True,"test_quality":True},
                pasted_snapshot("app.py",ORIGINAL),b"",root/'job',lambda *_:None)
            self.assertEqual(len(calls),2)
            self.assertIn('quality_feedback',calls[1])
            return result

    async def test_generated_failure_returns_to_repair_then_passes_fresh_replay(self):
        result = await self.run_feedback_case(True)
        self.assertEqual(result['state'],'passed',result)
        self.assertEqual(result['verification']['test_quality']['status'],'repaired')
        self.assertTrue(result['verification']['test_quality']['source_changed'])
        self.assertTrue(result['verification']['test_quality']['independent_replay']['passed'])

    async def test_unchanged_patch_cannot_hide_a_failing_supplement(self):
        result = await self.run_feedback_case(False)
        self.assertEqual(result['state'],'review')
        self.assertFalse(result['verification']['test_quality']['source_changed'])
        self.assertFalse(result['verification']['test_quality']['independent_replay']['passed'])


if __name__ == "__main__":
    unittest.main()
