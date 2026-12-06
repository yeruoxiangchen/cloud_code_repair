"""Sandbox-only pytest adapter. Emit native node IDs and failure locations."""

import json
import os
from pathlib import Path

import pytest


class Report:
    def __init__(self):
        self.outcomes = {}
        self.collected = set()
        self.diagnostics = []
        self.collection_errors = 0
        self.missing_dependency = False

    def record_error(self, report, phase):
        trace = str(report.longrepr)
        self.missing_dependency |= phase in ("collection", "setup") and "ModuleNotFoundError: No module named" in trace
        if len(self.diagnostics) < 8:
            crash = getattr(report.longrepr, "reprcrash", None)
            self.diagnostics.append({
                "nodeid": report.nodeid[:500], "phase": phase,
                "file": getattr(crash, "path", report.nodeid.split("::")[0]),
                "line": getattr(crash, "lineno", None),
                "message": (getattr(crash, "message", None) or trace)[-900:],
            })

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_errors += 1
            self.record_error(report, "collection")

    def pytest_collection_finish(self, session):
        self.collected = {item.nodeid for item in session.items}

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.record_error(report, report.when)
            self.outcomes[report.nodeid] = "failed" if report.when == "call" else "error"
        elif report.skipped:
            self.outcomes.setdefault(report.nodeid, "skipped")
        elif report.when == "call":
            self.outcomes[report.nodeid] = "passed"


def run(args, frozen_suite=None):
    report = Report()
    # The sandbox exposes the node's prepared packages and the repository's conftest files.
    code = int(pytest.main(["-q", "--tb=short", "--color=no", "-p", "no:cacheprovider", *args],
                           plugins=[report]))
    counts = list(report.outcomes.values())
    summary = {"completed": True, "count": len(counts), "real_started": len(counts),
               "failures": counts.count("failed"), "errors": counts.count("error") + report.collection_errors,
               "skipped": counts.count("skipped"), "diagnostics": report.diagnostics}
    if not code and report.collected.difference(report.outcomes):
        code = 3
        summary["completed"] = False
        status = "runner_error"
    elif not code and not counts:
        code, status = 5, "no_tests"
    elif report.missing_dependency:
        status = "dependency_error"
    elif report.collection_errors or code in (2, 4):
        status = "collection_error"
    else:
        status = {0: "passed", 1: "tests_failed", 5: "no_tests"}.get(code, "runner_error")
    if frozen_suite is not None:
        # These generated unittest cases have their own module names and must run
        # even when the repository uses custom pytest collection paths or patterns.
        frozen = frozen_suite()
        summary["count"] += frozen.testsRun
        summary["real_started"] += frozen.real_started
        summary["failures"] += len(frozen.failures)
        summary["errors"] += len(frozen.errors)
        summary["skipped"] += len(frozen.skipped)
        summary["project_errors"] = frozen.project_errors
        if code in (0, 5) and frozen.testsRun:
            code = 0 if frozen.wasSuccessful() else 1
            status = "passed" if code == 0 else "tests_failed"
    summary["status"] = status
    if os.environ.get("REPAIR_TEST_OUTCOMES"):
        summary["outcomes"] = {nodeid: report.outcomes.get(nodeid, "not_run")
                               for nodeid in report.collected | report.outcomes.keys()}
    Path("/reports/pytest.json").write_text(json.dumps(summary, ensure_ascii=False))
    return code
