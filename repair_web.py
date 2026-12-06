"""Authenticated, single-host workbench for private OpenCode jobs."""

import argparse
import base64
import hashlib
from itertools import islice
import asyncio
import fcntl
import io
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from urllib.parse import quote, urlsplit
from urllib.request import getproxies, proxy_bypass
import zipfile

import aiohttp
from aiohttp import web
from werkzeug.security import check_password_hash

from repair_dispatch import Dispatcher, StaleAttempt
from repair_diff import diff_lines, validate_feedback
from repair_snapshot import MAX_ZIP, example_blob, normalize, pasted_snapshot
from repair_revision import parent_evidence
from repair_store import DEMO, TERMINAL, Store

ROOT = Path(os.environ.get("REPAIR_ROOT", "/data/zjr/cloud_code_repair"))
STATIC = Path(__file__).resolve().parent / "workbench"
COOKIE = "repair_session"
SLUG = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
GITHUB_REPO = re.compile(r"https://github\.com/" + SLUG + "/" + SLUG + r"/?")
GITHUB_ISSUE = re.compile(r"https://github\.com/" + SLUG + "/" + SLUG + r"/issues/([1-9][0-9]*)/?")
USERNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}")
service_key = web.AppKey("service", object)


def response(data, status=200):
    return web.json_response(data, status=status, dumps=lambda v: json.dumps(v, ensure_ascii=False))


def fail(status, message):
    return response({"error": message}, status)


async def json_object(request):
    value = await request.json()
    if not isinstance(value, dict):
        raise ValueError("请求内容应为 JSON 对象")
    return value


@web.middleware
async def guard(request, handler):
    service = request.app[service_key]
    if request.path.startswith("/runner/"):
        auth = request.headers.get("Authorization", "")
        runner = service.dispatch.authenticate(auth[7:]) if auth.startswith("Bearer ") else None
        if not runner:
            return fail(401, "Runner 身份无效")
        request["runner"] = runner
    elif request.path.startswith("/api/"):
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("Origin")
            if request.headers.get("X-Workbench") != "1" or (
                origin
                and (
                    urlsplit(origin).scheme not in ("http", "https")
                    or urlsplit(origin).netloc != request.host
                )
            ):
                return fail(403, "请求来源无效")
        if request.path != "/api/login":
            user = service.store.user(request.cookies.get(COOKIE, ""))
            if not user:
                return fail(401, "请先登录")
            request["owner"], request["username"] = user["id"], user["name"]
    try:
        res = await handler(request)
    except StaleAttempt:
        return fail(409, "本次执行已失效")
    except KeyError:
        return fail(404, "任务、项目或文件不存在")
    except ValueError as exc:
        return fail(400, str(exc)[:220])
    except web.HTTPRequestEntityTooLarge:
        return fail(413, "上传文件过大")
    res.headers["X-Content-Type-Options"] = "nosniff"
    res.headers["Cache-Control"] = "no-store"
    res.headers["Referrer-Policy"] = "same-origin"
    return res


def new_password(store, path, name):
    if not USERNAME.fullmatch(name):
        raise ValueError("用户名可使用 1–40 个字母、数字、点、下划线或短横线")
    if store.db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
        raise ValueError("账号已存在")
    p = path / "accounts" / (name + ".password")
    p.parent.mkdir(mode=0o700, exist_ok=True)
    # If a previous bootstrap stopped after publishing the password but before its
    # database commit, recover the same credential without resetting existing users.
    if p.exists():
        password = p.read_text().strip()
        if not password:
            raise ValueError("账号密码文件为空")
    else:
        password = secrets.token_urlsafe(22)
        with tempfile.NamedTemporaryFile(dir=p.parent, mode="w", delete=False) as f:
            f.write(password + "\n")
        os.replace(f.name, p)
    store.add_user(name, password)
    return p


class Workbench:
    def __init__(self, args, store, dispatcher):
        self.args, self.store, self.dispatch = args, store, dispatcher
        self.wakeup = asyncio.Event()
        self.stopping = False
        self.login_failures = {}

    def app(self):
        app = web.Application(middlewares=[guard], client_max_size=MAX_ZIP + 65536)
        app[service_key] = self
        app.add_routes(
            [
                web.get("/", self.page),
                web.get("/app.js", self.page),
                web.get("/styles.css", self.page),
                web.post("/api/login", self.login),
                web.post("/api/logout", self.logout),
                web.get("/api/me", self.me),
                web.get("/api/projects", self.projects),
                web.post("/api/projects", self.add_project),
                web.get("/api/projects/{id}/files", self.files),
                web.get("/api/tasks", self.list_tasks),
                web.post("/api/tasks", self.submit),
                web.get("/api/tasks/{id}", self.get_task),
                web.get("/api/tasks/{id}/events", self.events),
                web.post("/api/tasks/{id}/cancel", self.cancel),
                web.post("/api/tasks/{id}/retry", self.retry),
                web.get("/api/tasks/{id}/patch", self.get_patch),
                web.get("/api/tasks/{id}/diff", self.get_diff),
                web.post("/api/tasks/{id}/revise", self.revise),
                web.get("/api/tasks/{id}/versions", self.versions),
                web.post("/api/tasks/{id}/choose", self.choose),
                web.get("/runner/me", self.runner_me),
                web.post("/runner/claim", self.claim),
                web.get("/runner/attempts/{id}/input", self.runner_input),
                web.post("/runner/attempts/{id}/sync", self.sync),
                web.post("/runner/attempts/{id}/finish", self.finish),
            ]
        )

        async def start(_):
            self.dispatch.reconcile_legacy()

            async def reap():
                while True:
                    if self.dispatch.expire():
                        self.wakeup.set()
                    await asyncio.sleep(min(1, self.dispatch.ttl / 3))

            self.reaper = asyncio.create_task(reap())

        async def stop(_):
            self.stopping = True
            self.wakeup.set()
            self.reaper.cancel()
            await asyncio.gather(self.reaper, return_exceptions=True)

        app.on_startup.append(start)
        app.on_shutdown.append(stop)
        return app

    async def page(self, request):
        name = {"/": "index.html", "/app.js": "app.js", "/styles.css": "styles.css"}[request.path]
        return web.FileResponse(
            STATIC / name,
            headers={
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'"
            },
        )

    async def login(self, request):
        data = await json_object(request)
        name = str(data.get("username", ""))[:80]
        password = str(data.get("password", ""))[:512]
        index = (request.remote, name)
        now = time.monotonic()
        self.login_failures = {k: v for k, v in self.login_failures.items() if now - v[0] < 60}
        since, attempts = self.login_failures.get(index, (now, 0))
        if attempts >= 10:
            return fail(429, "登录尝试过多，请稍后重试")
        self.login_failures[index] = (since, attempts + 1)
        user = self.store.db.execute("SELECT id,password FROM users WHERE name=?", (name,)).fetchone()
        if not user or not await asyncio.to_thread(check_password_hash, user["password"], password):
            return fail(401, "用户名或密码错误")
        self.login_failures.pop(index, None)
        res = response({"username": name})
        res.set_cookie(
            COOKIE,
            self.store.login(user["id"]),
            httponly=True,
            samesite="Strict",
            secure=self.args.secure_cookie,
            max_age=43200,
            path="/",
        )
        return res

    async def logout(self, request):
        self.store.db.execute(
            "DELETE FROM sessions WHERE digest=?", (self.store.digest(request.cookies[COOKIE]),)
        )
        res = response({"ok": True})
        res.del_cookie(COOKIE, path="/")
        return res

    async def me(self, request):
        return response({"username": request["username"], "workers": self.args.workers})

    async def projects(self, request):
        rows = self.store.db.execute(
            "SELECT id,name,created FROM projects WHERE owner=? ORDER BY created DESC",
            (request["owner"],),
        ).fetchall()
        return response([{"id": DEMO, "name": "用量回执示例", "sample": True}, *map(dict, rows)])

    async def public_get(self, url, limit):
        target = urlsplit(url)
        proxy = None if proxy_bypass(target.hostname) else getproxies().get(target.scheme)
        try:
            # Public imports may use the operator's network proxy. GitHub receives no host account credentials.
            async with aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=40)
            ) as client:
                async with client.get(
                    url,
                    proxy=proxy,
                    allow_redirects=False,
                    headers={"User-Agent": "cloud-repair-workbench"},
                ) as res:
                    if res.status != 200:
                        raise ValueError(f"GitHub 返回 HTTP {res.status}，也可上传源码 ZIP")
                    chunks = bytearray()
                    async for block in res.content.iter_chunked(65536):
                        chunks.extend(block)
                        if len(chunks) > limit:
                            raise ValueError("GitHub 响应超过导入容量")
                    return bytes(chunks)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ValueError("访问 GitHub 失败，可上传 ZIP 或直接填写问题描述") from exc

    async def add_project(self, request):
        if request.content_type == "application/zip":
            name = request.query.get("name", "").strip()[:100]
            blob = await request.read()
        elif request.content_type == "application/json":
            obj = await json_object(request)
            match = GITHUB_REPO.fullmatch(str(obj.get("url", "")).strip())
            ref = str(obj.get("ref", "")).strip() or "HEAD"
            if (
                not match
                or len(ref) > 160
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", ref)
                or ".." in ref
            ):
                raise ValueError("请填写公开 GitHub 仓库网址和有效的版本")
            org, repo = match.groups()
            repo = repo.removesuffix(".git")
            name = (repo + " @ " + ref)[:100]
            blob = await self.public_get(
                f"https://codeload.github.com/{org}/{repo}/zip/{quote(ref, safe='')}", MAX_ZIP
            )
        else:
            return fail(415, "请选择 ZIP 或 GitHub 仓库")
        if not name:
            raise ValueError("请填写项目名称")
        snapshot = await asyncio.to_thread(normalize, blob, request.content_type == "application/json")
        return response(
            {"id": self.store.add_project(request["owner"], name, snapshot), "name": name}, 201
        )

    async def files(self, request):
        key = request.match_info["id"]
        if key == DEMO:
            blob = example_blob()
        else:
            row = self.store.project(request["owner"], key)
            if not row:
                raise KeyError(key)
            blob = row["archive"]
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            name = request.query.get("path")
            if name is None:
                return response(archive.namelist())
            info = archive.getinfo(name)
            if info.file_size > 180000:
                return fail(413, "此文件超过网页预览大小")
            raw = archive.read(name)
            if b"\0" in raw:
                return fail(415, "此文件为二进制格式")
            return response({"path": name, "text": raw.decode(errors="replace")})

    async def list_tasks(self, request):
        return response(list(map(dict, self.store.tasks(request["owner"]))))

    async def submit(self, request):
        data = await json_object(request)
        issue = str(data.get("issue", "")).strip()
        if not issue or len(issue) > 5000:
            raise ValueError("问题描述需要 1–5000 个字符")
        project = str(data.get("project", DEMO))
        snippet = None
        if project == "paste":
            filename = data.get("filename", "app.py")
            archive = await asyncio.to_thread(
                pasted_snapshot, filename, data.get("code"), data.get("tests", "")
            )
            snippet = (filename, archive)
        return self.enqueue(request, project, issue, data, snippet=snippet)

    async def resolve_issue(self, issue):
        match = GITHUB_ISSUE.fullmatch(issue)
        if match:
            org, repo, number = match.groups()
            item = json.loads(
                await self.public_get(
                    f"https://api.github.com/repos/{org}/{repo}/issues/{number}", 512000
                )
            )
            issue = (issue + "\n" + item["title"] + "\n" + (item.get("body") or ""))[:5000]
        return issue

    def enqueue(self, request, project, issue, data, parent=None, feedback=None, *, snippet=None):
        key = str(data.get("request_key", ""))
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,100}", key):
            raise ValueError("缺少有效的提交编号")
        tid = self.store.submit(request["owner"], project, issue, key, parent, feedback,
                                snippet=snippet, self_test=data.get("self_test"), test_quality=data.get("test_quality"))
        self.wakeup.set()
        return response({"id": tid}, 201)

    def task(self, request):
        row = self.store.owned_task(request["owner"], request.match_info["id"])
        if not row:
            raise KeyError("task")
        return row

    async def get_task(self, request):
        row = self.task(request)
        item = {
            k: row[k]
            for k in (
                "id",
                "project",
                "issue",
                "state",
                "created",
                "started",
                "finished",
                "note",
                "answer",
                "parent",
                "self_test",
                "test_quality",
            )
        }
        version = self.store.version(row["id"])
        item.update(
            version=version["number"],
            base=version["base"],
            series=version["series"],
            feedback=json.loads(version["feedback"]) if version["feedback"] else None,
        )
        item["attempts"] = [
            dict(a)
            for a in self.store.db.execute(
                "SELECT number,runner,state,started,ended FROM attempts WHERE task=? ORDER BY number",
                (row["id"],),
            )
        ]
        item["has_patch"] = bool(row["patch"])
        item["verification"] = json.loads(row["verification"]) if row["verification"] else None
        return response(item)

    async def cancel(self, request):
        return response({"state": self.store.cancel(request["owner"], request.match_info["id"])})

    async def retry(self, request):
        row = self.task(request)
        if row["state"] not in TERMINAL:
            return fail(409, "请等待当前任务结束")
        return self.enqueue(request, row["project"], row["issue"], await json_object(request), row["id"])

    async def get_patch(self, request):
        row = self.task(request)
        if not row["patch"]:
            return fail(404, "此任务还没有补丁")
        return web.Response(
            body=row["patch"],
            content_type="text/plain",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="repair-{row["id"][:12]}.patch"'},
        )

    async def get_diff(self, request):
        row = self.task(request)
        if not row["patch"]:
            raise KeyError("补丁")
        offset = int(request.query.get("offset", "0"))
        if offset < 0 or offset > 3000000:
            raise ValueError("差异位置无效")
        lines = list(islice(diff_lines(row["patch"]), offset, offset + 201))
        return response({"lines": lines[:200], "next": offset + 200 if len(lines) > 200 else None})

    async def revise(self, request):
        row = self.task(request)
        if not row["patch"] or row["state"] not in ("passed", "review"):
            return fail(409, "请等待可供修订的补丁")
        data = await json_object(request)
        feedback = validate_feedback(row["patch"], data)
        return self.enqueue(request, row["project"], row["issue"], data, row["id"], feedback)

    async def versions(self, request):
        row = self.task(request)
        records = []
        for version in self.store.versions(request["owner"], row["id"]):
            item = dict(version)
            verification = json.loads(item.pop("verification") or "{}")
            after = verification.get("after") or {}
            item.update(count=after.get("count"), exit=after.get("exit"))
            records.append(item)
        return response(records)

    async def choose(self, request):
        self.store.choose(request["owner"], request.match_info["id"])
        return response({"chosen": request.match_info["id"]})

    async def runner_me(self, request):
        return response(
            {
                "runner": request["runner"],
                "capacity": self.args.workers,
                "lease_seconds": self.dispatch.ttl,
            }
        )

    async def claim(self, request):
        data = await json_object(request)
        instance = data.get("instance", "")
        if not isinstance(instance, str) or not re.fullmatch("[a-f0-9]{32}", instance):
            raise ValueError("Runner 实例编号无效")
        for _ in range(2):
            self.wakeup.clear()
            if self.stopping:
                break
            job = self.dispatch.claim(request["runner"], instance)
            if job:
                return response(job)
            try:
                await asyncio.wait_for(self.wakeup.wait(), 2)
            except TimeoutError:
                break
        return response(None)

    async def frozen_issue(self, issue, inputs):
        if not GITHUB_ISSUE.fullmatch(issue):
            return issue
        if inputs["resolved_issue"] is None:
            resolved = await self.resolve_issue(issue)
            # Concurrent attempts may finish the public lookup in either order. The first commit wins.
            self.store.db.execute(
                "UPDATE series_inputs SET resolved_issue=? WHERE series=? AND resolved_issue IS NULL",
                (resolved, inputs["series"]),
            )
            return self.store.db.execute(
                "SELECT resolved_issue FROM series_inputs WHERE series=?", (inputs["series"],)
            ).fetchone()[0]
        return inputs["resolved_issue"]

    async def runner_input(self, request):
        name, key = request["runner"], request.match_info["id"]
        a = self.dispatch.active(name, key)
        job = self.store.db.execute("SELECT * FROM tasks WHERE id=?", (a["task"],)).fetchone()
        version = self.store.version(job["id"])
        inputs = self.store.series_input(version["series"], job["project"])
        issue = await self.frozen_issue(job["issue"], inputs)
        self.dispatch.active(name, key)
        demo = job["project"] == DEMO
        blob = inputs["example"] if demo else self.store.project(job["owner"], job["project"])["archive"]
        parent = self.store.owned_task(job["owner"], version["base"]) if version["base"] else None
        patch = parent["patch"] if parent else b""
        return response(
            {
                "id": job["id"],
                "issue": issue,
                "demo": demo,
                "self_test": bool(job["self_test"]),
                "test_quality": bool(job["test_quality"]),
                "context_scope": version["series"],
                "feedback": json.loads(version["feedback"]) if version["feedback"] else None,
                "source": base64.b64encode(blob).decode(),
                "source_sha256": hashlib.sha256(blob).hexdigest(),
                "parent_patch": base64.b64encode(patch).decode(),
                "parent_sha256": hashlib.sha256(patch).hexdigest(),
                "parent_evidence": parent_evidence(self.store, parent) if parent else None,
            }
        )

    async def sync(self, request):
        data = await json_object(request)
        return response(
            self.dispatch.sync(request["runner"], request.match_info["id"], data.get("events", []))
        )

    async def finish(self, request):
        data = await json_object(request)
        accepted = self.dispatch.finish(request["runner"], request.match_info["id"], data)
        self.wakeup.set()
        return response(accepted)

    async def events(self, request):
        task = self.task(request)
        key = task["id"]
        cursor = max(0, int(request.headers.get("Last-Event-ID") or request.query.get("after", "0")))
        if request.query.get("format") == "json":
            rows = self.store.db.execute(
                "SELECT seq,at,kind,body FROM events WHERE task=? AND seq>? ORDER BY seq", (key, cursor)
            )
            return response(list(map(dict, rows)))
        stream = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            }
        )
        await stream.prepare(request)
        try:
            heartbeat = time.monotonic()
            while not self.stopping and self.store.user(request.cookies[COOKIE]):
                # No await between the state snapshot and event read, so a terminal transition
                # cannot overtake its final event in the same event loop.
                state = self.store.db.execute(
                    "SELECT state FROM tasks WHERE id=? AND owner=?", (key, request["owner"])
                ).fetchone()["state"]
                rows = self.store.db.execute(
                    "SELECT seq,at,kind,body FROM events WHERE task=? AND seq>? ORDER BY seq",
                    (key, cursor),
                ).fetchall()
                for row in rows:
                    cursor = row["seq"]
                    msg = json.dumps(dict(row), ensure_ascii=False)
                    await stream.write(f"id: {cursor}\ndata: {msg}\n\n".encode())
                if state in TERMINAL:
                    await stream.write(b"event: done\ndata: {}\n\n")
                    break
                if time.monotonic() - heartbeat > 10:
                    await stream.write(b": heartbeat\n\n")
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.35)
        except (ConnectionError, BrokenPipeError):
            pass
        return stream


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "platform")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add-user")
    add.add_argument("name")
    add_runner = sub.add_parser("add-runner")
    add_runner.add_argument("name")
    run = sub.add_parser("serve")
    run.add_argument("--bind", default="127.0.0.1")
    run.add_argument("--port", type=int, default=29670)
    run.add_argument("--workers", type=int, default=2)
    run.add_argument("--lease-seconds", type=float, default=15)
    run.add_argument("--local-runners", type=int, default=0)
    run.add_argument("--secure-cookie", action="store_true")
    args = parser.parse_args()
    args.data_dir = args.data_dir.resolve()
    store = Store(args.data_dir)
    if args.action == "add-user":
        with store.transaction():
            print(new_password(store, args.data_dir, args.name))
        return
    if args.action == "add-runner":
        if not USERNAME.fullmatch(args.name):
            parser.error("Runner 名称无效")
        print(Dispatcher(store, 1).provision(args.data_dir, args.name))
        return
    if not 3 <= args.lease_seconds <= 300 or not 0 <= args.local_runners <= args.workers:
        parser.error("租约应为 3–300 秒，本地 Runner 数不能超过执行位")
    if args.workers < 1:
        parser.error("执行位数至少为 1")
    with (args.data_dir / "scheduler.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("当前数据目录已有工作台在运行")
        if not store.db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            with store.transaction():
                for name in ("alice", "bob"):
                    new_password(store, args.data_dir, name)
        dispatcher = Dispatcher(store, args.workers, args.lease_seconds)
        for i in range(args.local_runners):
            dispatcher.provision(args.data_dir, f"local-{i + 1}")
        service = Workbench(args, store, dispatcher)
        web.run_app(
            service.app(),
            host=args.bind,
            port=args.port,
            reuse_address=True,
            access_log=None,
            print=None,
            shutdown_timeout=8,
        )


if __name__ == "__main__":
    main()
