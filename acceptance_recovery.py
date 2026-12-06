"""Exercise same-owner parallelism and a real worker crash in an acceptance-only runtime."""

from contextlib import contextmanager
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from urllib.error import URLError, HTTPError
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4


ROOT = Path("/data/zjr/cloud_code_repair")
HERE = Path(__file__).resolve().parent


def until(condition, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(0.2)
    raise TimeoutError(condition.__name__)


class Client:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}/api/"
        self.http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(self, route, data=None):
        req = Request(
            self.base + route,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"X-Workbench": "1", "Content-Type": "application/json"},
        )
        with self.http.open(req, timeout=8) as res:
            return json.load(res)

    def login(self, folder, name):
        password = (folder / "accounts" / (name + ".password")).read_text().strip()
        self.request("login", {"username": name, "password": password})

    def submit(self):
        issue = (
            "Fix the duplicated receipt billing in usage.py. Count only the first receipt per request_id. "
            "Preserve different request_ids with equal amounts. Run python3 -m unittest -v."
        )
        return self.request("tasks", {"project": "example", "issue": issue, "request_key": uuid4().hex})[
            "id"
        ]


@contextmanager
def server(directory, runtime, label, lease_seconds=6):
    data = directory / "platform"
    cmd = ["bash", str(HERE / "run_platform.sh"), str(runtime["gpu"]), str(runtime["port"]), "2"]
    env = {
        **os.environ,
        "REPAIR_DATA_DIR": str(data),
        "REPAIR_BIND": "127.0.0.1",
        "REPAIR_HTTPS": "0",
        "REPAIR_LEASE_SECONDS": str(lease_seconds),
    }
    with (directory / (label + ".log")).open("w") as log:
        proc = subprocess.Popen(cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT, env=env)
        try:

            def ready():
                if proc.poll() is not None:
                    raise RuntimeError(f"{label} exited; see {log.name}")
                if not (data / "latest-run").is_file():
                    return False
                run = Path((data / "latest-run").read_text().strip())
                path = run / "web.pid"
                if not path.is_file():
                    return False
                pid = int(path.read_text())
                status = Path(f"/proc/{pid}/status")
                if not status.exists() or f"PPid:\t{proc.pid}\n" not in status.read_text():
                    return False
                try:
                    with build_opener(ProxyHandler({})).open(
                        f"http://127.0.0.1:{runtime['port']}/", timeout=2
                    ) as r:
                        return pid if r.status == 200 else False
                except URLError:
                    return False

            yield proc, until(ready, 200)
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=35)


def runner_status(port, key, attempt, action, payload):
    req = Request(
        f"http://127.0.0.1:{port}/runner/attempts/{attempt}/{action}",
        data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=5) as res:
            return res.status
    except HTTPError as res:
        return res.code


def completed(client, key):
    row = client.request("tasks/" + key)
    return row if row["state"] not in ("queued", "running", "cancelling") else None


def check_resume(client, key):
    route = client.base + "tasks/" + key + "/events"

    def read(res, limit=None):
        result = []
        for raw in res:
            if raw.startswith(b"data: "):
                event = json.loads(raw[6:])
                if "seq" in event:
                    result.append(event["seq"])
                if limit and len(result) == limit:
                    break
        return result

    with client.http.open(route, timeout=5) as res:
        first = read(res, 2)
    with client.http.open(Request(route, headers={"Last-Event-ID": str(first[-1])}), timeout=5) as res:
        later = read(res)
    full = [e["seq"] for e in client.request("tasks/" + key + "/events?format=json")]
    assert first + later == full and len(set(full)) == len(full)
    return len(full)


def main():
    folder = Path(sys.argv[1]).resolve()
    if folder.parent != ROOT / "checks" or not folder.name.startswith("multi-"):
        raise ValueError("需要独立的双账号验收目录")
    browser = json.loads((folder / "acceptance.json").read_text())
    assert browser["state"] == "passed"
    cfg, data = browser["runtime"], folder / "platform"
    a, b = Client(cfg["port"]), Client(cfg["port"])
    report = {"state": "running"}
    out = folder / "recovery.json"

    def save():
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False))

    save()
    try:
        with sqlite3.connect(data / "workbench.sqlite3", isolation_level=None) as db:
            db.row_factory = sqlite3.Row
            with server(folder, cfg, "recovery-before") as (launcher, web_pid):
                until(
                    lambda: (
                        not db.execute(
                            "SELECT 1 FROM tasks WHERE state IN ('queued','running','cancelling')"
                        ).fetchone()
                    ),
                    420,
                )
                a.login(data, "alice")
                b.login(data, "bob")
                first, second = a.submit(), a.submit()
                until(
                    lambda: (
                        db.execute(
                            "SELECT count(distinct task) FROM model_calls WHERE finished IS NULL AND task IN (?,?)",
                            (first, second),
                        ).fetchone()[0]
                        == 2
                    )
                )
                ahead = [a.submit(), a.submit()]
                later = b.submit()
                assert all(a.request("tasks/" + t)["state"] == "queued" for t in ahead)
                assert b.request("tasks/" + later)["state"] == "queued"
                lease = db.execute(
                    "SELECT * FROM attempts WHERE task=? AND state='leased'", (first,)
                ).fetchone()
                run = Path((data / "latest-run").read_text().strip())
                n = lease["runner"].split("-")[-1]
                pid = int((run / f"runner-{n}.pid").read_text())
                proc = Path("/proc") / str(pid)
                assert f"PPid:\t{launcher.pid}\n" in (proc / "status").read_text()
                args = (proc / "cmdline").read_bytes().split(b"\0")
                assert (
                    str(HERE / "repair_runner.py").encode() in args
                    and str(data / "nodes" / lease["runner"]).encode() in args
                )
                os.kill(pid, signal.SIGKILL)
                assert a.request("me")["username"] == "alice" and (Path("/proc") / str(web_pid)).exists()
                a.request("tasks/" + second + "/cancel", {})
                until(lambda: b.request("tasks/" + later)["started"])
                assert all(a.request("tasks/" + t)["started"] is None for t in ahead)
                for t in ahead:
                    a.request("tasks/" + t + "/cancel", {})
                assert until(lambda: completed(a, second))["state"] == "cancelled"
                result_b = until(lambda: completed(b, later), 420)
                assert result_b["state"] == "passed", result_b
                until(
                    lambda: (
                        db.execute("SELECT count(*) FROM attempts WHERE task=?", (first,)).fetchone()[0]
                        == 2
                    ),
                    90,
                )
                old_key = (data / "runner-keys" / (lease["runner"] + ".key")).read_text().strip()
                stale = [
                    runner_status(cfg["port"], old_key, lease["id"], "sync", {"events": []}),
                    runner_status(
                        cfg["port"], old_key, lease["id"], "finish", {"state": "failed", "final_seq": 0}
                    ),
                ]
                assert stale == [409, 409], stale
                result_a = until(lambda: completed(a, first), 420)
                assert result_a["state"] == "passed" and result_a["verification"]["after"]["count"] == 6
                spans = [
                    dict(x)
                    for x in db.execute(
                        "SELECT number,runner,state,started,expires,ended FROM attempts WHERE task=? ORDER BY number",
                        (first,),
                    )
                ]
                assert [x["state"] for x in spans] == ["expired", "finished"] and spans[0][
                    "runner"
                ] != spans[1]["runner"]
                report.update(
                    same_owner_parallel=True,
                    runner_crash={
                        "task": first,
                        "attempts": spans,
                        "stale_receipt_http": stale,
                        "service_stayed_available": True,
                        "verified_tests": 6,
                    },
                    fairness={
                        "earlier_alice_backlog": len(ahead),
                        "bob_next": True,
                        "bob_wait_seconds": round(result_b["started"] - result_b["created"], 3),
                    },
                    resumed_sse_events=check_resume(a, first),
                )
                save()
                active = a.submit()
                until(
                    lambda: db.execute(
                        "SELECT 1 FROM model_calls WHERE task=? AND finished IS NULL", (active,)
                    ).fetchone()
                )
                waiting = b.submit()
                assert b.request("tasks/" + waiting)["state"] == "queued"
                os.kill(web_pid, signal.SIGKILL)
                assert launcher.wait(timeout=35) != 0
            with server(folder, cfg, "recovery-after"):
                assert (
                    a.request("tasks/" + browser["tasks"]["alice"])["has_patch"]
                    and b.request("tasks/" + browser["tasks"]["bob"])["has_patch"]
                )
                repaired = until(lambda: completed(a, active), 420)
                queued = until(lambda: completed(b, waiting), 420)
                assert repaired["state"] == queued["state"] == "passed", (repaired, queued)
                counts = [
                    db.execute("SELECT count(*) FROM attempts WHERE task=?", (k,)).fetchone()[0]
                    for k in (active, waiting)
                ]
                assert counts == [2, 1], counts
                report.update(
                    controller_restart={
                        "active_recovered_attempts": counts[0],
                        "queued_executions": counts[1],
                        "both_patches_passed": True,
                        "previous_patches_visible": True,
                    }
                )
            report["state"] = "passed"
    except BaseException as exc:
        report.update(state="failed", error=repr(exc))
        raise
    finally:
        save()
    print(out, flush=True)


if __name__ == "__main__":
    main()
