"""Exercise the uploaded-repository test tool and independent patch acceptance."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from repair_engine import Engine
from repair_snapshot import (collect_patch, init_workspace, pasted_snapshot, project_framework,
                             project_tests, run_suite, verify)


BUG = "def billed_tokens(rows):\n    return sum(value for key, value in rows)\n"
FIX = ("def billed_tokens(rows):\n    first = {}\n    for key, value in rows:\n"
       "        first.setdefault(key, value)\n    return sum(first.values())\n")
TESTS = """from usage import billed_tokens

def test_replayed_receipt():
    assert billed_tokens([('a', 4), ('b', 3), ('a', 4)]) == 7

def test_distinct_receipts():
    assert billed_tokens([('a', 4), ('b', 4)]) == 8
"""


class RepositoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "work"
        self.blob = pasted_snapshot("usage.py", BUG, TESTS)
        init_workspace(self.blob, self.workspace)

    async def test_targeted_failure_and_full_independent_replay(self):
        target = "test_usage.py::test_replayed_receipt"
        result = await project_tests(self.workspace, False, selector=target)
        self.assertEqual(("pytest", "tests_failed", 1), (result["framework"], result["status"], result["count"]), result)
        self.assertEqual(target, result["diagnostics"][0]["nodeid"])
        self.assertIn("11 == 7", result["log"])
        (self.workspace / "usage.py").write_text(FIX)
        replay = await verify(self.blob, collect_patch(self.workspace), self.root, False)
        self.assertTrue(replay["passed"], replay)
        self.assertEqual((2, 1, 2, 0), (replay["before"]["count"], replay["before"]["failures"],
                                        replay["after"]["count"], replay["after"]["failures"]))

    async def test_skipping_the_failed_case_is_not_a_fix(self):
        (self.workspace / "usage.py").write_text(
            "import pytest\n" + BUG.replace("    return", '    if len(rows) == 3: pytest.skip("skipped")\n    return'))
        replay = await verify(self.blob, collect_patch(self.workspace), self.root, False)
        self.assertEqual(0, replay["after"]["exit"], replay)
        self.assertFalse(replay["passed"])

    async def test_patch_cannot_change_discovery_to_earn_a_pass(self):
        (self.workspace / "usage.py").write_text(FIX)
        (self.workspace / "pytest.ini").write_text("[pytest]\naddopts = -k distinct\n")
        replay = await verify(self.blob, collect_patch(self.workspace), self.root, False)
        self.assertFalse(replay["passed"])
        self.assertIn("收集配置", replay["note"])

    async def test_collection_missing_dependencies_and_empty_suite(self):
        test = self.workspace / "test_usage.py"
        (self.workspace / "pytest.ini").touch()
        for contents, expected in [("", "no_tests"), ("def test_broken(:\n", "collection_error"),
                                   ("import missing_repair_test_dependency\n", "dependency_error")]:
            with self.subTest(expected=expected):
                test.write_text(contents)
                result = await project_tests(self.workspace, False)
                self.assertEqual((expected, 0), (result["status"], result["count"]), result)
                self.assertNotEqual(0, result["exit"])

    async def test_custom_discovery_and_frozen_unittest_share_coverage(self):
        (self.workspace / "usage.py").write_text(FIX)
        (self.workspace / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\ntestpaths=["cases"]\npython_files=["scenario_*.py"]\n')
        cases = self.workspace / "cases"
        cases.mkdir()
        (self.workspace / "test_usage.py").rename(cases / "scenario_usage.py")
        checks = self.root / "checks"
        checks.mkdir()
        (checks / "test_usage.py").write_text(
            "import unittest\nfrom usage import billed_tokens\nclass Frozen(unittest.TestCase):\n"
            "    def test_empty(self): self.assertEqual(billed_tokens([]), 0)\n")
        result = await run_suite(self.workspace, [], checks, bundle=True, measure=True)
        self.assertEqual(("pytest", 0, 3), (result["framework"], result["exit"], result["count"]), result)
        self.assertIn("usage.py", result["coverage"]["files"])

    async def test_unittest_target_and_invalid_selectors(self):
        (self.workspace / "test_usage.py").write_text(
            "import unittest\nclass Receipt(unittest.TestCase):\n    def test_one(self): self.assertTrue(True)\n")
        self.assertEqual("unittest", project_framework(self.workspace))
        result = await project_tests(self.workspace, False, selector="test_usage.Receipt.test_one")
        self.assertEqual(("passed", 1), (result["status"], result["count"]), result)
        (self.workspace / "tests").mkdir()
        (self.workspace / "test_usage.py").rename(self.workspace / "tests/test_usage.py")
        result = await project_tests(self.workspace, True, selector="test_usage.Receipt.test_one")
        self.assertEqual(("passed", 1), (result["status"], result["count"]), result)
        for selector in ("../outside.py", "/tmp/test.py", "-k", "@args", ["test_usage.py"]):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                await project_tests(self.workspace, False, framework="pytest", selector=selector)


class OpenCodeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_tool_and_independent_replay(self):
        binary = Path(os.environ.get("REPAIR_OPENCODE_BIN", "/data/zjr/cloud_code_repair/bin/opencode"))
        if not binary.is_file():
            self.skipTest("Set REPAIR_OPENCODE_BIN to test the installed OpenCode agent")
        selector = "test_usage.py::test_replayed_receipt"
        file = "/work/usage.py"
        target = {"target": "usage.py::billed_tokens"}
        source = BUG + "\ndef settle(rows):\n    return billed_tokens(rows)\n" + "".join(
            f"# fixture marker {line:03d} for the bounded source reader\n" for line in range(7, 219))
        calls = [("run_tests", {"selector": ""}), ("grep", {"pattern": "fixture marker", "include": "usage.py"}),
                 ("read", {"filePath": file, "limit": 500}),
                 ("read", {"filePath": file, "offset": 95}), ("inspect_code", target),
                 ("edit", {"filePath": "/work/usage.py", "oldString": BUG.strip(), "newString": FIX.strip()}),
                 ("inspect_code", target),
                 ("run_tests", {"selector": selector}), ("run_tests", {"selector": ""})]
        observations, tool_lists = [], []

        async def model(request):
            body = await request.json()
            available = [t["function"]["name"] for t in body.get("tools", [])]
            message = {"role": "assistant", "content": "Finished"}
            reason = "stop"
            if "read" in available:
                tool_lists.append(available)
                replies = [m for m in body["messages"] if m["role"] == "tool"]
                if replies:
                    observations.append(replies[-1]["content"])
                if len(replies) < len(calls):
                    name, args = calls[len(replies)]
                    message = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"call{len(replies)}",
                               "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
                    reason = "tool_calls"
            metadata = {"id": "repair-test", "created": 1, "model": "qwen"}
            if not body.get("stream"):
                return web.json_response({**metadata, "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": reason}]})
            chunks = [{"index": 0, "delta": message, "finish_reason": None},
                      {"index": 0, "delta": {}, "finish_reason": reason}]
            events = ["data: " + json.dumps({**metadata, "object": "chat.completion.chunk", "choices": [c]})
                      for c in chunks]
            return web.Response(text="\n\n".join([*events, "data: [DONE]", ""]), content_type="text/event-stream")

        app = web.Application()
        app.router.add_post("/v1/chat/completions", model)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            async with TestServer(app) as server:
                engine = Engine(folder, binary, server.port, "fixture", read_policy="related")
                await engine.start()
                try:
                    result = await engine.run({"issue": "Fix duplicate receipt billing", "demo": False},
                                              pasted_snapshot("usage.py", source, TESTS), b"", folder / "job",
                                              lambda *_: None)
                finally:
                    await engine.close()
        self.assertTrue(tool_lists)
        self.assertIn("run_tests", tool_lists[0])
        self.assertIn("inspect_code", tool_lists[0])
        self.assertEqual("passed", result["state"], (result["note"], observations))
        self.assertEqual(20, observations[1].count("/work/usage.py:"))
        self.assertNotIn("fixture marker", observations[1])
        self.assertIn("100: # fixture marker", observations[2])
        self.assertIn("offset=101", observations[2])
        self.assertIn("95: # fixture marker", observations[3])
        self.assertIn("offset=195", observations[3])
        self.assertIn("Target · billed_tokens", observations[4])
        self.assertIn("Caller · settle", observations[4])
        self.assertIn("Related test · test_", observations[4])
        self.assertIn("first.setdefault", observations[6])
        self.assertNotIn("sum(value for key, value in rows)", observations[6])
        self.assertGreater(sum(x.get("duplicate_lines", 0) for x in result["verification"]["context"]["observations"]), 0)
        reports = []
        for output in observations:
            if isinstance(output, str) and output.startswith("{"):
                data = json.loads(output)
                if data.get("framework") == "pytest":
                    reports.append((data["status"], data["count"]))
        self.assertEqual([("tests_failed", 2), ("passed", 1), ("passed", 2)], reports, observations)
        self.assertEqual(2, result["verification"]["after"]["count"])
