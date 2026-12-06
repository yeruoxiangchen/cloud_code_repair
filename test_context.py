"""Regressions for source revisions, model context and inherited test evidence."""

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from repair_context import compact_observations, filter_source_observations, pack
from repair_engine import Engine
from repair_localize import locate
from repair_revision import parent_evidence, prepare_parent_checks, review_location
from repair_selftest import generate_reproduction
from repair_snapshot import collect_patch, init_workspace, pasted_snapshot, verify
from repair_store import Store
from repair_symbols import SymbolCache, SymbolIndex
from repair_test_review import read_review


def test_for(value, expected):
    return ("import unittest\nfrom app import interval\n"
            "class Behavior(unittest.TestCase):\n"
            f"    def test_value(self): self.assertEqual(interval({value!r}), {expected!r})\n")


SOURCE = "def interval(value):\n    return value or 5\n"
FIRST_FIX = "def interval(value):\n    return 9 if value is None else value or 5\n"
FINAL_FIX = "def interval(value):\n    return 9 if value is None else value\n"


class SourceEvidenceTests(unittest.TestCase):
    def test_automatic_policy_avoids_extra_search_instructions_for_one_page(self):
        engine = Engine(Path("."), None, 0, "", read_policy="auto")
        cases = [
            ({"app.py": "return 0\n", "test_app.py": "pass\n"}, "legacy"),
            ({"app.py": "pass\n" * 101}, "bounded"),
            ({"app.py": "#" + "字" * 4_001}, "bounded"),
        ]
        for sources, expected in cases:
            self.assertEqual(expected, engine.source_read_policy({"_symbol_index": SimpleNamespace(sources=sources)}))
        self.assertEqual("bounded", engine.source_read_policy({}))

    def test_inspection_refreshes_target_and_caller_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            work = root / "work"
            work.mkdir()
            (root / "private.py").write_text("def private(): return 'outside'\n")
            (work / "logic.py").write_text("def normalise(x): return x.lower()\n")
            api = work / "api.py"
            api.write_text("from logic import normalise\ndef export(x): return normalise(x)\n")
            (work / "test_export.py").write_text("from api import export\ndef test_export(): assert export('Y') == 'y'\n")
            index = SymbolIndex(work, SymbolCache())
            report = index.inspect("/work/logic.py:1")
            self.assertEqual(3, report["sections"], report)
            self.assertIn("Caller · export", report["output"])
            self.assertIn("Related test · test_export", report["output"])
            (work / "logic.py").write_text("def normalise(x): return x.strip()\n")
            self.assertIn("x.strip()", index.inspect("normalise")["output"])
            api.unlink()
            api.symlink_to(root / "private.py")
            self.assertEqual(1, index.inspect("logic.py::normalise")["sections"])
            for target in ("api.py::private", "../private.py:1", "/work/../private.py:1", str(root / "private.py") + ":1"):
                self.assertEqual(0, index.inspect(target)["sections"])
            heavy = "def long_function():\n" + ("    # " + "字" * 340 + "\n") * 45 + "    return 0\n"
            (work / "long.py").write_text(heavy)
            result = index.inspect("long.py:30")["output"]
            self.assertIn("\n30:     # ", result)
            self.assertIn("offset=1", result)

    def test_overlap_removal_respects_writes_and_keeps_the_latest_observation(self):
        old, new = "def normalize(x): return x * 2", "def normalize(x): return x * 3"

        def turn(key, name, content):
            return [{"role": "assistant", "tool_calls": [{"id": key, "function": {"name": name, "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": key, "content": content}]

        def snippet(line):
            return f"<path>/work/app.py</path>\n<type>file</type>\n<content>\n1: {line}\n2: # a second identical source line\n</content>"

        a = snippet(old)
        original = (turn("a", "read", a) + turn("b", "inspect_code", a) + turn("c", "read", a))
        result, stats = filter_source_observations(original, original)
        self.assertEqual(4, stats["duplicate_lines"])
        self.assertEqual(1, stats["search_reminder"])
        self.assertIn(a, result[-1]["content"])
        self.assertIn("last two search rounds", result[-1]["content"])
        self.assertEqual(a, original[1]["content"])
        original = turn("a", "read", a) + turn("b", "edit", "edited") + turn("c", "inspect_code", snippet(new))
        result, stats = filter_source_observations(original, original)
        self.assertEqual(0, stats["duplicate_lines"])
        self.assertEqual(original, result)

    def test_relative_aliased_callee_is_found_and_changed_content_is_reparsed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            api, logic = root / "src/service/api.py", root / "src/service/logic.py"
            api.parent.mkdir(parents=True)
            api.write_text("from .logic import normalize as action\n\ndef export(x):\n    return action(x)\n")
            logic.write_text("def normalize(x):\n    return x.lower()\n")
            issue = "export has wrong handling"
            self.assertNotIn(str(logic.relative_to(root)), {item.path for item in locate(root, issue)})
            cache = SymbolCache()
            index = SymbolIndex(root, cache)
            found = index.rank(issue)
            hit = next(item for item in found if item.path == "src/service/logic.py")
            self.assertEqual("normalize", hit.symbol)
            self.assertIn("export 调用", hit.reason)
            logic.write_text("def normalize(x):\n    return x.upper()\n")
            new = SymbolIndex(root, cache)
            self.assertEqual(1, new.cache_hits)
            self.assertIn("upper()", next(item.snippet for item in new.rank(issue) if item.symbol == "normalize"))

    def test_removed_diff_line_maps_to_replacement(self):
        patch = (b"diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -8,2 +11,2 @@\n"
                 b"-old()\n+new()\n return 1\n")
        old = {"file": "x.py", "line": 8, "side": "old", "comment": "Keep behavior"}
        anchor, excerpt = review_location(patch, old)
        self.assertEqual(("x.py", 11, "new"), (anchor["file"], anchor["line"], anchor["side"]))
        self.assertIn("> -old()", excerpt)
        self.assertIn("+new()", excerpt)

    def test_local_helpers_leave_room_for_other_candidate_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "api.py").write_text(
                "def export():\n    return local_a() + local_b() + local_c()\n"
                "def local_a(): return 1\ndef local_b(): return 2\ndef local_c(): return 3\n"
            )
            for n in range(4):
                (root / f"alternative_{n}.py").write_text(f"def alternative_{n}():\n    return 'export'\n")
            paths = [item.path for item in SymbolIndex(root, SymbolCache()).rank("export")]
            self.assertEqual(5, len(set(paths)))
            self.assertEqual(2, paths.count("api.py"))

    def test_stale_reads_are_folded_and_chat_protocol_is_preserved(self):
        def call(key, tool, arguments):
            return {"role": "assistant", "tool_calls": [{"id": key, "function": {
                "name": tool, "arguments": json.dumps(arguments)}}]}

        def observation(key, content):
            return {"role": "tool", "tool_call_id": key, "content": content}

        old = "source statement\n" * 1000
        inputs = [
            {"role": "user", "content": "Keep existing behavior"},
            call("a", "read", {"filePath": "/work/app.py", "offset": 12, "limit": 60}),
            observation("a", old),
            call("b", "edit", {"filePath": "app.py"}),
            observation("b", "done"),
            call("c", "read", {"filePath": "/work/app.py"}),
            observation("c", "current source"),
        ]
        result, stats = compact_observations(inputs)
        self.assertEqual(inputs[2]["content"], old)
        self.assertEqual([m["role"] for m in inputs], [m["role"] for m in result])
        self.assertEqual("a", result[2]["tool_call_id"])
        self.assertIn('"offset": 12', result[2]["content"])
        self.assertIn("Re-read", result[2]["content"])
        self.assertEqual(inputs[-2:], result[-2:])
        self.assertEqual(1, stats["stale_reads"])
        self.assertGreater(stats["removed_bytes"], 10000)

    def test_citation_can_include_the_body_of_a_context_manager_assertion(self):
        code = ("import unittest\nfrom app import interval\n"
                "class Behavior(unittest.TestCase):\n"
                "    def test_value(self):\n"
                "        with self.assertRaises(ValueError):\n"
                "            interval(-1)\n")
        sources = {"user_review": "A negative interval raises ValueError."}
        for lines, expected in [([5, 6], "supported"), ([5, 1], "hold")]:
            result = read_review(json.dumps({
                "verdict": "supported", "reason": "The review specifies this exception.",
                "evidence": [{"lines": lines, "passage": "E1", "why": "The negative input is covered."}],
            }), code, sources)
            self.assertEqual(expected, result["verdict"])
            if expected == "supported":
                self.assertEqual([5], result["evidence"][0]["lines"])


class ContextExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_budget_and_no_split_sections(self):
        tokenizer = AsyncMock(side_effect=lambda value: len(value.split()))
        text, report = await pack(["failure trace", "function impl", "unrelated noise"], tokenizer, 4)
        self.assertEqual("failure trace\n\nfunction impl", text)
        self.assertEqual(4, report["tokens"])
        self.assertEqual(2, report["sections"])

    async def test_unfounded_assertion_returns_to_generation_and_is_not_frozen(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "work"
            init_workspace(pasted_snapshot("app.py", SOURCE), workspace)
            bad = test_for(-1, 0)
            valid = test_for(None, 9)
            complete = AsyncMock(side_effect=[bad, valid])
            review = AsyncMock(side_effect=[
                {"verdict": "hold", "reason": "Negative intervals were not specified."},
                {"verdict": "supported", "reason": "Explicit None handling."},
            ])
            result = await generate_reproduction(
                {"issue": "When value is None, return 9."}, workspace, root / "generated", complete,
                lambda *_: None, context=SOURCE, review=review)
            self.assertEqual("reproduced", result["status"])
            self.assertEqual(valid, result["code"])
            request = complete.await_args_list[1].args[0]
            self.assertIn("Negative intervals were not specified.", request)
            self.assertIn("interval(-1)", request)
            self.assertNotIn("interval(-1)", (Path(result["directory"]) / "test_reproduction.py").read_text())

    async def test_repair_engine_replays_an_inherited_test_in_the_child(self):
        blob = pasted_snapshot("app.py", SOURCE, test_for(3, 3))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            parent = root / "first"
            init_workspace(blob, parent)
            (parent / "app.py").write_text(FIRST_FIX)
            first_patch = collect_patch(parent)
            old_test = test_for(None, 9)
            revision = {"version": 1, "complete": True, "reviews": [],
                        "after": {"count": 1, "status": "passed"},
                        "checks": [{"code": old_test, "sha256": hashlib.sha256(old_test.encode()).hexdigest()}]}
            job = {"issue": "None returns 9.", "demo": False,
                   "self_test": True, "test_quality": False, "parent_evidence": revision,
                   "feedback": {"file": "app.py", "line": 2, "side": "new", "text": FIRST_FIX.splitlines()[1],
                                "comment": "An explicit zero stays zero."}}
            for number, source in enumerate((FINAL_FIX, "def interval(value):\n    return value\n")):
                engine = Engine(root, None, 0, "", context_policy="review")
                engine.complete_test = AsyncMock(return_value=test_for(0, 0))

                async def edit(job, workspace, _folder, _publish, _usage, _reproduction):
                    self.assertIn("Parent diff around app.py:2", job["source_evidence"])
                    self.assertIn("None else value or 5", job["source_evidence"])
                    (workspace / "app.py").write_text(source)
                    return "Edited"

                engine.execute_agent = edit
                result = await engine.run(job, blob, first_patch, root / f"revision-{number}", lambda *_: None)
                self.assertEqual("passed" if number == 0 else "review", result["state"])
                self.assertEqual(number == 0, result["verification"]["parent_regression"]["passed"])
                self.assertEqual(0, result["verification"]["reproduction_after"]["exit"])

    async def test_old_issue_failure_cannot_verify_a_new_revision(self):
        blob = pasted_snapshot("app.py", SOURCE, test_for(None, 9))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            work = root / "work"
            init_workspace(blob, work)
            app = work / "app.py"
            app.write_text(FIRST_FIX)
            parent = collect_patch(work)
            app.write_text("# cosmetic change only\n" + FIRST_FIX)
            child = collect_patch(work)
            checked = await verify(blob, child, root, False, parent_patch=parent,
                                   require_parent_failure=True)
            self.assertEqual(1, checked["before"]["exit"])
            self.assertEqual(0, checked["parent_before"]["exit"])
            self.assertEqual(0, checked["after"]["exit"])
            self.assertFalse(checked["passed"])

    async def test_parent_evidence_uses_the_selected_branch_and_ignores_unverified_candidates(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            self.addCleanup(store.db.close)
            store.db.execute("INSERT INTO users VALUES(1,'alice','test')")
            first = store.submit(1, "example", "None returns 9", "first")
            old_test = test_for(None, 9)
            digest = hashlib.sha256(old_test.encode()).hexdigest()
            verification = {"passed": True, "after": {"count": 1, "status": "passed", "exit": 0},
                            "self_test": {"status": "reproduced", "code": old_test, "sha256": digest},
                            "reproduction_after": {"exit": 0}}
            store.db.execute("UPDATE tasks SET state='running' WHERE id=?", (first,))
            store.finish_in_transaction(first, "passed", "passed", patch=b"x", verification=verification)
            other = store.submit(1, "example", "None returns 9", "other", parent=first,
                                 feedback={"comment": "zero remains zero"})
            bad_branch = {**verification, "passed": False}
            store.db.execute("UPDATE tasks SET state='running' WHERE id=?", (other,))
            store.finish_in_transaction(other, "review", "review", patch=b"y", verification=bad_branch)
            evidence = parent_evidence(store, store.owned_task(1, other))
            self.assertEqual(other, evidence["task"])
            self.assertEqual([], evidence["reviews"])
            self.assertEqual([digest], [check["sha256"] for check in evidence["checks"]])
            prepared = prepare_parent_checks(Path(folder), evidence)
            self.assertEqual({"test_parent_01.py": digest}, prepared["manifest"])
