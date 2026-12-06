"""Independent authenticated pull Runner. The controller is its only source of tasks."""

import argparse
import asyncio
import base64
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import time
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

from repair_engine import Engine

ROOT = Path(os.environ.get("REPAIR_ROOT", "/data/zjr/cloud_code_repair"))


class Reassigned(Exception):
    """The controller revoked this attempt or its lease elapsed."""


class Transport(Exception):
    """Temporary network or server failure."""


class RPC:
    def __init__(self, controller, client):
        self.url = controller.rstrip("/") + "/runner/"
        self.client = client

    async def call(self, path, data=None):
        try:
            async with self.client.request(
                "POST" if data is not None else "GET",
                self.url + path,
                json=data,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=50 if data is None else 8),
            ) as res:
                if res.status in (404, 409):
                    raise Reassigned()
                if res.status >= 500 or res.status == 429:
                    raise Transport(f"HTTP {res.status}")
                if res.status != 200:
                    raise ValueError(f"Controller HTTP {res.status}: {(await res.text())[:220]}")
                return await res.json()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise Transport(str(exc)) from exc


class Attempt:
    def __init__(self, assignment, rpc, engine, root):
        self.job, self.id = assignment["id"], assignment["attempt"]
        if not all(re.fullmatch("[0-9a-f]{32}", x) for x in (self.job, self.id)):
            raise ValueError("无效的执行编号")
        self.rpc, self.engine, self.root = rpc, engine, root
        self.prefix = "attempts/" + self.id + "/"
        self.ttl = assignment["ttl"]
        self.deadline = time.monotonic() + self.ttl
        self.events = []
        self.ack = 0

    def emit(self, kind, body):
        self.events.append(
            {"seq": len(self.events) + 1, "kind": kind, "body": body[:6000], "at": time.time()}
        )

    async def request(self, operation, payload=None):
        while True:
            sent = time.monotonic()
            try:
                if operation == "input":
                    return await self.rpc.call(self.prefix + operation, payload)
                remaining = self.deadline - sent
                if remaining <= 0:
                    raise Reassigned()
                async with asyncio.timeout(remaining):
                    result = await self.rpc.call(self.prefix + operation, payload)
                if operation == "sync":
                    # Base the local estimate on the actual successful transmission, including a retransmission.
                    self.deadline = sent + result["ttl"]
                return result
            except (Transport, TimeoutError):
                if time.monotonic() + 0.3 >= self.deadline:
                    raise Reassigned() from None
                await asyncio.sleep(0.3)

    async def sync(self):
        sent = self.events[self.ack : self.ack + 100]
        res = await self.request("sync", {"events": sent})
        if res["ack"] != self.ack + len(sent):
            raise Reassigned("本地日志游标与 Controller 不一致")
        self.ack = res["ack"]
        return res["state"]

    async def execute(self):
        try:
            async with asyncio.timeout(480):
                job = await self.request("input")
                if job["id"] != self.job:
                    raise ValueError("分配与源码不匹配")
                blob = base64.b64decode(job.pop("source"), validate=True)
                patch = base64.b64decode(job.pop("parent_patch"), validate=True)
                if (
                    hashlib.sha256(blob).hexdigest() != job["source_sha256"]
                    or hashlib.sha256(patch).hexdigest() != job["parent_sha256"]
                ):
                    raise ValueError("输入文件校验失败")
                return await self.engine.run(
                    job, blob, patch, self.root / "jobs" / self.job / self.id, self.emit
                )
        except Reassigned:
            raise
        except Exception as exc:
            return {"state": "failed", "note": "执行失败 · " + (str(exc) or type(exc).__name__)[:260]}

    async def run(self):
        work = asyncio.create_task(self.execute())
        try:
            while True:
                state = await self.sync()
                if state == "cancelling":
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
                    result = {"state": "cancelled", "note": "任务已取消"}
                    break
                if work.done():
                    result = work.result()
                    break
                await asyncio.wait({work}, timeout=min(0.6, self.ttl / 4))
            while self.ack < len(self.events):
                await self.sync()
            result["patch"] = base64.b64encode(result.pop("patch", b"")).decode()
            result["final_seq"] = self.ack
            # Repeating the identical receipt is safe even if a preceding response was lost.
            await self.request("finish", result)
        finally:
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)


async def process_assignments(rpc, engine, work_dir):
    instance = uuid4().hex
    while True:
        try:
            assignment = await rpc.call("claim", {"instance": instance})
            if assignment:
                print(
                    f"task={assignment['id']} attempt={assignment['number']} acquired",
                    flush=True,
                )
                await Attempt(assignment, rpc, engine, work_dir).run()
        except Transport:
            await asyncio.sleep(0.5)
        except Reassigned:
            # An unacknowledged heartbeat may have extended the server-side lease. A new
            # claim identity cannot reopen that abandoned attempt with an empty local outbox.
            instance = uuid4().hex
            print("Controller ended lease; released local execution", flush=True)


async def serve(args, socket_root):
    engine = Engine(socket_root, args.binary, args.model_port, args.model_key_file.read_text().strip())
    await engine.start()
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer " + args.key_file.read_text().strip()},
            timeout=aiohttp.ClientTimeout(total=8),
            trust_env=False,
        ) as client:
            rpc = RPC(args.controller, client)
            await process_assignments(rpc, engine, args.work_dir)
    finally:
        await engine.close()


async def run(args, sockets):
    task = asyncio.create_task(serve(args, sockets))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", required=True)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--model-port", required=True, type=int)
    parser.add_argument("--model-key-file", required=True, type=Path)
    parser.add_argument("--binary", type=Path, default=ROOT / "bin/opencode")
    args = parser.parse_args()
    target = urlsplit(args.controller)
    if (
        target.scheme not in ("http", "https")
        or not target.hostname
        or target.username
        or target.query
        or target.fragment
    ):
        parser.error("请指定 Controller 的 HTTP(S) 地址")
    args.work_dir = args.work_dir.resolve()
    args.work_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (args.work_dir / "node.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("该节点目录已在使用")
        sockets = ROOT / "tmp" / ("node-" + hashlib.sha256(os.fsencode(args.work_dir)).hexdigest()[:16])
        if sockets.exists():
            shutil.rmtree(sockets)
        sockets.mkdir(mode=0o700, parents=True)
        try:
            asyncio.run(run(args, sockets))
        finally:
            shutil.rmtree(sockets, ignore_errors=True)


if __name__ == "__main__":
    main()
