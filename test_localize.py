import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from repair_engine import Engine
from repair_localize import locate
from repair_snapshot import pasted_snapshot


class LocationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def test_failing_test_leads_to_its_callee(self):
        self.write("src/a.py", "def refresh_profile():\n    return 1\n")
        self.write("src/z.py", "def billed_tokens(rows):\n    return len(rows)\n")
        self.write("tests/test_api.py",
                   "def test_profile():\n    assert refresh_profile() == 1\n\n"
                   "def test_replayed_receipt():\n    assert billed_tokens([]) == 0\n")
        for issue in ('File "/work/tests/test_api.py", line 5', "test_replayed_receipt failed"):
            with self.subTest(issue=issue):
                found = locate(self.root, issue)
                self.assertEqual(("src/z.py", "billed_tokens"), (found[0].path, found[0].symbol))
                self.assertNotIn("src/a.py", [item.path for item in found])
                self.assertEqual("test_replayed_receipt", found[-1].symbol)

    def test_traceback_and_new_side_line_use_current_source(self):
        self.write("lib/ledger.py", "class Ledger:\n    def load(self):\n        return 1\n"
                   "    async def flush(self):\n        return 2\n")
        self.write("a.py", "def load():\n    return 0\n")
        frame = locate(self.root, 'File "C:\\work\\lib\\ledger.py", line 5')
        self.assertEqual(("lib/ledger.py", "Ledger.flush", 5), (frame[0].path, frame[0].symbol, frame[0].line))
        review = {"file": "lib/ledger.py", "line": 5, "comment": "load", "side": "new"}
        self.assertEqual("Ledger.flush", locate(self.root, "", review)[0].symbol)
        self.assertEqual("Ledger.load", locate(self.root, "", {**review, "side": "old"})[0].symbol)

    def test_generic_helper_in_test_module_cannot_implicate_its_unrelated_callees(self):
        self.write("src/billing.py", "def charge(rows):\n    return retry(rows)\n")
        self.write("src/profile.py", "def refresh_profile():\n    return 1\n")
        self.write("tests/test_profile.py", "def retry(value):\n    return value\n\n"
                   "def test_profile():\n    assert refresh_profile() == 1\n")
        sources = [item.path for item in locate(self.root, "retry") if not item.is_test]
        self.assertEqual(["src/billing.py"], sources)

    def test_keyword_ranking_and_no_clue_fallback(self):
        for i in range(8):
            self.write(f"a{i}.py", '"""unrelated infrastructure"""\n')
        self.write("z/usage.py", 'def billed_tokens(rows):\n    """Rows carry request_id."""\n    return len(rows)\n')
        self.write("tests/test_pricing.py", "def test_fee():\n    assert billed_tokens([]) == 0\n")
        found = locate(self.root, "重复的 request_id 被计费两次")
        self.assertEqual(["z/usage.py", "tests/test_pricing.py"], [item.path for item in found])
        self.assertIn("billed_tokens", found[0].snippet)
        self.assertEqual([], locate(self.root, "重复计费"))

    def test_syntax_error_retains_line_and_symlinks_are_skipped(self):
        with tempfile.TemporaryDirectory() as other:
            external = Path(other) / "outside.py"
            external.write_text("def outside(): pass\n")
            (self.root / "outside.py").symlink_to(external)
            self.write("broken.py", "def compute(:\n    pass\n")
            found = locate(self.root, "outside.py and broken.py:1")
        self.assertEqual([("broken.py", "<module>", 1)], [(item.path, item.symbol, item.line) for item in found])
        self.assertIn("1: def compute(", found[0].snippet)


class RunnerLocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reproduction_and_opencode_receive_locations_from_parent_worktree(self):
        repair_prompts = []

        async def opencode(request):
            if request.path == "/provider":
                return web.json_response({"connected": ["localrepair"]})
            if request.path == "/event":
                return web.Response(text="data: {}\n\n")
            if request.path == "/session":
                return web.json_response({"id": "session"})
            if request.method == "POST":
                message = await request.json()
                repair_prompts.append(message["parts"][0]["text"])
                return web.json_response({"parts": [{"type": "text", "text": "done"}]})
            return web.json_response([])

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", opencode)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = Engine(root, None, 0, "", context_policy="baseline")
            engine.complete_test = AsyncMock(return_value="No test supplied")
            blob = pasted_snapshot("usage.py", "def previous_name(rows):\n    return len(rows)\n")
            parent = (b"diff --git a/usage.py b/usage.py\n--- a/usage.py\n+++ b/usage.py\n"
                      b"@@ -1,2 +1,2 @@\n-def previous_name(rows):\n+def billed_tokens(rows):\n     return len(rows)\n")
            events = []
            def publish(kind, text):
                events.append((kind, text))
            async with TestClient(TestServer(app)) as client:
                async def execute(job, workspace, folder, publish, usage, reproduction):
                    return await engine.run_agent(client, SimpleNamespace(returncode=None), job, publish, reproduction)
                engine.execute_agent = execute
                with patch("repair_engine.verify", new=AsyncMock(return_value={"passed": False, "note": "test"})):
                    task = {"issue": "billed_tokens 计费错误", "self_test": True, "demo": False}
                    await engine.run(task, blob, parent, root / "first", publish)
                    prompt = engine.complete_test.await_args.args[0]
                    self.assertIn("1: def billed_tokens(rows):", prompt)
                    self.assertNotIn("previous_name", prompt)
                    self.assertTrue(any("usage.py:1 · billed_tokens" in text for _, text in events))
                    self.assertIn("usage.py:1 · billed_tokens", repair_prompts[-1])

                    await engine.run({**task, "self_test": False}, blob, parent, root / "second", publish)
                    self.assertIn("usage.py:1 · billed_tokens", repair_prompts[-1])

                    await engine.run({**task, "issue": "重复计费"}, blob, b"", root / "third", publish)
                    self.assertIn("--- usage.py ---", engine.complete_test.await_args.args[0])
                    self.assertNotIn("Initial source and test locations", repair_prompts[-1])


if __name__ == "__main__":
    unittest.main()
