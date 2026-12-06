"""Run the complete local workbench suite and release its processes on exit."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time

from acceptance_recovery import HERE, ROOT, server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gpu", type=int)
    args = parser.parse_args()
    os.umask(0o077)
    if args.gpu < 0:
        parser.error("GPU 编号应大于等于零")
    (ROOT / "checks").mkdir(mode=0o700, parents=True, exist_ok=True)
    proof = Path(
        tempfile.mkdtemp(
            prefix="multi-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-",
            dir=ROOT / "checks",
        )
    )
    print(proof, flush=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = {"gpu": args.gpu, "port": port}
    code = hashlib.sha256()
    for pattern in ("*.py", "*.cjs", "*.mjs", "*.sh", "workbench/*", "example/*.py"):
        for path in sorted(HERE.glob(pattern)):
            if path.is_file():
                code.update(os.fsencode(path.relative_to(HERE)) + b"\0" + path.read_bytes() + b"\0")
    report = {
        "state": "running",
        "stage": "starting",
        "source_sha256": code.hexdigest(),
        "steps": {},
        "directory": str(proof),
    }
    out = proof / "full.json"

    def save():
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        tmp.replace(out)

    def step(label, cmd, seconds):
        report["stage"] = label
        save()
        print(label, flush=True)
        start = time.monotonic()
        with (proof / (label + ".log")).open("w") as log:
            proc = subprocess.Popen(
                cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
            )
            try:
                status = proc.wait(timeout=seconds)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=25)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
        report["steps"][label] = {"returncode": status, "seconds": round(time.monotonic() - start, 2)}
        save()
        if status:
            raise RuntimeError(f"{label} failed; see {log.name}")

    def terminate(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, terminate)
    start = time.monotonic()
    py = [sys.executable, "-B"]
    try:
        step("protocol-tests", [*py, "-m", "unittest", "-v", "test_runner_platform", "test_selftest",
                                "test_quality", "test_localize", "test_project_tests", "test_context"], 240)
        with server(proof, cfg, "browser-server", lease_seconds=15):
            step("browser-parallel", ["node", "acceptance.cjs", str(proof)], 650)
            step(
                "legacy-replay",
                [
                    *py,
                    "verify_demo.py",
                    str(proof / "alice.patch"),
                    "--output",
                    str(proof / "legacy.json"),
                ],
                60,
            )
            step("browser-review", ["node", "acceptance_review.cjs", str(proof)], 1150)
        step("fault-recovery", [*py, "acceptance_recovery.py", str(proof)], 1600)
        step("standalone-node", [*py, "acceptance_split.py", str(proof)], 700)
        details = {
            name: json.loads((proof / (name + ".json")).read_text())
            for name in ("acceptance", "review", "recovery", "split", "legacy")
        }
        assert all(
            details[k]["state"] == "passed" for k in ("acceptance", "review", "recovery", "split")
        )
        assert details["legacy"]["success"]
        report.update(
            state="passed",
            stage="finished",
            protocol_cases=int(
                re.search(r"Ran (\d+) tests?", (proof / "protocol-tests.log").read_text())[1]
            ),
            fairness_control=json.loads(
                re.search(r"FAIRNESS (\{[^\n]*\})", (proof / "protocol-tests.log").read_text())[1]
            ),
            model_overlap_s=details["acceptance"]["task_overlap_s"],
            dual_slot_samples=details["acceptance"]["simultaneous_model_samples"],
            feedback=details["review"]["independent"],
            fairness=details["recovery"]["fairness"],
            controller_restart=details["recovery"]["controller_restart"],
            standalone_attempts=details["split"]["attempts"],
        )
    except BaseException as exc:
        report.update(state="failed", error=repr(exc))
        raise
    finally:
        report["elapsed_s"] = round(time.monotonic() - start, 2)
        save()
    print(out, flush=True)


if __name__ == "__main__":
    main()
