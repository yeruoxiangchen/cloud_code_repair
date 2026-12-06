"""Scheduling, version lineage and transport regressions for the workbench."""

import asyncio
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
import zipfile

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from repair_diff import diff_lines, validate_feedback
from repair_dispatch import Dispatcher, StaleAttempt
from repair_runner import Attempt, RPC, process_assignments
from repair_snapshot import MAX_ZIP, pasted_snapshot
from repair_store import Store
from repair_web import Workbench


class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.addCleanup(self.store.db.close)
        self.now = 1000
        self.d = Dispatcher(self.store, 2, 6, 3, lambda: self.now)
        for name in ("left", "right", "spare"):
            self.d.provision(self.root, name)
        self.store.db.executemany(
            "INSERT INTO users(id,name,password) VALUES(?,?,'test')", [(1, "a"), (2, "b"), (3, "c")]
        )

    def new(self, owner=1):
        return self.store.submit(owner, "example", "fix", uuid4().hex)

    def claim(self, runner):
        return self.d.claim(runner, runner)

    def finish(self, runner, job):
        self.d.finish(
            runner,
            job["attempt"],
            {"state": "review", "patch": base64.b64encode(b"candidate").decode(), "final_seq": 0},
        )

    def test_pasted_source_and_optional_tests_keep_original_text(self):
        code = "# 原样保留\r\ndef add(a, b):\r\n    return a - b  "
        tests = "import unittest\nfrom 加减 import add\n"
        for supplied, names in [("", ["加减.py"]), (tests, ["加减.py", "test_加减.py"])]:
            blob = pasted_snapshot("加减.py", code, supplied)
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                self.assertEqual(archive.namelist(), names)
                self.assertEqual(archive.read("加减.py"), code.encode())
                if supplied:
                    self.assertEqual(archive.read(names[1]), tests.encode())
        for name, value in [
            ("../app.py", "x"),
            ("a\\app.py", "x"),
            ("a.txt", "x"),
            ("app.py", " \n\t"),
            ("app.py", "a\0b"),
            ("app.py", "x" * (MAX_ZIP + 1)),
        ]:
            with self.subTest(filename=name), self.assertRaises(ValueError):
                pasted_snapshot(name, value)

    def test_paste_retry_is_atomic_and_snapshots_are_private(self):
        snippet = ("app.py", pasted_snapshot("app.py", "x = 1"))
        key = uuid4().hex

        def submit(owner, data=snippet):
            return self.store.submit(owner, "paste", "fix", key, snippet=data)

        first = submit(1)
        self.assertEqual(submit(1), first)
        project = self.store.owned_task(1, first)["project"]
        self.assertIsNone(self.store.project(2, project))
        with self.assertRaises(ValueError):
            submit(1, ("app.py", pasted_snapshot("app.py", "x = 2")))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM projects").fetchone()[0], 1)
        self.assertEqual(len(self.store.tasks(1)), 1)
        self.assertNotEqual(self.store.owned_task(2, submit(2))["project"], project)
        repeated = self.store.submit(1, "paste", "different fix", uuid4().hex, snippet=snippet)
        self.assertEqual(self.store.owned_task(1, repeated)["project"], project)

    def test_round_robin_borrowing_and_fifo(self):
        a = [self.new() for _ in range(5)]
        x, y = self.claim("left"), self.claim("right")
        self.assertEqual([x["id"], y["id"]], a[:2])
        self.assertIsNone(self.claim("spare"))
        b = [self.new(2) for _ in range(2)]
        c = self.new(3)
        self.finish("left", x)
        z = self.claim("left")
        self.assertEqual(z["id"], b[0])
        self.finish("left", z)
        z = self.claim("left")
        self.assertEqual(z["id"], c)
        self.finish("left", z)
        z = self.claim("left")
        self.assertEqual(z["id"], b[1])
        self.finish("left", z)
        self.assertEqual(self.claim("left")["id"], a[2])

    def test_one_slot_rotates_after_each_account(self):
        self.d.capacity = 1
        a = [self.new() for _ in range(20)]
        first = self.claim("left")
        b = self.new(2)
        self.finish("left", first)
        self.assertEqual(self.claim("right")["id"], b)
        self.assertEqual(self.store.owned_task(1, a[1])["state"], "queued")

    def test_fairness_against_equal_duration_fifo(self):
        # Both policies receive the same 21 jobs. Rounds model equal service time, not GPU throughput.
        backlog = [self.new() for _ in range(20)]
        runners = ["left", "right"]
        wave = [self.claim(name) for name in runners]
        newcomer = self.new(2)
        seen = []
        while any(wave):
            seen.append([x["id"] for x in wave if x])
            for name, job in zip(runners, wave):
                if job:
                    self.finish(name, job)
            wave = [self.claim(name) for name in runners]
        sequence = backlog + [newcomer]
        fifo = [sequence[i : i + 2] for i in range(0, len(sequence), 2)]
        result = {
            "jobs": len(sequence),
            "slots": 2,
            "fifo_first_round": next(n for n, v in enumerate(fifo, 1) if newcomer in v),
            "fair_first_round": next(n for n, v in enumerate(seen, 1) if newcomer in v),
            "fifo_total_rounds": len(fifo),
            "fair_total_rounds": len(seen),
        }
        self.assertEqual((result["fifo_first_round"], result["fair_first_round"]), (11, 2))
        self.assertEqual(result["fifo_total_rounds"], result["fair_total_rounds"])
        print("FAIRNESS " + json.dumps(result), flush=True)

    def test_claim_retry_instance_and_credential_scope(self):
        key = self.new()
        a = self.claim("left")
        self.assertEqual(a, self.claim("left"))
        self.assertIsNone(self.d.claim("left", "another-process"))
        with self.assertRaises(KeyError):
            self.d.sync("right", a["attempt"], [])
        self.assertIsNone(self.d.authenticate("wrong"))
        self.assertEqual(
            self.d.authenticate((self.root / "runner-keys/left.key").read_text().strip()), "left"
        )
        self.assertEqual(self.store.owned_task(1, key)["state"], "running")

    def test_expired_fence_three_attempts_bounds_recovery(self):
        key = self.new()
        for n in range(1, 4):
            runner = "left" if n % 2 else "right"
            a = self.claim(runner)
            self.assertEqual((a["id"], a["number"]), (key, n))
            self.now += 6
            with self.assertRaises(StaleAttempt):
                self.d.finish(runner, a["attempt"], {"state": "failed", "final_seq": 0})
            self.d.expire()
            with self.assertRaises(StaleAttempt):
                self.d.sync(runner, a["attempt"], [])
        self.assertIsNone(self.claim("spare"))
        self.assertEqual(self.store.owned_task(1, key)["state"], "failed")

    def test_log_order_retransmission_heartbeat_and_atomic_finish(self):
        key = self.new()
        a = self.claim("left")["attempt"]
        msg = {"seq": 1, "at": 1001, "kind": "tool", "body": "read verified file"}
        self.now += 5
        self.assertEqual(self.d.sync("left", a, [msg])["ack"], 1)
        self.now += 5
        self.assertEqual(self.d.sync("left", a, [msg])["ack"], 1)
        with self.assertRaises(ValueError):
            self.d.sync("left", a, [{**msg, "body": "different"}])
        with self.assertRaises(ValueError):
            self.d.sync("left", a, [{**msg, "seq": 2}, {**msg, "seq": 4}])
        with self.assertRaises(ValueError):
            self.d.finish("left", a, {"state": "failed", "final_seq": 2})
        self.assertEqual(self.d.owned("left", a)["ack"], 1)
        self.assertEqual(
            self.store.db.execute(
                "SELECT count(*) FROM events WHERE task=? AND kind='tool'", (key,)
            ).fetchone()[0],
            1,
        )
        receipt = {"state": "failed", "final_seq": 1}
        self.assertEqual(self.d.finish("left", a, receipt), self.d.finish("left", a, receipt))
        with self.assertRaises(StaleAttempt):
            self.d.finish("left", a, {**receipt, "note": "changed"})

    def test_cancellation_survives_missing_runner(self):
        key = self.new()
        self.claim("left")
        self.assertEqual(self.store.cancel(1, key), "cancelling")
        self.now += 7
        self.d.expire()
        self.assertIsNone(self.claim("right"))
        self.assertEqual(self.store.owned_task(1, key)["state"], "cancelled")

    def test_legacy_migration_finished_rows_and_orphaned_jobs(self):
        first = self.new()
        second = self.new()
        self.store.db.execute("UPDATE tasks SET state='running' WHERE id=?", (first,))
        self.store.db.execute("DROP TABLE versions")
        other = Store(self.root)
        try:
            d = Dispatcher(other, 2)
            d.reconcile_legacy()
            self.assertEqual(other.version(first)["number"], 1)
            self.assertEqual(other.owned_task(1, first)["state"], "interrupted")
            self.assertEqual(other.owned_task(1, second)["state"], "queued")
        finally:
            other.db.close()

    def test_review_immutable_lineage_idempotency_and_choice(self):
        one = self.new()
        self.finish("left", self.claim("left"))
        f = {"file": "x.py", "line": 1, "side": "new", "text": "+return x", "comment": "zero"}
        k = uuid4().hex
        two = self.store.submit(1, "example", "fix", k, one, f)
        self.assertEqual(two, self.store.submit(1, "example", "fix", k, one, f))
        with self.assertRaises(ValueError):
            self.store.submit(1, "example", "fix", k, one, {**f, "comment": "other"})
        with self.assertRaises(KeyError):
            self.store.submit(2, "example", "fix", uuid4().hex, one, f)
        self.finish("left", self.claim("left"))
        retry = self.store.submit(1, "example", "fix", uuid4().hex, two)
        branch = self.store.submit(1, "example", "fix", uuid4().hex, two, f)
        self.assertEqual(self.store.version(retry)["base"], one)
        self.assertEqual(self.store.version(branch)["base"], two)
        self.assertEqual([v["number"] for v in self.store.versions(1, one)], [1, 2, 3, 4])
        self.store.choose(1, two)
        self.store.choose(1, one)
        self.assertEqual([v["task"] for v in self.store.versions(1, one) if v["chosen"]], [one])
        with self.assertRaises(KeyError):
            self.store.choose(2, two)
        with self.assertRaises(ValueError):
            self.store.choose(1, retry)

    def test_series_freezes_example_and_resolved_issue_across_retries(self):
        url = "https://github.com/example/repo/issues/1"
        with patch("repair_store.example_blob", return_value=b"original snapshot"):
            first = self.store.submit(1, "example", url, "first-run")
        self.finish("left", self.claim("left"))
        child = self.store.submit(1, "example", url, "second-run", first)
        series = self.store.version(child)["series"]
        with patch("repair_store.example_blob", side_effect=AssertionError("snapshot regenerated")):
            inputs = self.store.series_input(series, "example")
            self.assertEqual(inputs["example"], b"original snapshot")
        service = Workbench(None, self.store, self.d)
        service.resolve_issue = AsyncMock(side_effect=["frozen description", "changed upstream"])
        self.assertEqual(asyncio.run(service.frozen_issue(url, inputs)), "frozen description")
        self.assertEqual(
            asyncio.run(service.frozen_issue(url, self.store.series_input(series, "example"))),
            "frozen description",
        )
        service.resolve_issue.assert_awaited_once()

    def test_addressable_lines_new_old_quoted_and_binary(self):
        patch = (
            'diff --git a/x b/x\n--- "a/\\344\\270\\255.py"\n+++ "b/\\344\\270\\255.py"\n'
            "@@ -4,2 +4,2 @@\n--- old text\n++++ new text\n context\n"
        ).encode()
        self.assertEqual(
            [(x["side"], x["line"], x["file"]) for x in diff_lines(patch) if "line" in x],
            [("old", 4, "中.py"), ("new", 4, "中.py"), ("new", 5, "中.py")],
        )
        with self.assertRaises(ValueError):
            validate_feedback(
                b"GIT binary patch\n", {"side": "old", "line": 1, "file": "x", "comment": "edit"}
            )


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_local_budget_releases_execution_and_rotates_claim_identity(self):
        instances = []
        cancelled = asyncio.Event()

        class Unreachable:
            async def call(self, path, data=None):
                if path == "claim":
                    instances.append(data["instance"])
                    if len(instances) == 2:
                        raise asyncio.CancelledError()
                    return {"id": uuid4().hex, "attempt": uuid4().hex, "number": 1, "ttl": 0.1}
                if path.endswith("/input"):
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.set()
                if path.endswith("/sync"):
                    await asyncio.Event().wait()
                raise AssertionError(path)

        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(process_assignments(Unreachable(), None, Path(".")), 2)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(len(set(instances)), 2)

    async def test_real_http_lost_event_and_result_ack_are_replayed_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root)
            self.addCleanup(store.db.close)
            d = Dispatcher(store, 1, 10)
            d.provision(root, "r")
            store.db.execute("INSERT INTO users VALUES(1,'user','test')")
            key = store.submit(1, "example", "repair", "test-transport")
            assignment = d.claim("r", "instance")
            dropped = {"sync": 0, "finish": 0}
            delivered = {"sync": 0, "finish": 0}
            empty = hashlib.sha256(b"").hexdigest()

            async def endpoint(req):
                op = req.match_info["op"]
                if op == "input":
                    return web.json_response(
                        {
                            "id": key,
                            "issue": "test",
                            "demo": False,
                            "source": "",
                            "source_sha256": empty,
                            "parent_patch": "",
                            "parent_sha256": empty,
                        }
                    )
                payload = await req.json()
                if op == "sync":
                    r = d.sync("r", assignment["attempt"], payload["events"])
                else:
                    r = d.finish("r", assignment["attempt"], payload)
                if op == "finish" or payload.get("events"):
                    delivered[op] += 1
                    if not dropped[op]:
                        dropped[op] += 1
                        req.transport.close()  # Simulate disconnection after committing the request.
                return web.json_response(r)

            class Task:
                async def run(self, job, blob, parent, folder, emit):
                    emit("tool", "read module")
                    await asyncio.sleep(0.02)
                    return {"state": "review", "note": "captured"}

            app = web.Application()
            app.router.add_route("*", "/runner/attempts/{id}/{op}", endpoint)
            async with TestServer(app) as server, aiohttp.ClientSession() as client:
                rpc = RPC(str(server.make_url("/")), client)
                await Attempt(assignment, rpc, Task(), root).run()
            self.assertEqual(dropped, {"sync": 1, "finish": 1})
            self.assertEqual(delivered, {"sync": 2, "finish": 2})
            self.assertEqual(store.owned_task(1, key)["state"], "review")
            self.assertEqual(
                store.db.execute("SELECT count(*) FROM events WHERE body='read module'").fetchone()[0], 1
            )
            self.assertEqual(
                store.db.execute("SELECT count(*) FROM events WHERE body='captured'").fetchone()[0], 1
            )


if __name__ == "__main__":
    unittest.main()
