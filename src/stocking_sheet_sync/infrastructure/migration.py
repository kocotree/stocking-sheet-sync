"""仅在切换前显式执行。应用启动无建表权限要求。"""

import json
import math
import re
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from stocking_sheet_sync.infrastructure.notification_outbox import due_at
from stocking_sheet_sync.infrastructure.postgres import SCHEMA_VERSION, Postgres, connect, database
from stocking_sheet_sync.infrastructure.state import StateStore, _encode

_SCHEMA = """
CREATE TABLE ss_install (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    prefix text NOT NULL, version integer NOT NULL
);
CREATE TABLE ss_leases (
    name text PRIMARY KEY, token text NOT NULL, expires_at timestamptz NOT NULL
);
CREATE TABLE ss_records (
    key text PRIMARY KEY, body text NOT NULL, order_id text, due_at double precision
);
CREATE INDEX ss_orders ON ss_records(order_id) WHERE order_id IS NOT NULL;
CREATE INDEX ss_due ON ss_records(due_at,key) WHERE due_at IS NOT NULL;
CREATE TABLE ss_jobs (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id text UNIQUE NOT NULL, record_id text NOT NULL,
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL DEFAULT 'queued', attempts integer NOT NULL DEFAULT 0 CHECK (attempts>=0),
    reason text, result text, expires_at timestamptz,
    CHECK ((status IN ('queued','running','retrying') AND expires_at IS NULL)
        OR (status IN ('completed','failed') AND expires_at IS NOT NULL AND result IS NOT NULL))
);
CREATE INDEX ss_pending ON ss_jobs(seq) WHERE expires_at IS NULL;
"""


_JOB_COLUMNS = "task_id,record_id,enqueued_at,updated_at,status,attempts,reason,result,expires_at"


def _jobs(snapshot):
    pending = dict(snapshot["tasks"])
    jobs = snapshot["jobs"]
    if len(pending) != len(snapshot["tasks"]) or pending.keys() - jobs.keys():
        raise ValueError("未完成任务缺少状态或身份重复")
    rows = []
    for task_id, (data, expiry) in jobs.items():
        if not re.fullmatch(r"[0-9]+-[0-9]+", task_id):
            raise ValueError("历史任务 ID 无效")
        active = data["status"] in {"queued", "running", "retrying"}
        if (
            active != (task_id in pending)
            or (active and expiry != -1)
            or (not active and expiry <= 0)
        ):
            raise ValueError("任务流、状态和过期时间不一致")
        if active and pending[task_id] != {"record_id": data["record_id"]}:
            raise ValueError("任务记录身份不一致")
        if data.keys() - {"record_id", "updated_at", "status", "attempts", "reason", "result"}:
            raise ValueError("未知任务字段")
        created = datetime.fromtimestamp(int(task_id.split("-")[0]) / 1000, UTC)
        expires = datetime.fromtimestamp(expiry / 1000, UTC) if not active else None
        rows.append(
            (
                task_id,
                data["record_id"],
                created,
                datetime.fromisoformat(data["updated_at"]),
                data["status"],
                int(data["attempts"]),
                data.get("reason"),
                data.get("result"),
                expires,
            )
        )
    return sorted(rows, key=lambda row: tuple(map(int, row[0].split("-"))))


def _records(store, snapshot, *, hold_superseded):
    prefix = snapshot["prefix"] + ":"
    batches, notices, records = {}, {}, {}
    attachments = []
    for key, raw in snapshot["records"].items():
        if not key.startswith(prefix) or not isinstance(raw, str):
            raise ValueError("业务记录命名空间或内容无效")
        tail = key[len(prefix) :]
        if re.fullmatch(r"notifications:outbox:[a-f0-9]{64}", tail):
            notices[key] = json.loads(raw)
            continue
        parts = tail.split(":")
        width = 3 if parts[0] == "force" else 2
        if len(parts) == width:
            state = store._decode_state(key, raw)
            batches[key] = state
            # 旧版本没有备份名。仅对这些记录补齐模型默认值。
            if "backup_name" not in json.loads(raw):
                raw = _encode(state)
            records[key] = (raw, state.record_id, None)
        else:
            parent = prefix + ":".join(parts[:width])
            suffix = ":".join(parts[width:])
            attachments.append((parent, suffix))
            records[key] = (raw, None, None)
    obsolete = set()
    for parent, suffix in attachments:
        if parent not in batches or not (
            suffix in {"history", "outcome", "refresh_notice", "working"}
            or suffix.startswith("step:")
        ):
            raise ValueError("批次附件无对应记录或类型未知")
        if suffix == "working":
            obsolete.add(batches[parent].target_url)
    superseded = []
    for key, data in notices.items():
        deadline = due_at(data)
        if data["status"] == "cancelled":
            if (
                set(data) != {"uuid", "created_at", "attempts", "status", "reason", "cancelled_at"}
                or data["uuid"] != key.split(":")[-1][:32]
                or data["reason"] not in {"superseded", "removed", "unavailable"}
                or not all(math.isfinite(data[k]) for k in ("created_at", "cancelled_at"))
                or not isinstance(data["attempts"], int)
                or data["attempts"] < 1
            ):
                raise ValueError("已撤销通知凭据异常")
            records[key] = (snapshot["records"][key], None, None)
            continue
        if (
            not data["recipient"]
            or data["uuid"] != key.split(":")[-1][:32]
            or data["status"] == "held"
            or not math.isfinite(data["created_at"])
            or not isinstance(data["attempts"], int)
        ):
            raise ValueError("通知身份或状态无效")
        raw = snapshot["records"][key]
        if data["status"] != "sent":
            if (
                not isinstance(data["card"], dict)
                or deadline is None
                or not math.isfinite(deadline)
            ):
                raise ValueError("待发通知内容或时间无效")
            if any(url and url in json.dumps(data["card"], ensure_ascii=False) for url in obsolete):
                superseded.append(key)
                if hold_superseded:
                    data.update(previous_status=data["status"], status="held")
                    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
                    deadline = None
        records[key] = (raw, None, deadline)
    counts = {
        "records": len(records),
        "batches": len(batches),
        "notifications": len(notices),
        "cancelled": sum(n["status"] == "cancelled" for n in notices.values()),
        "bindings": len(obsolete),
        "superseded": len(superseded),
        "superseded_keys": sorted(superseded),
        "held": len(superseded) if hold_superseded else 0,
        "copying": sum(s.status == "copying" for s in batches.values()),
        "pending": len(snapshot["tasks"]),
        "jobs": len(snapshot["jobs"]),
        "excluded_acceptance": snapshot.get("excluded_acceptance", 0),
    }
    return records, batches, attachments, counts


def _check_links(store, batches, attachments):
    for parent, suffix in attachments:
        state = batches[parent]
        if suffix == "working":
            if store.working_target(state) == state:
                raise ValueError("工作表绑定无效")
        elif suffix.startswith("step:"):
            store.get_step(state, suffix[5:])
        elif suffix == "outcome":
            store.get_outcome(state)
        elif suffix == "history":
            if state.workflow == "triple":
                filled = store.get_step(state, "filled")
                if not filled:
                    raise ValueError("填充记录缺少处理备份")
                state = replace(state, target_token=filled.target_token)
            store.get_fill(state)
    for state in batches.values():
        if state.workflow == "triple" and state.status == "copied":
            delivery = store.get_step(state, "delivery")
            if (
                not delivery
                or delivery.target_token != state.target_token
                or delivery.status != "copied"
                or not store.get_outcome(state)
                or not all(store.get_step(state, stage) for stage in ("original", "filled"))
            ):
                raise ValueError("三份文件的交付记录不完整")


def _transfer(db, snapshot, *, write, rehearse=False, hold_superseded=False):
    if snapshot.get("format") != 1 or snapshot.get("prefix") != db.prefix:
        raise ValueError("快照版本或命名空间不匹配")
    if snapshot["mode"] != "cutover" and not (rehearse and snapshot["mode"] == "rehearsal"):
        raise ValueError("演练快照不可用于正式迁移")
    store = StateStore(db)
    records, batches, attachments, counts = _records(
        store, snapshot, hold_superseded=hold_superseded
    )
    if counts["superseded"] and not (rehearse or hold_superseded):
        raise ValueError("待发通知含已换表的旧链接，核对后方可显式暂缓发送")
    jobs = _jobs(snapshot)
    conn = db.conn
    if write:
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO ss_records(key,body,order_id,due_at) VALUES (%s,%s,%s,%s)",
                [(k, *v) for k, v in records.items()],
            )
            cursor.executemany(
                f"INSERT INTO ss_jobs({_JOB_COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", jobs
            )
    actual = {
        k: (body, order_id, due)
        for k, body, order_id, due in conn.execute(
            "SELECT key,body,order_id,due_at FROM ss_records"
        )
    }
    if (
        actual != records
        or jobs != conn.execute(f"SELECT {_JOB_COLUMNS} FROM ss_jobs ORDER BY seq").fetchall()
    ):
        raise ValueError("快照和状态库不一致，请保持停机并核对")
    if conn.execute("SELECT 1 FROM ss_leases LIMIT 1").fetchone():
        raise ValueError("目标库有运行锁，不能验收")
    _check_links(store, batches, attachments)
    return counts


def install(config, snapshot=None, *, empty=False, rehearse=False, hold_superseded=False):
    """全量建库、写入、回读在同一事务。已存在的库禁止覆盖。"""
    if (snapshot is None) != empty:
        raise ValueError("必须提供快照或明确初始化空库")
    with connect(config) as conn, conn.transaction(force_rollback=rehearse):
        conn.execute(_SCHEMA)
        conn.execute(
            "INSERT INTO ss_install(prefix,version) VALUES (%s,%s)",
            (config.state_prefix, SCHEMA_VERSION),
        )
        if empty:
            return {}
        return _transfer(
            Postgres(conn, config.state_prefix),
            snapshot,
            write=True,
            rehearse=rehearse,
            hold_superseded=hold_superseded,
        )


def _check_runtime_writes(db):
    """仅在强制回滚的验收事务中使用，探针记录对其他会话不可见。"""
    probe = "check-" + uuid4().hex
    if not db.acquire(probe, probe, 30) or not db.renew(probe, probe, 30):
        raise RuntimeError("状态库不能获取或续期运行锁")
    db.release(probe, probe)
    if not db.create(probe, "{}") or not db.replace(probe, "{}", '{"ok":true}'):
        raise RuntimeError("状态库不能写入或更新收据")
    db.discard(probe, '{"ok":true}')
    db.conn.execute("INSERT INTO ss_jobs(task_id,record_id) VALUES (%s,%s)", (probe, probe))
    updated = db.conn.execute("UPDATE ss_jobs SET attempts=1 WHERE task_id=%s", (probe,)).rowcount
    removed = db.conn.execute("DELETE FROM ss_jobs WHERE task_id=%s", (probe,)).rowcount
    if updated != 1 or removed != 1 or db.get(probe) is not None:
        raise RuntimeError("状态库不能正常更新或清理探针记录")


def verify(config, snapshot, *, hold_superseded=False):
    with database(config) as db, db.conn.transaction(force_rollback=True):
        db.conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        counts = _transfer(db, snapshot, write=False, hold_superseded=hold_superseded)
        _check_runtime_writes(db)
        return counts
