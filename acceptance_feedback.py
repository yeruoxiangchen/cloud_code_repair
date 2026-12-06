"""Fixture and independent replay for the HTTP timeout line-review workflow."""

import asyncio
import io
import json
from pathlib import Path
import sys
import tempfile
import zipfile

from repair_snapshot import git, init_workspace, run_suite

FILENAME = "timeout_config.py"
CODE = 'def resolve_timeout(value, default=30):\n    """Turn an optional HTTP timeout into seconds."""\n    return value or default\n'
PUBLIC = """import unittest
from timeout_config import resolve_timeout

class TimeoutTest(unittest.TestCase):
    def test_default(self): self.assertEqual(resolve_timeout(None, 9), 9)
    def test_disable(self): self.assertEqual(resolve_timeout(0, 9), 0)
    def test_explicit(self): self.assertEqual(resolve_timeout(12, 9), 12)
"""
PRIVATE = """import unittest
from timeout_config import resolve_timeout

class ReviewTest(unittest.TestCase):
    def test_negative(self):
        with self.assertRaises(ValueError): resolve_timeout(-1, 9)
"""


def source(filename=FILENAME, include_tests=True):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr(filename, CODE)
        if include_tests:
            z.writestr("test_" + filename, PUBLIC)
    return stream.getvalue()


async def replay(proof):
    results = {}
    for version in ("original", "v1", "v2"):
        with tempfile.TemporaryDirectory(dir=proof) as scratch:
            root = Path(scratch)
            init_workspace(source(), root)
            if version != "original":
                git(root, "apply", "--binary", "-", data=(proof / (version + ".patch")).read_bytes())
            public = await run_suite(root, ["discover", "-v"])
            (root / "test_review.py").write_text(PRIVATE)
            feedback = await run_suite(root, ["test_review", "-v"])
            results[version] = {
                "existing": public["exit"],
                "existing_count": public["count"],
                "feedback": feedback["exit"],
            }
    assert [(v["existing"], v["feedback"]) for v in results.values()] == [(1, 1), (0, 1), (0, 0)], (
        results
    )
    return results


async def check_source_only(proof):
    with tempfile.TemporaryDirectory(dir=proof) as scratch:
        root = Path(scratch)
        init_workspace(source("app.py", include_tests=False), root)
        git(root, "apply", "--binary", "-", data=(proof / "source-only.patch").read_bytes())
        (root / "test_external.py").write_text(PUBLIC.replace("from timeout_config", "from app"))
        result = await run_suite(root, ["test_external", "-v"])
        assert (result["exit"], result["count"]) == (0, 3), result
        return {"external_tests": result["count"], "exit": result["exit"]}


if __name__ == "__main__":
    if sys.argv[1] == "zip":
        sys.stdout.buffer.write(source())
    elif sys.argv[1] == "paste":
        print(json.dumps({"filename": FILENAME, "code": CODE, "tests": PUBLIC}))
    elif sys.argv[1] == "source-only":
        print(json.dumps(asyncio.run(check_source_only(Path(sys.argv[2])))))
    else:
        print(json.dumps(asyncio.run(replay(Path(sys.argv[1])))))
