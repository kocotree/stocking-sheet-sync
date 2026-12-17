"""持久化 FIFO。独占消费者租约覆盖整单，任务终态和结果由同一条 UPDATE 提交。"""

import json
from dataclasses import dataclass
from threading import Event
from uuid import uuid4

from stocking_sheet_sync.infrastructure.lease import assert_run_lock
from stocking_sheet_sync.infrastructure.postgres import database, worker_key


@dataclass(frozen=True)
class QueuedTask:
    task_id: str
    record_id: str


class Inbox:
    """低频 Webhook 独立短连接，写入成功才唤醒同进程消费者。"""

    def __init__(self, config):
        self.config = config
        self.wake = Event()
        with database(config) as db:
            db.conn.execute("SELECT task_id FROM ss_jobs LIMIT 0")

    def enqueue(self, record_id: str) -> str:
        task_id = uuid4().hex
        with database(self.config) as db:
            db.conn.execute(
                "INSERT INTO ss_jobs(task_id, record_id) VALUES (%s,%s)", (task_id, record_id)
            )
        self.wake.set()
        return task_id


class TaskQueue:
    def __init__(self, db, token, retention):
        self.conn = db.conn
        self.owner = (worker_key(db.prefix), token)
        self.retention = retention

    def take(self) -> QueuedTask | None:
        """取最早的未完成任务，进程中断不移除。所有写入都重新验证消费权。"""
        assert_run_lock()
        row = self.conn.execute(
            """SELECT pending.task_id,pending.record_id FROM ss_leases
               LEFT JOIN (SELECT task_id,record_id FROM ss_jobs
                          WHERE ss_jobs.expires_at IS NULL ORDER BY seq LIMIT 1) pending ON true
               WHERE name=%s AND token=%s AND ss_leases.expires_at>clock_timestamp()""",
            self.owner,
        ).fetchone()
        if row is None:
            raise RuntimeError("消费锁已失效，停止领取任务")
        return QueuedTask(*row) if row[0] else None

    def status(self, task_id):
        row = self.conn.execute(
            """SELECT record_id,attempts::text,status,reason,result,updated_at
               FROM ss_jobs WHERE task_id=%s AND (expires_at IS NULL OR expires_at>now())""",
            (task_id,),
        ).fetchone()
        if not row:
            return {}
        names = ("record_id", "attempts", "status", "reason", "result", "updated_at")
        data = dict(zip(names, row, strict=True))
        data["updated_at"] = data["updated_at"].isoformat()
        return {k: v for k, v in data.items() if v is not None}

    def _update(self, task, changes, params=()):
        assert_run_lock()
        # changes 仅来自以下三个固定 SQL 片段，业务值全部绑定参数。
        row = self.conn.execute(
            f"""UPDATE ss_jobs SET updated_at=now(), {changes}
                WHERE task_id=%s AND record_id=%s AND ss_jobs.expires_at IS NULL
                  AND EXISTS (SELECT FROM ss_leases WHERE name=%s AND token=%s
                              AND ss_leases.expires_at>clock_timestamp() FOR UPDATE)
                RETURNING attempts""",
            (*params, task.task_id, task.record_id, *self.owner),
        ).fetchone()
        if row is None:
            raise RuntimeError("消费锁失效或任务已结束，停止更新")
        return row[0]

    def begin(self, task):
        return self._update(task, "status='running', attempts=attempts+1")

    def defer(self, task, reason, *, busy=False):
        self._update(
            task, "status='retrying', reason=%s, attempts=attempts-%s", (reason, int(busy))
        )

    def finish(self, task, status, result):
        self._update(
            task,
            "status=%s, result=%s, expires_at=now()+%s * interval '1 second'",
            (status, json.dumps(result, ensure_ascii=False), self.retention),
        )

    def cleanup(self):
        self.conn.execute("DELETE FROM ss_jobs WHERE expires_at<=now()")
