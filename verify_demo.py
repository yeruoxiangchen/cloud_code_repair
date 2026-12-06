"""Replay the receipt demo's patch against the original example and independent cases."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile


EXAMPLE = Path(__file__).resolve().parent / "example"
INDEPENDENT_TESTS = '''import unittest
from usage import billed_tokens


class IndependentTest(unittest.TestCase):
    def test_first_receipt_wins(self):
        self.assertEqual(billed_tokens([("a", 2), ("b", 1), ("a", 100)]), 3)

    def test_zero_is_a_valid_first_receipt(self):
        self.assertEqual(billed_tokens([("a", 0), ("a", 5)]), 0)

    def test_distinct_equal_amounts(self):
        self.assertEqual(billed_tokens([("a", 6), ("b", 6), ("c", 6)]), 18)
'''


def run_suite(folder):
    command = [
        "bwrap", "--die-with-parent", "--new-session", "--unshare-net",
        "--unshare-pid", "--unshare-ipc", "--clearenv", "--proc", "/proc",
        "--dev", "/dev", "--tmpfs", "/tmp",
    ]
    for item in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(item).exists():
            command.extend(["--ro-bind", item, item])
    command.extend([
        "--ro-bind", str(folder), "/work", "--chdir", "/work",
        "/usr/bin/python3", "-B", "-m", "unittest", "-v",
    ])
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    return {"exit": result.returncode, "log": result.stdout + result.stderr}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    patch = args.patch.resolve(strict=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        root = Path(tmp).resolve()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for name in ("usage.py", "test_usage.py"):
            shutil.copyfile(EXAMPLE / name, root / name)
        (root / "test_independent.py").write_text(INDEPENDENT_TESTS)
        before = run_suite(root)
        changed = subprocess.check_output(["git", "apply", "--numstat", "-z", str(patch)],
                                          cwd=root)
        paths = [row.split(b"\t", 2)[-1] for row in changed.split(b"\0") if row]
        if paths != [b"usage.py"]:
            raise ValueError("The receipt demo accepts a patch to usage.py only")
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=root, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=root, check=True)
        after = run_suite(root)
    result = {
        "example": "duplicate usage receipts",
        "success": before["exit"] == 1 and "11 != 7" in before["log"]
                   and after["exit"] == 0 and "Ran 6 tests" in after["log"],
        "before": before, "after": after,
    }
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(f"baseline={before['exit']} patched={after['exit']} report={args.output}")
    raise SystemExit(0 if result["success"] else 1)


if __name__ == "__main__":
    main()
