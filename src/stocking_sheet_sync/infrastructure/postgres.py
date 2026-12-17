"""应用专用 PostgreSQL。常驻消费者共享一个自动提交连接，外部请求不持有事务。"""

import os
from contextlib import contextmanager
from threading import RLock
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict

from stocking_sheet_sync.infrastructure.lease import assert_run_lock

SCHEMA_VERSION = 1


def connect(config):
    url = config.state_database_url
    info = conninfo_to_dict(url) if url else {}
    if not info.get("dbname"):
        raise ValueError("必须单独配置 STATE_DATABASE_URL 并指定应用数据库")
    if info["dbname"] in {"data_warehouse_rpa", os.getenv("RPA_PG_DB_NAME")}:
        raise ValueError("禁止将京东只读源库配置为应用状态库")
    params = {}
    if info.get("port") != "6432":
        params["options"] = (
            info.get("options", "") + " -c statement_timeout=15000 -c lock_timeout=3000"
        )
    return psycopg.connect(
        url,
        **params,
        autocommit=True,
        connect_timeout=5,
        prepare_threshold=None,
        application_name="stocking-sheet-sync",
        keepalives_idle=15,
        keepalives_interval=5,
        keepalives_count=3,
        tcp_user_timeout=30000,
    )


class PoolSession:
    """事务池内只用事务级超时。单连接由消费者与续租线程共享，整个事务需互斥。"""

    def __init__(self, connection):
        self.connection = connection
        self.lock = RLock()

    @contextmanager
    def transaction(self, *, force_rollback=False):
        with self.lock, self.connection.transaction(force_rollback=force_rollback):
            self.connection.execute(
                "SET LOCAL statement_timeout='15s'; SET LOCAL lock_timeout='3s'"
            )
            yield

    def execute(self, query, params=None):
        with self.lock:
            # 迁移验收的多条语句必须在同一回滚事务中。
            if self.connection.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS:
                return self.connection.execute(query, params)
            with self.transaction():
                return self.connection.execute(query, params)


@contextmanager
def database(config):
    with connect(config) as raw:
        conn = PoolSession(raw) if raw.info.port == 6432 else raw
        row = conn.execute("SELECT prefix, version FROM ss_install").fetchone()
        if row != (config.state_prefix, SCHEMA_VERSION):
            raise RuntimeError("状态库未初始化、命名空间或版本不匹配，停止处理")
        yield Postgres(conn, config.state_prefix)


class Postgres:
    """保留原始批次身份与序列化文本，确保旧占位可按原值比较更新。"""

    def __init__(self, conn, prefix):
        self.conn = conn
        self.prefix = prefix

    def get(self, key):
        row = self.conn.execute("SELECT body FROM ss_records WHERE key=%s", (key,)).fetchone()
        return row[0] if row else None

    def create(self, key, value, *, order_id=None, due_at=None):
        assert_run_lock()
        return (
            self.conn.execute(
                """INSERT INTO ss_records(key,body,order_id,due_at) VALUES (%s,%s,%s,%s)
               ON CONFLICT (key) DO NOTHING""",
                (key, value, order_id, due_at),
            ).rowcount
            == 1
        )

    def replace(self, key, expected, value, *, due_at=None):
        assert_run_lock()
        return (
            self.conn.execute(
                "UPDATE ss_records SET body=%s,due_at=%s WHERE key=%s AND body=%s",
                (value, due_at, key, expected),
            ).rowcount
            == 1
        )

    def discard(self, key, expected):
        assert_run_lock()
        self.conn.execute("DELETE FROM ss_records WHERE key=%s AND body=%s", (key, expected))

    def orders(self, record_id):
        return self.conn.execute(
            "SELECT key,body FROM ss_records WHERE order_id=%s", (record_id,)
        ).fetchall()

    def due(self, now, limit):
        return self.conn.execute(
            "SELECT key FROM ss_records WHERE due_at<=%s ORDER BY due_at,key LIMIT %s",
            (now, limit),
        ).fetchall()

    def acquire(self, key, token, ttl):
        return (
            self.conn.execute(
                """INSERT INTO ss_leases(name,token,expires_at)
               VALUES (%s,%s,clock_timestamp()+%s * interval '1 second')
               ON CONFLICT (name) DO UPDATE SET token=excluded.token,
                   expires_at=clock_timestamp()+%s * interval '1 second'
               WHERE ss_leases.expires_at<=clock_timestamp()""",
                (key, token, ttl, ttl),
            ).rowcount
            == 1
        )

    def renew(self, key, token, ttl):
        return (
            self.conn.execute(
                """UPDATE ss_leases SET expires_at=clock_timestamp()+%s * interval '1 second'
               WHERE name=%s AND token=%s AND expires_at>clock_timestamp()""",
                (ttl, key, token),
            ).rowcount
            == 1
        )

    def release(self, key, token):
        self.conn.execute("DELETE FROM ss_leases WHERE name=%s AND token=%s", (key, token))

    def health(self, recipient, cutoff):
        return self.conn.execute(
            """WITH pending AS MATERIALIZED (
                   SELECT body FROM ss_records WHERE due_at IS NOT NULL
               )
               SELECT EXISTS (SELECT FROM ss_leases
                              WHERE name=%s AND expires_at>clock_timestamp()),
                      EXISTS (SELECT FROM ss_jobs WHERE expires_at IS NULL
                              AND enqueued_at<=to_timestamp(%s)),
                      EXISTS (SELECT FROM pending WHERE body::jsonb->>'recipient'=%s
                              AND (body::jsonb->>'created_at')::double precision<=%s)""",
            (worker_key(self.prefix), cutoff, recipient, cutoff),
        ).fetchone()


def worker_key(prefix):
    return prefix + ":queue:worker:lock:scan"


class RunLock:
    def __init__(self, db, *, worker=False):
        self.db = db
        self._lock_key = worker_key(db.prefix) if worker else db.prefix + ":lock:scan"

    def acquire_run_lock(self, ttl_seconds):
        token = uuid4().hex
        return token if self.db.acquire(self._lock_key, token, ttl_seconds) else None

    def renew_run_lock(self, token, ttl_seconds):
        return self.db.renew(self._lock_key, token, ttl_seconds)

    def release_run_lock(self, token):
        self.db.release(self._lock_key, token)
