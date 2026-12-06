"""End-to-end check for independently launched controller and GPU node."""

import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import Request
from uuid import uuid4

from acceptance_feedback import source
from acceptance_recovery import Client, HERE, ROOT, completed, until


def stop(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=45)


def main():
    proof = Path(sys.argv[1]).resolve()
    if proof.parent != ROOT / "checks" or not proof.name.startswith("multi-"):
        raise ValueError("需要本项目独立验收目录")
    runtime = json.loads((proof / "acceptance.json").read_text())["runtime"]
    work = Path(tempfile.mkdtemp(dir=proof, prefix="split-"))
    control = work / "controller"
    node = work / "node"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = Client(port)
    web = [sys.executable, "-B", str(HERE / "repair_web.py"), "--data-dir", str(control)]
    key = Path(subprocess.check_output([*web, "add-runner", "gpu-station"], text=True).strip())
    node.mkdir(mode=0o700)
    node_key = node / "credential.key"
    shutil.copyfile(key, node_key)
    node_key.chmod(0o600)
    report = {"state": "running"}
    server = node_proc = None

    def start_server(output):
        proc = subprocess.Popen(
            [*web, "serve", "--port", str(port), "--workers", "1", "--lease-seconds", "35"],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        return proc

    def ready():
        if server.poll() is not None:
            raise RuntimeError("Controller exited")
        if not (control / "accounts/alice.password").exists():
            return False
        try:
            client.login(control, "alice")
            return True
        except URLError:
            return False

    try:
        with (work / "web.log").open("w") as web_log, (work / "node.log").open("w") as node_log:
            server = start_server(web_log)
            until(ready, 40)
            node_proc = subprocess.Popen(
                [
                    "bash",
                    str(HERE / "run_node.sh"),
                    str(runtime["gpu"]),
                    f"http://127.0.0.1:{port}",
                    str(node_key),
                ],
                env={**os.environ, "REPAIR_NODE_DIR": str(node)},
                stdout=node_log,
                stderr=subprocess.STDOUT,
            )
            with sqlite3.connect(control / "workbench.sqlite3", isolation_level=None) as db:

                def registered():
                    if node_proc.poll() is not None:
                        raise RuntimeError(f"node exited; see {node_log.name}")
                    return db.execute(
                        "SELECT last_seen FROM runners WHERE name='gpu-station'"
                    ).fetchone()[0]

                until(registered, 180)
                req = Request(
                    client.base + "projects?name=timeout-service",
                    source(),
                    headers={"X-Workbench": "1", "Content-Type": "application/zip"},
                )
                with client.http.open(req, timeout=8) as res:
                    project = json.load(res)["id"]
                task = client.request(
                    "tasks",
                    {
                        "project": project,
                        "request_key": uuid4().hex,
                        "issue": "Fix timeout_config.resolve_timeout. Only None should use the default. An explicit 0 disables the timeout. Keep the tests and run python3 -m unittest -v.",
                    },
                )["id"]
                until(
                    lambda: db.execute(
                        "SELECT 1 FROM model_calls WHERE task=? AND finished IS NULL", (task,)
                    ).fetchone(),
                    180,
                )
                attempt = db.execute("SELECT id FROM attempts WHERE task=?", (task,)).fetchone()[0]
                run = Path((node / "latest-run").read_text().strip())
                child_pids = [int((run / f).read_text()) for f in ("model.pid", "runner-1.pid")]
                old_web = server.pid
                start = time.monotonic()
                server.kill()
                server.wait(timeout=15)
                time.sleep(2.0)  # Exceeds three Runner sync intervals, stays inside the 35-second lease.
                assert node_proc.poll() is None and all(
                    Path("/proc", str(pid), "status").exists() for pid in child_pids
                )
                server = start_server(web_log)
                until(ready, 20)
                down = time.monotonic() - start
                assert down < 35 and server.pid != old_web
                task_result = until(lambda: completed(client, task), 420)
                assert task_result["state"] == "passed", task_result
                assert (
                    len(task_result["attempts"]) == 1
                    and task_result["attempts"][0]["runner"] == "gpu-station"
                )
                assert (
                    node / "slot-1" / "jobs" / task / attempt / "workspace/timeout_config.py"
                ).exists()
                assert not (control / "jobs").exists() and not list(node.rglob("workbench.sqlite3"))
                assert all(Path("/proc", str(pid), "status").exists() for pid in child_pids)
                report.update(
                    state="passed",
                    task=task,
                    controller_outage_seconds=round(down, 3),
                    attempts=1,
                    model_and_runner_survived=True,
                    source_transferred_by_http=True,
                    runner_has_control_database=False,
                    tests=task_result["verification"]["after"]["count"],
                    topology="one physical host, separately launched HTTP controller and GPU node, separate data directories",
                )
    except BaseException as exc:
        report.update(state="failed", error=repr(exc))
        raise
    finally:
        stop(node_proc)
        stop(server)
        (proof / "split.json").write_text(json.dumps(report, indent=2))
    print(proof / "split.json")


if __name__ == "__main__":
    main()
