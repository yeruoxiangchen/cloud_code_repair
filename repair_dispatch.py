"""Controller-owned Runner credentials, fair assignment and fenced result delivery."""

import base64
import hashlib
import json
import math
import secrets
import time
from uuid import uuid4

from repair_snapshot import MAX_PATCH


class StaleAttempt(Exception):
    pass


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


class Dispatcher:
    def __init__(self, store, capacity, lease_seconds=15, max_attempts=3, clock=time.time):
        self.store, self.db = store, store.db
        self.capacity, self.ttl, self.max_attempts, self.clock = (
            capacity,
            lease_seconds,
            max_attempts,
            clock,
        )
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runners (
                name TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, last_seen REAL);
            CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), runner TEXT NOT NULL REFERENCES runners(name),
                instance TEXT NOT NULL, number INTEGER NOT NULL, state TEXT NOT NULL,
                started REAL NOT NULL, expires REAL NOT NULL, ended REAL, ack INTEGER NOT NULL DEFAULT 0,
                result_hash TEXT, UNIQUE(task,number));
            CREATE UNIQUE INDEX IF NOT EXISTS live_task ON attempts(task) WHERE state='leased';
            CREATE UNIQUE INDEX IF NOT EXISTS live_runner ON attempts(runner) WHERE state='leased';
            CREATE INDEX IF NOT EXISTS leases ON attempts(state,expires);
            CREATE TABLE IF NOT EXISTS dispatch_turns (
                owner INTEGER PRIMARY KEY REFERENCES users(id), turn INTEGER NOT NULL);
            INSERT OR IGNORE INTO dispatch_turns SELECT t.owner,MAX(a.rowid) FROM attempts a
                JOIN tasks t ON t.id=a.task GROUP BY t.owner;
            CREATE TABLE IF NOT EXISTS runner_events (
                attempt TEXT NOT NULL REFERENCES attempts(id), seq INTEGER NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY(attempt,seq));
            CREATE TABLE IF NOT EXISTS runner_calls (
                attempt TEXT NOT NULL REFERENCES attempts(id), token TEXT NOT NULL, model_call INTEGER NOT NULL,
                PRIMARY KEY(attempt,token));
        """)

    def authenticate(self, key):
        row = self.db.execute(
            "SELECT name FROM runners WHERE digest=?", (self.store.digest(key),)
        ).fetchone()
        return row["name"] if row else None

    def provision(self, directory, name):
        path = directory / "runner-keys" / (name + ".key")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.store.transaction():
            row = self.db.execute("SELECT digest FROM runners WHERE name=?", (name,)).fetchone()
            if not path.exists():
                if row:
                    raise ValueError("已登记的 Runner 凭据文件缺失")
                with path.open("x") as out:
                    out.write(secrets.token_urlsafe(32) + "\n")
                path.chmod(0o600)
            hashed = self.store.digest(path.read_text().strip())
            if row and row["digest"] != hashed:
                raise ValueError("凭据与已登记的 Runner 不一致")
            self.db.execute("INSERT OR IGNORE INTO runners(name,digest) VALUES(?,?)", (name, hashed))
        return path

    def reconcile_legacy(self):
        with self.store.transaction():
            for row in self.db.execute("""SELECT id FROM tasks WHERE state IN ('running','cancelling')
                    AND NOT EXISTS(SELECT 1 FROM attempts a WHERE a.task=tasks.id AND a.state='leased')""").fetchall():
                self.store.finish_in_transaction(
                    row["id"], "interrupted", "旧版服务的执行已中断，可重新运行"
                )
            self.db.execute(
                """UPDATE model_calls SET finished=? WHERE finished IS NULL AND NOT EXISTS
                      (SELECT 1 FROM runner_calls r WHERE r.model_call=model_calls.id)""",
                (self.clock(),),
            )

    def close_calls(self, attempt, now):
        self.db.execute(
            """UPDATE model_calls SET finished=? WHERE finished IS NULL AND id IN
                     (SELECT model_call FROM runner_calls WHERE attempt=?)""",
            (now, attempt),
        )

    def _expire(self, now):
        rows = self.db.execute(
            """SELECT a.*,t.state AS job_state FROM attempts a JOIN tasks t ON t.id=a.task
                       WHERE a.state='leased' AND a.expires<=?""",
            (now,),
        ).fetchall()
        for a in rows:
            self.db.execute("UPDATE attempts SET state='expired',ended=? WHERE id=?", (now, a["id"]))
            self.close_calls(a["id"], now)
            if a["job_state"] == "cancelling":
                self.store.finish_in_transaction(a["task"], "cancelled", "任务已取消")
            elif a["number"] >= self.max_attempts:
                self.store.finish_in_transaction(
                    a["task"], "failed", "Runner 多次失联，已达到接手次数上限"
                )
            else:
                self.db.execute("UPDATE tasks SET state='queued',note='' WHERE id=?", (a["task"],))
                self.store.event(
                    a["task"], "runner", f"{a['runner']} 的第 {a['number']} 次执行已失联，重新排队"
                )
        return len(rows)

    def expire(self):
        with self.store.transaction():
            return self._expire(self.clock())

    def claim(self, runner, instance):
        now = self.clock()
        with self.store.transaction():
            self._expire(now)
            self.db.execute("UPDATE runners SET last_seen=? WHERE name=?", (now, runner))
            live = self.db.execute(
                "SELECT * FROM attempts WHERE runner=? AND state='leased'", (runner,)
            ).fetchone()
            if live:
                return self.assignment(live) if live["instance"] == instance else None
            if (
                self.db.execute("SELECT COUNT(*) FROM attempts WHERE state='leased'").fetchone()[0]
                >= self.capacity
            ):
                return None
            # Fewest occupied slots, then least recently served account, then FIFO within that account.
            job = self.db.execute("""
                WITH active AS (SELECT t.owner,COUNT(*) n FROM attempts a JOIN tasks t ON t.id=a.task
                                WHERE a.state='leased' GROUP BY t.owner)
                SELECT t.id,t.owner FROM tasks t LEFT JOIN active USING(owner) LEFT JOIN dispatch_turns served USING(owner)
                WHERE t.state='queued' ORDER BY coalesce(active.n,0),coalesce(served.turn,0),t.created,t.id LIMIT 1
            """).fetchone()
            if not job:
                return None
            key = uuid4().hex
            number = self.db.execute(
                "SELECT COUNT(*)+1 FROM attempts WHERE task=?", (job["id"],)
            ).fetchone()[0]
            allocation = self.db.execute(
                """INSERT INTO attempts(id,task,runner,instance,number,state,started,expires)
                            VALUES(?,?,?,?,?,'leased',?,?)""",
                (key, job["id"], runner, instance, number, now, now + self.ttl),
            )
            self.db.execute(
                """INSERT INTO dispatch_turns VALUES(?,?) ON CONFLICT(owner)
                            DO UPDATE SET turn=excluded.turn""",
                (job["owner"], allocation.lastrowid),
            )
            self.db.execute(
                "UPDATE tasks SET state='running',started=coalesce(started,?) WHERE id=?",
                (now, job["id"]),
            )
            self.store.event(job["id"], "state", "开始执行")
            self.store.event(job["id"], "runner", f"{runner} 领取第 {number} 次执行")
            return self.assignment(
                self.db.execute("SELECT * FROM attempts WHERE id=?", (key,)).fetchone()
            )

    def assignment(self, row):
        return {"attempt": row["id"], "id": row["task"], "number": row["number"], "ttl": self.ttl}

    def owned(self, runner, attempt):
        row = self.db.execute(
            """SELECT a.*, t.state AS job_state FROM attempts a JOIN tasks t ON t.id=a.task
                               WHERE a.id=? AND a.runner=?""",
            (attempt, runner),
        ).fetchone()
        if not row:
            raise KeyError("执行不存在")
        return row

    def active(self, runner, attempt):
        row = self.owned(runner, attempt)
        if row["state"] != "leased" or row["expires"] <= self.clock():
            raise StaleAttempt()
        return row

    def sync(self, runner, attempt, events):
        if not isinstance(events, list) or len(events) > 100:
            raise ValueError("每批最多 100 条事件")
        with self.store.transaction():
            row = self.active(runner, attempt)
            now = self.clock()
            ack = row["ack"]
            for item in events:
                if not isinstance(item, dict):
                    raise ValueError("事件格式无效")
                seq, kind, body, at = (item.get(k) for k in ("seq", "kind", "body", "at"))
                if (
                    type(seq) is not int
                    or seq < 1
                    or not isinstance(body, str)
                    or len(body) > 6000
                    or (
                        type(at) not in (float, int)
                        or not math.isfinite(at)
                        or kind not in ("agent", "tool", "verify", "model_start", "model_end")
                    )
                ):
                    raise ValueError("事件格式无效")
                hashed = digest(item)
                if seq <= ack:
                    old = self.db.execute(
                        "SELECT digest FROM runner_events WHERE attempt=? AND seq=?", (attempt, seq)
                    ).fetchone()
                    if not old or old[0] != hashed:
                        raise ValueError("重复事件内容发生变化")
                    continue
                if seq != ack + 1:
                    raise ValueError("事件序号有缺口")
                self.db.execute("INSERT INTO runner_events VALUES(?,?,?)", (attempt, seq, hashed))
                if kind == "model_start":
                    if self.db.execute(
                        "SELECT 1 FROM runner_calls WHERE attempt=? AND token=?", (attempt, body)
                    ).fetchone():
                        raise ValueError("模型请求编号重复")
                    call = self.db.execute(
                        "INSERT INTO model_calls(task,started) VALUES(?,?)", (row["task"], at)
                    ).lastrowid
                    self.db.execute("INSERT INTO runner_calls VALUES(?,?,?)", (attempt, body, call))
                elif kind == "model_end":
                    updated = self.db.execute(
                        """UPDATE model_calls SET finished=? WHERE finished IS NULL AND
                      id=(SELECT model_call FROM runner_calls WHERE attempt=? AND token=?)""",
                        (at, attempt, body),
                    )
                    if updated.rowcount != 1:
                        raise ValueError("模型请求记录不匹配")
                else:
                    self.store.event(row["task"], kind, body)
                ack = seq
            self.db.execute(
                "UPDATE attempts SET ack=?,expires=? WHERE id=?", (ack, now + self.ttl, attempt)
            )
            self.db.execute("UPDATE runners SET last_seen=? WHERE name=?", (now, runner))
            return {"ack": ack, "state": row["job_state"], "ttl": self.ttl}

    def finish(self, runner, attempt, data):
        fingerprint = digest(data)
        with self.store.transaction():
            row = self.owned(runner, attempt)
            if row["state"] == "finished" and row["result_hash"] == fingerprint:
                return {"accepted": True}
            row = self.active(runner, attempt)
            if data.get("final_seq") != row["ack"]:
                raise ValueError("还有日志未确认")
            state = data.get("state")
            if state not in ("passed", "review", "failed", "cancelled") or (
                state == "cancelled" and row["job_state"] != "cancelling"
            ):
                raise ValueError("无效的执行结果")
            encoded = data.get("patch", "")
            if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_PATCH + 2) // 3):
                raise ValueError("编码的补丁超过容量或格式无效")
            patch = base64.b64decode(encoded, validate=True)
            ver = data.get("verification")
            if len(patch) > MAX_PATCH or (
                state == "passed"
                and (not patch or not isinstance(ver, dict) or ver.get("passed") is not True)
            ):
                raise ValueError("执行结果不完整")
            self.store.finish_in_transaction(
                row["task"],
                state,
                str(data.get("note", ""))[:400],
                str(data.get("answer", ""))[:12000],
                patch or None,
                ver,
            )
            now = self.clock()
            self.db.execute(
                "UPDATE attempts SET state='finished',ended=?,result_hash=? WHERE id=?",
                (now, fingerprint, attempt),
            )
            self.close_calls(attempt, now)
            return {"accepted": True}
