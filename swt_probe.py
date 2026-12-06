"""Trusted entry point in an offline SWT repository container (Python >= 3.9)."""

import json
import os
from pathlib import Path
import resource
import runpy
import subprocess
import sys

# The conda interpreter and installed dependencies come from the official image.
# The submitted source, generated checks and this verifier are separate mounts.
resource.setrlimit(resource.RLIMIT_CPU, (int(os.environ.get("SWT_CPU_SECONDS", "30")),) * 2)
resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3,) * 2)
resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024**2,) * 2)
sys.dont_write_bytecode = True
sys.path[:0] = ["/tools", "/work/src", "/work", "/work/tests"]

if os.environ.get("SWT_ACTION") == "tools":
    result = subprocess.run(["/tools/rg", "--files", "--hidden", "-g", "!.git/**", "-g", "*.py", "/work"],
                            capture_output=True, text=True, timeout=8)
    files = result.stdout.splitlines()
    print("SWT_TOOL_EVENT " + json.dumps({"rg_exit": result.returncode, "python_files": len(files),
          "sample": files[:4], "stderr": result.stderr[-1000:]}), flush=True)
    raise SystemExit(0 if result.returncode == 0 and files else 1)

def setup_django():
    from swt_django import setup
    return setup()

if os.environ.get("SWT_ACTION") == "gold_tests":
    # These selectors/fixtures are evaluator-only, never mounted in the Agent.
    specification = json.loads(Path("/checks/gold-spec.json").read_text())
    selectors = specification["selectors"]
    if os.environ.get("SWT_REPO") == "django/django":
        import re
        labels = []
        for name in selectors:
            match = re.fullmatch(r"(test\w+) \(([^)]+)\)", name)
            if match:
                labels.append(match[2] + "." + match[1])
            else:
                # Some benchmark records contain unittest shortDescription()
                # rather than a loadable method identifier. Run the official
                # test-patch module, as SWT-Bench's native directive code does.
                labels = specification["directives"]
                break
        sys.argv = ["tests/runtests.py", "--verbosity", "2", "--settings=test_sqlite", "--parallel", "1", *labels]
        runpy.run_path("/work/tests/runtests.py", run_name="__main__")
    elif os.environ.get("SWT_REPO") == "sympy/sympy":
        import sympy
        os.environ["SYMPY_USE_CACHE"] = "no"
        passed = sympy.test(*specification["directives"], kw=selectors,
                            verbose=True, subprocess=False, colors=False)
        raise SystemExit(0 if passed else 1)
    else:
        import pytest
        raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider", "--tb=short",
                                     "--junitxml=/reports/gold-tests.xml", *selectors]))
else:
    # Reuse production unittest execution telemetry, skip detection and coverage.
    # The module benchmark runs the frozen generated suite only. Repository gold
    # tests are exercised in the separate environment/label preflight above.
    if os.environ.get("SWT_MEASURE") == "1":
        os.environ["REPAIR_COVERAGE"] = "1"
        os.environ["COVERAGE_CORE"] = "pytrace"
    import unittest_probe
    unittest_probe.main(setup=setup_django if os.environ.get("SWT_REPO") == "django/django" else None)
