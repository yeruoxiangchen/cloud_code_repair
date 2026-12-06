"""Exercise the repaired repository adapter without consuming model calls."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile

from evaluate_swt import DATA, ROOT, Repository, RepositoryEngine, clone_snapshot, run_label, save


async def main(output, prepared):
    output.mkdir(parents=True, exist_ok=True)
    report = {}
    flask = Repository("swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest", "pallets/flask", run_label(output))
    workspace = output / "flask"
    clone_snapshot(prepared / "cases/pallets__flask-4992/original", workspace)
    protected = workspace / "tests/test_config.py"
    before = hashlib.sha256(protected.read_bytes()).hexdigest()
    command = (
        "import errno,json,subprocess\n"
        "try:\n open('/work/tests/test_config.py','a').write('unexpected change')\n"
        "except OSError as exc:\n assert exc.errno==errno.EROFS, repr(exc)\n"
        "else:\n raise AssertionError('original tests were writable')\n"
        "p=subprocess.run(['/tools/rg','from_file','/work/src/flask/config.py'],capture_output=True,text=True)\n"
        "assert p.returncode==0 and 'from_file' in p.stdout\n"
        "print(json.dumps({'original_tests_read_only':True,'rg_search':True}))\n"
    )
    container = flask.create(workspace, writable=True, command=["python3", "-B", "-c", command])
    try:
        container.start()
        code = container.wait(timeout=30)["StatusCode"]
        log = container.logs().decode(errors="replace")
        if code:
            raise RuntimeError(log)
        report["readonly_and_search"] = json.loads(log)
        assert before == hashlib.sha256(protected.read_bytes()).hexdigest()
    finally:
        flask.close()

    requests = Repository("swebench/sweb.eval.x86_64.psf_1776_requests-3362:latest", "psf/requests", run_label(output))
    workspace = output / "requests"
    clone_snapshot(prepared / "cases/psf__requests-3362/original", workspace)
    checks = output / "checks"
    checks.mkdir()
    test = (
        "import unittest,io\nfrom requests import Response\n"
        "class Reproduction(unittest.TestCase):\n def test_unicode(self):\n"
        "  r=Response();r.raw=io.BytesIO(b'the content');r.encoding=None\n"
        "  self.assertTrue(all(isinstance(c,str) for c in r.iter_content(decode_unicode=True)))\n"
    )
    (checks / "test_reproduction.py").write_text(test)
    try:
        independent = await requests.run_suite(workspace, [], checks, bundle=True)
        container = requests.create(workspace, checks, writable=True,
            command=["python3", "-m", "unittest", "discover", "-s", "/checks", "-v"])
        try:
            container.start()
            code = container.wait(timeout=30)["StatusCode"]
            raw = container.logs().decode(errors="replace")
            from evaluate_swt import parse_probe
            agent = parse_probe(raw, code)
        finally:
            container.remove(force=True)
            requests.containers.discard(container.id)
        fields = ("exit", "count", "failures", "errors", "real_started", "completed")
        assert {k: independent[k] for k in fields} == {k: agent[k] for k in fields}
        assert independent["count"] == 1 and independent["failures"] == 1
        report["agent_verifier_environment_agreement"] = {k: agent[k] for k in fields}

        class ExhaustedEngine(RepositoryEngine):
            async def run_agent(self, agent, proc, job, publish, reproduction):
                usage["budget_exhausted"] = True
                raise RuntimeError("Injected model-call budget exhaustion")
        usage = {"model_calls": 12, "model_call_limit": 12, "prompt_tokens": 0, "completion_tokens": 0, "model_seconds": 0}
        events = []
        with tempfile.TemporaryDirectory(dir=DATA / "tmp", prefix="swt-") as temp:
            engine = ExhaustedEngine(Path(temp), DATA / "bin/opencode", 0, "unused", repository=requests)
            await engine.start()
            try:
                answer = await engine.execute_agent({"issue": "runtime fault injection"}, workspace,
                    output / "budget-agent", lambda *event: events.append(event), usage,
                    {"directory": str(checks), "code": test, "baseline": independent})
                assert "budget exhaustion" in answer
                assert not engine.tokens
                assert events
                report["budget_exhaustion"] = {"passed": True, "model_calls_consumed": 0,
                    "candidate_retained": (workspace / "requests/models.py").is_file(), "tokens_released": True}
            finally:
                await engine.close()
    finally:
        requests.close()

    django = Repository("swebench/sweb.eval.x86_64.django_1776_django-14787:latest", "django/django", run_label(output))
    workspace = output / "django"
    clone_snapshot(prepared / "cases/django__django-14787/original", workspace)
    checks = output / "django-checks"
    checks.mkdir()
    (checks / "test_html.py").write_text("import unittest\nfrom django.utils.html import escape\n"
        "class Html(unittest.TestCase):\n def test_escape(self): self.assertEqual(escape('<b>'), '&lt;b&gt;')\n")
    try:
        result = await django.run_suite(workspace, [], checks, bundle=True, measure=True,
                                       coverage_targets=[{"path": "django/utils/html.py"}])
        assert result["exit"] == 0 and result["count"] == 1, result["log"]
        import ast
        source = workspace / "django/utils/html.py"
        line = next(n.lineno for n in ast.walk(ast.parse(source.read_text())) if isinstance(n, ast.FunctionDef) and n.name == "escape")
        files = result["coverage"]["files"]
        hits = files.get("/work/django/utils/html.py", files.get("django/utils/html.py", {}))["executed_lines"]
        assert line in hits, "Framework setup occurred before coverage collection"
        report["django_setup_within_coverage"] = {"passed": True, "function_definition_line": line,
            "definition_covered": True, "generated_tests": 1}
    finally:
        django.close()
    report["passed"] = True
    save(output / "report.json", report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runtime_contract_r3")
    parser.add_argument("--prepared", type=Path, default=ROOT / "preflight_r4")
    args = parser.parse_args()
    asyncio.run(main(args.output, args.prepared))
