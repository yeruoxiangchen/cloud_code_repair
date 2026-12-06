"""Persistent users, private project snapshots, task queue and event history."""

from contextlib import contextmanager
import hashlib
import json
import secrets
import sqlite3
import time
from uuid import uuid4

from werkzeug.security import generate_password_hash

from repair_snapshot import example_blob


TERMINAL = {"passed", "review", "failed", "cancelled", "interrupted"}
DEMO = "example"


class Store:
    def __init__(self, folder):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(folder / "workbench.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            PRAGMA busy_timeout=5000;
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, password TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions (
                digest TEXT PRIMARY KEY, owner INTEGER NOT NULL REFERENCES users(id), expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL REFERENCES users(id),
                name TEXT NOT NULL, archive BLOB NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, owner INTEGER NOT NULL REFERENCES users(id), project TEXT NOT NULL,
                issue TEXT NOT NULL, request_key TEXT NOT NULL, state TEXT NOT NULL,
                created REAL NOT NULL, started REAL, finished REAL, note TEXT NOT NULL DEFAULT '',
                answer TEXT NOT NULL DEFAULT '', patch BLOB, verification TEXT, parent TEXT,
                UNIQUE(owner,request_key));
            CREATE INDEX IF NOT EXISTS queue ON tasks(state,created);
            CREATE INDEX IF NOT EXISTS task_owner ON tasks(owner,created);
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                at REAL NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS task_events ON events(task,seq);
            CREATE TABLE IF NOT EXISTS model_calls (
                id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id),
                started REAL NOT NULL, finished REAL);
            CREATE TABLE IF NOT EXISTS versions (
                task TEXT PRIMARY KEY REFERENCES tasks(id), series TEXT NOT NULL REFERENCES tasks(id),
                number INTEGER NOT NULL, base TEXT REFERENCES tasks(id), feedback TEXT, UNIQUE(series,number));
            CREATE TABLE IF NOT EXISTS series_inputs (
                series TEXT PRIMARY KEY REFERENCES tasks(id), example BLOB, resolved_issue TEXT);
            CREATE TABLE IF NOT EXISTS version_choices (
                series TEXT PRIMARY KEY REFERENCES tasks(id), task TEXT NOT NULL REFERENCES tasks(id));
            INSERT OR IGNORE INTO versions(task,series,number) SELECT id,id,1 FROM tasks
                WHERE NOT EXISTS(SELECT 1 FROM versions WHERE task=tasks.id);
        """)
        if "self_test" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
            self.db.execute("ALTER TABLE tasks ADD COLUMN self_test INTEGER NOT NULL DEFAULT 0")
        if "test_quality" not in {row[1] for row in self.db.execute("PRAGMA table_info(tasks)")}:
            self.db.execute("ALTER TABLE tasks ADD COLUMN test_quality INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def add_user(self, name, password):
        self.db.execute(
            "INSERT INTO users(name,password) VALUES (?,?)", (name, generate_password_hash(password))
        )

    def login(self, owner):
        token = secrets.token_urlsafe(32)
        with self.transaction():
            self.db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
            self.db.execute(
                "INSERT INTO sessions VALUES(?,?,?)",
                (self.digest(token), owner, time.time() + 12 * 3600),
            )
        return token

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def user(self, token):
        return self.db.execute(
            """SELECT u.id,u.name FROM sessions s JOIN users u ON u.id=s.owner
            WHERE s.digest=? AND s.expires>?""",
            (self.digest(token), time.time()),
        ).fetchone()

    def project(self, owner, key):
        return self.db.execute("SELECT * FROM projects WHERE owner=? AND id=?", (owner, key)).fetchone()

    def add_project(self, owner, name, blob):
        key = uuid4().hex
        self.db.execute("INSERT INTO projects VALUES(?,?,?,?,?)", (key, owner, name, blob, time.time()))
        return key

    def event(self, task, kind, body):
        self.db.execute(
            "INSERT INTO events(task,at,kind,body) VALUES(?,?,?,?)",
            (task, time.time(), kind, str(body)[:6000]),
        )

    def submit(self, owner, project, issue, request_key, parent=None, feedback=None, *, snippet=None, self_test=None, test_quality=None):
        if self_test is not None and type(self_test) is not bool:
            raise ValueError("自动复现测试选项需要布尔值")
        if test_quality is not None and type(test_quality) is not bool:
            raise ValueError("自测试增强选项需要布尔值")
        with self.transaction():
            if snippet is not None:
                filename, archive = snippet
                project = "paste-" + hashlib.sha256(str(owner).encode() + b"\0" + archive).hexdigest()
                self.db.execute(
                    """INSERT INTO projects(id,owner,name,archive,created) VALUES(?,?,?,?,?)
                       ON CONFLICT(id) DO NOTHING""",
                    (project, owner, filename, archive, time.time()),
                )
            elif project != DEMO and not self.project(owner, project):
                raise KeyError("项目不存在")
            series = base = note = None
            if parent:
                previous = self.owned_task(owner, parent)
                if not previous or previous["project"] != project:
                    raise KeyError("原任务不存在")
                if self_test is not None and self_test != bool(previous["self_test"]):
                    raise ValueError("同一修订系列需保持测试模式一致")
                self_test = bool(previous["self_test"])
                if test_quality is not None and test_quality != bool(previous["test_quality"]):
                    raise ValueError("同一修订系列需保持自测试增强选项一致")
                test_quality = bool(previous["test_quality"])
                version = self.version(parent)
                series = version["series"]
                if feedback is None:
                    base, note = version["base"], version["feedback"]
                else:
                    if previous["state"] not in TERMINAL or not previous["patch"]:
                        raise ValueError("需要可供修订的补丁")
                    base, note = parent, json.dumps(feedback, ensure_ascii=False, sort_keys=True)
            old = self.db.execute(
                """SELECT t.id,t.project,t.issue,t.parent,t.self_test,t.test_quality,v.base,v.feedback FROM tasks t
                   JOIN versions v ON v.task=t.id WHERE t.owner=? AND t.request_key=?""",
                (owner, request_key),
            ).fetchone()
            if test_quality is None:
                test_quality = bool(self_test)
            if test_quality and not self_test:
                raise ValueError("自测试增强需要开启自动复现测试")
            if old:
                expected = (project, issue, parent, base, json.loads(note) if note else None, bool(self_test), test_quality)
                actual = (
                    old["project"],
                    old["issue"],
                    old["parent"],
                    old["base"],
                    json.loads(old["feedback"]) if old["feedback"] else None,
                    bool(old["self_test"]),
                    bool(old["test_quality"]),
                )
                if expected != actual:
                    raise ValueError("同一提交编号已用于其他任务")
                return old["id"]
            key = uuid4().hex
            self.db.execute(
                """INSERT INTO tasks(id,owner,project,issue,request_key,state,created,parent,self_test,test_quality)
                      VALUES(?,?,?,?,?,'queued',?,?,?,?)""",
                (key, owner, project, issue, request_key, time.time(), parent, bool(self_test), test_quality),
            )
            number = (
                self.db.execute(
                    "SELECT coalesce(max(number),0)+1 FROM versions WHERE series=?", (series,)
                ).fetchone()[0]
                if series
                else 1
            )
            self.db.execute(
                "INSERT INTO versions VALUES(?,?,?,?,?)", (key, series or key, number, base, note)
            )
            if not series:
                self.db.execute(
                    "INSERT INTO series_inputs(series,example) VALUES(?,?)",
                    (key, example_blob() if project == DEMO else None),
                )
            self.event(key, "state", "已加入队列")
            return key

    def owned_task(self, owner, key):
        return self.db.execute("SELECT * FROM tasks WHERE owner=? AND id=?", (owner, key)).fetchone()

    def tasks(self, owner):
        return self.db.execute(
            """SELECT t.id,project,issue,state,created,started,finished,parent,v.number AS version,v.base
            FROM tasks t JOIN versions v ON v.task=t.id WHERE owner=? ORDER BY created DESC,t.id DESC""",
            (owner,),
        ).fetchall()

    def cancel(self, owner, key):
        with self.transaction():
            row = self.owned_task(owner, key)
            if not row:
                raise KeyError("任务不存在")
            if row["state"] == "queued":
                self.db.execute(
                    "UPDATE tasks SET state='cancelled',finished=?,note='已从队列取消' WHERE id=?",
                    (time.time(), key),
                )
                self.event(key, "state", "已从队列取消")
            elif row["state"] == "running":
                self.db.execute("UPDATE tasks SET state='cancelling' WHERE id=?", (key,))
                self.event(key, "state", "正在停止执行进程")
            return self.owned_task(owner, key)["state"]

    def finish_in_transaction(self, key, state, note, answer="", patch=None, verification=None):
        old = self.db.execute("SELECT state FROM tasks WHERE id=?", (key,)).fetchone()["state"]
        if old not in ("running", "cancelling"):
            return
        if old == "cancelling":
            state, note, answer, patch, verification = "cancelled", "任务已取消", "", None, None
        self.db.execute(
            """UPDATE tasks SET state=?,finished=?,note=?,answer=?,patch=?,verification=?
                           WHERE id=?""",
            (
                state,
                time.time(),
                note,
                answer,
                patch,
                json.dumps(verification, ensure_ascii=False) if verification else None,
                key,
            ),
        )
        self.event(key, "state", note)

    def series_input(self, series, project):
        row = self.db.execute("SELECT * FROM series_inputs WHERE series=?", (series,)).fetchone()
        if row is None:
            # Older databases retained user uploads but generated the built-in example on demand.
            self.db.execute(
                "INSERT OR IGNORE INTO series_inputs(series,example) VALUES(?,?)",
                (series, example_blob() if project == DEMO else None),
            )
            row = self.db.execute("SELECT * FROM series_inputs WHERE series=?", (series,)).fetchone()
        return row

    def version(self, key):
        return self.db.execute("SELECT * FROM versions WHERE task=?", (key,)).fetchone()

    def versions(self, owner, key):
        return self.db.execute(
            """SELECT v.task,v.number,v.base,t.state,t.note,t.verification,
                     length(t.patch)>0 AS has_patch, c.task=v.task AS chosen
                  FROM versions v JOIN tasks t ON t.id=v.task LEFT JOIN version_choices c ON c.series=v.series
                  WHERE v.series=(SELECT series FROM versions WHERE task=?) AND t.owner=?
                  ORDER BY v.number""",
            (key, owner),
        ).fetchall()

    def choose(self, owner, key):
        with self.transaction():
            task = self.owned_task(owner, key)
            if not task:
                raise KeyError(key)
            if not task["patch"] or task["state"] not in ("passed", "review"):
                raise ValueError("此版本没有可采用的补丁")
            self.db.execute(
                """INSERT INTO version_choices SELECT series,task FROM versions WHERE task=?
                             ON CONFLICT(series) DO UPDATE SET task=excluded.task""",
                (key,),
            )
