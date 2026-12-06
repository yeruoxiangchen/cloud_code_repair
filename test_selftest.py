"""Frozen reproduction-test acceptance and model budget regressions."""

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from aiohttp import web, ClientSession
from aiohttp.test_utils import TestServer

from repair_engine import Engine, ModelBudgetExceeded
from repair_selftest import (digest_test, extract_first_code_block, generate_reproduction,
                             reproduction_tests, reproduced, validate_test)
from repair_snapshot import collect_patch, git, init_workspace, pasted_snapshot, verify
from repair_store import Store

BUG = "def add(a, b):\n    return a - b\n"
FIX = "def add(a, b):\n    return a + b\n"
TEST = """import unittest
from app import add
class Reproduction(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.blob = pasted_snapshot("app.py", BUG)
        init_workspace(self.blob, self.workspace)
        self.checks = self.root / "checks"
        self.checks.mkdir()
        (self.checks / "test_reproduction.py").write_text(TEST)
        self.reproduction = {"directory": str(self.checks), "sha256": digest_test(self.checks)}

    def patch(self, code=FIX):
        (self.workspace / "app.py").write_text(code)
        return collect_patch(self.workspace)

    async def test_no_original_tests_fail_before_pass_after_independent_replay(self):
        result = await verify(self.blob, self.patch(), self.root, False, self.reproduction)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["before"]["count"], 0)
        self.assertEqual(result["reproduction_before"]["failures"], 1)
        self.assertEqual(result["reproduction_after"]["exit"], 0)

    async def test_legacy_without_tests_remains_review(self):
        result = await verify(self.blob, self.patch(), self.root, False)
        self.assertFalse(result["passed"])

    async def test_import_error_zero_tests_skip_and_already_pass_are_rejected(self):
        candidates = [
            TEST.replace("from app", "from missing_module"),
            "import unittest\n",
            TEST.replace("def test_add", "@unittest.skip('skip')\n    def test_add"),
            TEST.replace("5)", "-1)"),
        ]
        for code in candidates:
            with self.subTest(code=code[:70]):
                (self.checks / "test_reproduction.py").write_text(code)
                self.assertFalse(reproduced(await reproduction_tests(self.workspace, self.checks)))

    async def test_exception_inside_project_is_a_valid_reproduction(self):
        (self.workspace / "app.py").write_text("def add(a, b):\n    return a + missing_value\n")
        result = await reproduction_tests(self.workspace, self.checks)
        self.assertEqual(result["project_errors"], 1, result)
        self.assertTrue(reproduced(result))

    async def test_exception_in_generated_test_is_rejected(self):
        (self.checks / "test_reproduction.py").write_text(TEST.replace("add(2, 3)", "missing_function(2, 3)"))
        result = await reproduction_tests(self.workspace, self.checks)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["project_errors"], 0)
        self.assertFalse(reproduced(result))

    async def test_test_timeout_is_distinct_from_import_timeout(self):
        prefix = "import unittest\nimport resource\nresource.setrlimit(resource.RLIMIT_CPU, (1, 1))\n"
        (self.checks / "test_reproduction.py").write_text(prefix + """class Timeout(unittest.TestCase):
    def test_hang(self):
        while True:
            pass
""")
        result = await reproduction_tests(self.workspace, self.checks)
        self.assertTrue(result["timed_out"], result)
        self.assertTrue(reproduced(result), result)
        (self.checks / "test_reproduction.py").write_text(prefix + "while True:\n    pass\n")
        imported = await reproduction_tests(self.workspace, self.checks)
        self.assertTrue(imported["timed_out"], imported)
        self.assertFalse(reproduced(imported))

    async def test_premature_process_exit_cannot_look_like_passing_tests(self):
        (self.checks / "test_reproduction.py").write_text("""import unittest
import os
class Premature(unittest.TestCase):
    def test_exit(self):
        os._exit(0)
""")
        result = await reproduction_tests(self.workspace, self.checks)
        self.assertEqual(result["exit"], 0)
        self.assertFalse(result["completed"])
        self.assertEqual(result["count"], 0)

    async def test_changed_frozen_test_rejected(self):
        (self.checks / "test_reproduction.py").write_text(TEST + "\n# changed\n")
        result = await verify(self.blob, self.patch(), self.root, False, self.reproduction)
        self.assertFalse(result["passed"])
        self.assertIn("冻结", result["note"])

    async def test_original_tests_cannot_be_modified_or_deleted(self):
        for operation in ("modify", "delete"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory(dir=self.root) as temp:
                target = Path(temp)
                blob = pasted_snapshot("app.py", BUG, TEST)
                init_workspace(blob, target)
                (target / "app.py").write_text(FIX)
                if operation == "modify":
                    (target / "test_app.py").write_text("# removed assertions\n")
                else:
                    (target / "test_app.py").unlink()
                result = await verify(blob, collect_patch(target), self.root, False, self.reproduction)
                self.assertFalse(result["passed"])
                self.assertIn("原有测试", result["note"])

    async def test_freeze_mount_is_read_only(self):
        (self.checks / "test_reproduction.py").write_text("""import unittest
class ReadOnly(unittest.TestCase):
    def test_frozen(self):
        with self.assertRaises(OSError):
            with open('/checks/test_reproduction.py', 'w') as stream:
                stream.write('changed')
""")
        checksum = digest_test(self.checks)
        result = await reproduction_tests(self.workspace, self.checks)
        self.assertEqual(result["exit"], 0, result)
        self.assertEqual(digest_test(self.checks), checksum)

    async def test_generation_retries_invalid_test_then_freezes_real_failure(self):
        complete = AsyncMock(side_effect=["```python\nthis is invalid(\n```", f"```python\n{TEST}```"])
        events = []
        result = await generate_reproduction({"issue": "add must sum"}, self.workspace,
                                              self.root / "generated", complete,
                                              lambda *event: events.append(event))
        self.assertEqual(result["status"], "reproduced")
        self.assertEqual(complete.await_count, 2)
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(digest_test(result["directory"]), result["sha256"])
        self.assertTrue(events)

    async def test_generation_filters_passing_tests_and_records_fallback(self):
        complete = AsyncMock(return_value=TEST.replace("5)", "-1)"))
        result = await generate_reproduction({"issue": "fix"}, self.workspace,
                                              self.root / "generated", complete, lambda *_: None)
        self.assertEqual(result["status"], "unreproduced")
        self.assertFalse((self.root / "generated/frozen").exists())

    async def test_review_reproduces_against_selected_parent(self):
        parent = self.patch()
        # Parent already fixes addition. New review asks for an exception on negative inputs.
        (self.checks / "test_reproduction.py").write_text("""import unittest
from app import add
class Review(unittest.TestCase):
    def test_negative(self):
        try:
            add(-1, 2)
        except ValueError:
            return
        self.fail('negative operands must be rejected')
""")
        self.reproduction["sha256"] = digest_test(self.checks)
        cumulative = self.patch("def add(a, b):\n    if a < 0 or b < 0:\n        raise ValueError('negative')\n    return a + b\n")
        result = await verify(self.blob, cumulative, self.root, False, self.reproduction, parent)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["reproduction_before"]["failures"], 1)


class InputTests(unittest.TestCase):
    def test_test_structure_and_code_extraction(self):
        self.assertEqual(extract_first_code_block(f"Explanation\n```python\n{TEST}```\n"), TEST)
        self.assertEqual(validate_test(TEST), TEST)
        fail_test = TEST.replace("self.assertEqual(add(2, 3), 5)", "self.fail('expected exception was not raised')")
        self.assertEqual(validate_test(fail_test), fail_test)
        for code in ("import unittest", "print('pass')", "x" * 17000):
            with self.assertRaises(ValueError):
                validate_test(code)
        with self.assertRaises(ValueError):
            validate_test(TEST + "    def test_unrelated_policy(self):\n        self.assertTrue(False)\n")

    def test_mode_idempotency_retry_and_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            store.db.execute("INSERT INTO users VALUES(1,'test','test')")
            request = uuid4().hex
            key = store.submit(1, "example", "fix", request, self_test=True)
            self.assertEqual(store.submit(1, "example", "fix", request, self_test=True), key)
            with self.assertRaises(ValueError):
                store.submit(1, "example", "fix", request, self_test=False)
            retry = store.submit(1, "example", "fix", uuid4().hex, parent=key)
            self.assertEqual(store.owned_task(1, retry)["self_test"], 1)
            for value in (1, "true", []):
                with self.assertRaises(ValueError):
                    store.submit(1, "example", "fix", uuid4().hex, self_test=value)
            store.db.execute("ALTER TABLE tasks DROP COLUMN self_test")
            store.db.close()
            migrated = Store(root)
            self.assertEqual(migrated.owned_task(1, key)["self_test"], 0)
            migrated.db.close()


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_test_generation_and_opencode_share_a_hard_call_limit(self):
        requests = []
        async def model(request):
            requests.append(await request.json())
            return web.json_response({"choices": [{"message": {"content": TEST}}],
                                      "usage": {"prompt_tokens": 8, "completion_tokens": 5}})
        app = web.Application()
        app.router.add_post("/v1/chat/completions", model)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        async with TestServer(app) as upstream:
            engine = Engine(Path(tmp.name), Path("/unused"), upstream.port, "key", max_model_calls=2)
            await engine.start()
            usage = {"model_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "model_seconds": 0.0}
            events = []
            publish = lambda *event: events.append(event)
            try:
                await engine.complete_test("generate", usage, publish)
                engine.tokens["test"] = (publish, asyncio.Semaphore(1), usage)
                bridge_app = web.Application()
                bridge_app.router.add_post("/v1/chat/completions", engine.forward_model)
                async with TestServer(bridge_app) as bridge, ClientSession() as client:
                    for expected in (200, 400):
                        async with client.post(bridge.make_url("/v1/chat/completions"),
                            json={"model": "qwen", "messages": [{"role": "user", "content": "fix"}]},
                            headers={"Authorization": "Bearer test"}) as res:
                            self.assertEqual(res.status, expected)
                            await res.read()
                self.assertEqual(len(requests), 2)
                self.assertEqual(usage["model_calls"], 2)
                self.assertEqual(usage["prompt_tokens"], 16)
                self.assertEqual(usage["completion_tokens"], 10)
                with self.assertRaises(ModelBudgetExceeded):
                    await engine.complete_test("extra", usage, publish)
                self.assertEqual(len(events), 4)
            finally:
                await engine.close()


if __name__ == "__main__":
    unittest.main()
