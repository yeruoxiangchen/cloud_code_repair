"""Trusted verifier entrypoint; mounted read-only outside submitted source."""

import ast
import inspect
import json
import types
import importlib.util
import os
from pathlib import Path
import sys
import unittest

PREFIX = "REPAIR_TEST_EVENT "


def emit(data):
    print(PREFIX + json.dumps(data, separators=(",", ":")), file=sys.stderr, flush=True)


def project_api_error(err, checks_root=Path("/checks")):
    """Attribute an argument-binding failure to the called project API.

    Python rejects an unknown keyword before entering a function, so its
    traceback has only the test call site. Resolve names/attributes statically;
    never evaluate submitted expressions or invoke attribute descriptors.
    """
    if not issubclass(err[0], TypeError) or "unexpected keyword argument" not in str(err[1]):
        return False

    def resolve(node, frame):
        if isinstance(node, ast.Name):
            return frame.f_locals.get(node.id, frame.f_globals.get(node.id))
        if isinstance(node, ast.Attribute):
            base = resolve(node.value, frame)
            if base is not None:
                try:
                    return inspect.getattr_static(base, node.attr)
                except AttributeError:
                    pass
        return None

    trace = err[2]
    while trace is not None:
        filename = Path(trace.tb_frame.f_code.co_filename)
        if filename.is_absolute() and filename.is_relative_to(checks_root):
            try:
                tree = ast.parse(filename.read_text())
            except (OSError, SyntaxError, UnicodeError):
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if not (isinstance(node, ast.Call) and node.lineno <= trace.tb_lineno <= node.end_lineno):
                        continue
                    value = resolve(node.func, trace.tb_frame)
                    if isinstance(value, (staticmethod, classmethod, types.MethodType)):
                        value = value.__func__
                    if isinstance(value, types.FunctionType) and value.__code__.co_filename.startswith("/work/"):
                        return True
        trace = trace.tb_next
    return False


class Result(unittest.TextTestResult):
    project_errors = 0
    api_callsite_errors = 0
    real_started = 0

    def startTest(self, test):
        if not isinstance(test, unittest.loader._FailedTest):
            self.real_started += 1
        emit({"started": self.testsRun + 1, "real_started": self.real_started})
        super().startTest(test)

    def addError(self, test, err):
        trace, in_project = err[2], False
        while trace is not None:
            in_project |= trace.tb_frame.f_code.co_filename.startswith("/work/")
            trace = trace.tb_next
        if not in_project and not isinstance(test, unittest.loader._FailedTest) and project_api_error(err):
            in_project = True
            self.api_callsite_errors += 1
        if in_project and not isinstance(test, unittest.loader._FailedTest):
            self.project_errors += 1
        super().addError(test, err)


class Runner(unittest.TextTestRunner):
    resultclass = Result

    def run(self, suite):
        result = super().run(suite)
        emit({"completed": True, "count": result.testsRun, "failures": len(result.failures),
              "errors": len(result.errors), "skipped": len(result.skipped),
              "project_errors": result.project_errors, "api_callsite_errors": result.api_callsite_errors,
              "real_started": result.real_started})
        return result


def frozen_tests():
    suite = unittest.TestSuite()
    for path in sorted(Path("/checks").glob("test*.py")):
        name = "_repair_checks_" + path.stem
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        suite.addTests(unittest.TestLoader().loadTestsFromModule(module))
    return suite


def main(setup=None):
    cov = None
    use_pytest = os.environ.get("REPAIR_PROJECT_PYTEST") == "1"
    if use_pytest:
        # Load the pinned runner before adding the submitted repository to sys.path.
        sys.path[:0] = ["/tools", "/quality-packages"]
        from pytest_probe import run as run_pytest
    if os.environ.get("REPAIR_COVERAGE") == "1":
        sys.path.insert(0, "/quality-packages")
        from coverage import Coverage
        cov = Coverage(branch=True, data_file=None, config_file=False,
                       source=["/work"], omit=["/work/test*.py", "/work/tests/*", "*/.git/*"])
        cov.start()
    # Load stdlib unittest before putting the submitted project on the import path.
    sys.pycache_prefix = "/tmp/repair-pycache"
    sys.path[:0] = ["/work/src", "/work"]
    if not use_pytest and sys.argv[1:2] == ["-v"] and os.path.isdir("/work/tests"):
        # Discovery in an unpackaged tests/ directory reports IDs such as test_app.Case.test_sum.
        sys.path.insert(2, "/work/tests")
    try:
        custom_runner = setup() if setup is not None else None
        bundle = os.environ.get("REPAIR_BUNDLE") == "1"
        if use_pytest:
            run_frozen = (lambda: Runner(verbosity=2).run(frozen_tests())) if bundle else None
            raise SystemExit(run_pytest(sys.argv[1:], run_frozen))
        if bundle:
            suite = unittest.TestSuite()
            suite.addTests(unittest.TestLoader().discover("/work", top_level_dir="/work"))
            if os.path.isdir("/work/tests") and not os.path.isfile("/work/tests/__init__.py"):
                suite.addTests(unittest.TestLoader().discover("/work/tests", top_level_dir="/work/tests"))
            # Generated files get private module names, even if a repository already
            # contains test_reproduction.py or test_quality_01.py.
            suite.addTests(frozen_tests())
            result = (custom_runner or Runner(verbosity=2)).run(suite)
        else:
            program = unittest.main(module=None, argv=["unittest", *sys.argv[1:]], testRunner=custom_runner or Runner, exit=False)
            result = program.result
    finally:
        if cov is not None:
            cov.stop()
            include = json.loads(os.environ.get("REPAIR_COVERAGE_INCLUDE", "null"))
            cov.json_report(outfile="/reports/coverage.json", include=include)
    raise SystemExit(0 if result.wasSuccessful() else 1)


if __name__ == "__main__":
    main()
