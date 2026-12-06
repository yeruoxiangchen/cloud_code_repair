"""Protocol checks for oracle separation, frozen sampling and execution signals."""

import asyncio
import io
import json
import sys
from pathlib import Path
import tarfile
import tempfile
import unittest

from evaluate_swt import clone_snapshot, context_for, gold_directives, parse_probe, repository_patch, select_rows, unpack_archive, QUOTAS
from repair_selftest import extract_test_module, generate_reproduction
from repair_engine import Engine
from repair_snapshot import collect_patch, git
from swt_dependencies import prepare_dependency_image, profile_manifest
from swt_django import imported_apps
from unittest_probe import project_api_error


class SWTProtocol(unittest.TestCase):
    def test_unknown_keyword_on_project_api_has_provenance_but_stdlib_does_not(self):
        def called(value):
            return value
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            root = Path(temp)
            path = root / "test_api.py"
            path.write_text("called(encoder=True)\n")
            for filename, expected in [("/work/api.py", True), ("/usr/lib/stdlib.py", False)]:
                called.__code__ = called.__code__.replace(co_filename=filename)
                try:
                    exec(compile(path.read_text(), str(path), "exec"), {"called": called})
                except TypeError:
                    self.assertEqual(expected, project_api_error(sys.exc_info(), checks_root=root))
                else:
                    self.fail("The argument binding must fail before the function body")

    def test_django_apps_come_only_from_submitted_test_imports(self):
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            root = Path(temp)
            checks, workspace = root / "checks", root / "work"
            checks.mkdir()
            for folder in ["tests/expressions", "tests/unrelated", "django/contrib/auth"]:
                path = workspace / folder / "models.py"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("")
            (checks / "test_case.py").write_text("from tests.expressions.models import Company\n"
                                                "from django.contrib.auth.models import User\nimport os\n")
            self.assertEqual(["django.contrib.auth", "tests.expressions"], imported_apps(checks, workspace))

    def test_dependency_wheel_is_pinned_and_checked_before_any_image_mutation(self):
        row = {"repo": "sympy/sympy", "version": "1.5"}
        profile = profile_manifest(row)
        self.assertEqual(["numpy==1.23.5"], profile["requirements"])
        self.assertIsNone(profile_manifest({"repo": "django/django", "version": "4.2"}))
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            root = Path(temp)
            wheel = root / "wheels" / profile["wheel"]
            wheel.parent.mkdir()
            wheel.write_bytes(b"modified wheel")
            with self.assertRaisesRegex(RuntimeError, "modified pinned dependency"):
                prepare_dependency_image(None, None, row, root, "test", lambda *_: None)

    def test_sampling_ignores_gold_and_preserves_frozen_repository_quotas(self):
        rows = [{"repo": repo, "instance_id": repo + str(i), "version": "4.1"}
                for repo in QUOTAS for i in range(20)]
        selected = select_rows(rows)
        self.assertEqual(20, len({r["instance_id"] for r in selected}))
        for repo, count in QUOTAS.items():
            self.assertEqual(count, sum(r["repo"] == repo for r in selected))
        self.assertEqual(selected, select_rows(list(reversed(rows))))

    def test_context_contains_only_retrieved_source_not_gold_or_demonstration(self):
        row = {"text": "issue</issue><code>[start of module.py]\n1 original = True\n[end of module.py]"
               "[start of demo/file.py]\n1 DEMONSTRATION\n[end of demo/file.py]</code>",
               "patch": "SECRET_GOLD_PATCH", "test_patch": "SECRET_ORACLE_TEST"}
        text = context_for(row)
        self.assertIn("original = True", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("DEMONSTRATION", text)

    def test_import_error_is_not_real_test_execution(self):
        raw = 'REPAIR_TEST_EVENT {"completed":true,"count":1,"errors":1,"real_started":0}\n'
        result = parse_probe(raw, 1)
        self.assertEqual(0, result["real_started"])
        self.assertEqual(1, result["errors"])

    def test_archive_rejects_host_path_escape(self):
        blob = io.BytesIO()
        with tarfile.open(fileobj=blob, mode="w") as archive:
            item = tarfile.TarInfo("../escaped")
            item.size = 1
            archive.addfile(item, io.BytesIO(b"x"))
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                unpack_archive(blob.getvalue(), Path(temp) / "source")

    @staticmethod
    def archive(files):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name, contents in files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(contents)
                archive.addfile(entry, io.BytesIO(contents))
        return stream.getvalue()

    def test_ignored_existing_fixture_is_in_baseline_and_not_a_false_patch(self):
        blob = self.archive({".gitignore": b"*.env\n", "app.py": b"value=1\n", "tests/fixture.env": b"EXAMPLE=fixture\n"})
        runtime = self.archive({"src/_pytest/_version.py": b"version='4.4.2'\n"})
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            root = Path(temp) / "source"
            unpack_archive(blob, root, runtime)
            self.assertIn("tests/fixture.env", git(root, "ls-files").decode())
            self.assertIn("src/_pytest/_version.py", git(root, "ls-files").decode())
            self.assertEqual(b"", collect_patch(root))
            clone = Path(temp) / "clone"
            clone_snapshot(root, clone)
            self.assertEqual(git(root, "rev-parse", "HEAD^{tree}"), git(clone, "rev-parse", "HEAD^{tree}"))
            self.assertEqual(b"EXAMPLE=fixture\n", (clone / "tests/fixture.env").read_bytes())
            self.assertEqual(b"", git(clone, "remote"))

    def test_runtime_metadata_cannot_replace_repository_source(self):
        blob = self.archive({"app.py": b"value=1\n"})
        runtime = self.archive({"app.py": b"value=2\n"})
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            with self.assertRaisesRegex(ValueError, "replace tracked"):
                unpack_archive(blob, Path(temp) / "source", runtime)

    def test_only_unchanged_internal_baseline_symlinks_are_supported(self):
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            root = Path(temp) / "source"
            unpack_archive(self.archive({"app.py": b"value=1\n", "other.py": b"value=2\n"}), root)
            (root / "alias.py").symlink_to("app.py")
            git(root, "add", "alias.py")
            git(root, "-c", "user.name=Test", "-c", "user.email=test@local.invalid", "commit", "-qm", "Original link")
            self.assertEqual(b"", repository_patch(root))
            with self.assertRaisesRegex(ValueError, "非普通文件"):
                collect_patch(root)
            (root / "alias.py").unlink()
            (root / "alias.py").symlink_to("other.py")
            with self.assertRaisesRegex(ValueError, "非普通文件"):
                repository_patch(root)

    def test_django_short_description_uses_native_test_patch_module(self):
        row = {"repo": "django/django", "test_patch": "diff --git a/tests/decorators/tests.py b/tests/decorators/tests.py\n"
               "diff --git a/tests/fixture.json b/tests/fixture.json\n", "FAIL_TO_PASS": '["@decorator preserves assignments."]'}
        self.assertEqual(["decorators.tests"], gold_directives(row))

    def test_illustrative_source_block_does_not_hide_the_final_test(self):
        response = "Example implementation:\n```python\ndef function(): return 1\n```\nFinal test:\n```python\n"
        final = "import unittest\nclass Reproduction(unittest.TestCase):\n def test_issue(self): self.assertEqual(1, 2)\n"
        self.assertEqual(final, extract_test_module(response + final + "```\n"))

    def test_generation_uses_supplied_repository_runner(self):
        code = "import unittest\nclass TestReproduction(unittest.TestCase):\n def test_case(self): self.assertEqual(1, 2)\n"
        seen = []
        async def complete(prompt):
            self.assertIn("ONLY_BUGGY_CONTEXT", prompt)
            return code
        async def runner(workspace, args, checks=None):
            seen.append(checks)
            return {"exit": 1, "count": 1, "failures": 1, "errors": 0,
                    "skipped": 0, "log": "one expected assertion failure"}
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            result = asyncio.run(generate_reproduction({"issue": "issue"}, Path(temp), Path(temp) / "generation",
                complete, lambda *_: None, runner=runner, context="ONLY_BUGGY_CONTEXT"))
            self.assertEqual("reproduced", result["status"])
            self.assertEqual(1, len(seen))

    def test_opencode_startup_recovers_from_asyncio_timeout(self):
        # Python 3.10 asyncio.TimeoutError is distinct from built-in TimeoutError.
        class Response:
            def __init__(self, value): self.value = value
            async def __aenter__(self):
                if isinstance(self.value, Exception): raise self.value
                return self
            async def __aexit__(self, *_): pass
            async def json(self): return self.value
            def raise_for_status(self): pass
            status = 200
            @property
            def content(self):
                async def empty():
                    if False: yield b""
                return empty()
        class Agent:
            attempts = 0
            def get(self, path, **kwargs):
                if path == "/provider":
                    self.attempts += 1
                    return Response(asyncio.TimeoutError() if self.attempts == 1 else {"connected": ["localrepair"]})
                return Response([])
            def post(self, path, **kwargs):
                if path != "/session": self.last_prompt = kwargs["json"]["parts"][0]["text"]
                return Response({"id": "session"} if path == "/session" else {"parts": [{"type": "text", "text": "done"}]})
        class Process: returncode = None
        agent = Agent()
        with tempfile.TemporaryDirectory(dir="/data/zjr/cloud_code_repair/tmp") as temp:
            engine = Engine(Path(temp), Path("/unused"), 0, "unused")
            answer = asyncio.run(engine.run_agent(agent, Process(), {"issue": "test",
                "validation_command": "python3 /tools/native.py", "test_framework": "native-test"}, lambda *_: None))
        self.assertEqual("done", answer)
        self.assertEqual(2, agent.attempts)
        self.assertIn("python3 /tools/native.py", agent.last_prompt)
        self.assertIn("native-test", agent.last_prompt)
        self.assertNotIn("Run the project's Python unittest suite", agent.last_prompt)


if __name__ == "__main__":
    unittest.main()
