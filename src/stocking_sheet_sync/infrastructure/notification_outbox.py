"""持久通知状态；与业务复制状态分开，使用 CAS 认领和确认。"""

import hashlib
import json
import uuid
from dataclasses import dataclass

from stocking_sheet_sync.infrastructure.lease import assert_run_lock


def due_at(data):
    if data["status"] == "pending":
        return data["next_attempt"]
    if data["status"] == "sending":
        return data["lease_until"]
    if data["status"] in {"sent", "held", "cancelled"}:
        return None
    raise ValueError("未知的通知状态")


class NotificationPersistenceError(RuntimeError):
    """通知尚未可靠保存，调用方必须保留任务以便恢复。"""


@dataclass(frozen=True)
class NotificationClaim:
    key: str
    raw: str
    data: dict


class NotificationOutbox:
    def __init__(self, db):
        self.db = db
        self.prefix = db.prefix + ":notifications:outbox:"

    def enqueue(self, event: str, recipient: str, card: dict, now: float) -> str:
        """先保存完整通知；同批次、内容和接收人重复入队复用既有状态。"""
        identity = json.dumps([event, recipient, card], ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(identity.encode()).hexdigest()
        key = self.prefix + digest
        data = {
            "recipient": recipient,
            "card": card,
            "uuid": digest[:32],
            "status": "pending",
            "attempts": 0,
            "next_attempt": now,
            "created_at": now,
        }
        try:
            assert_run_lock()
            self.db.create(key, self._encode(data), due_at=now)
        except Exception as error:
            raise NotificationPersistenceError("通知入队失败，保留任务等待恢复") from error
        return key

    def due(self, now: float, *, limit: int = 20):
        """枚举到期及发送占位过期的通知，已发送标记不再发送。"""
        try:
            assert_run_lock()
            for (key,) in self.db.due(now, limit):
                yield key
        except Exception as error:
            raise NotificationPersistenceError("通知待发状态读取失败") from error

    def claim(self, key: str, now: float, lease_seconds: int) -> NotificationClaim | None:
        """CAS 认领单个接收人的通知；进程退出后占位可超时恢复。"""
        try:
            assert_run_lock()
            raw = self.db.get(key)
            if raw is None:
                raise ValueError("通知记录不存在")
            data = json.loads(raw)
            if not self._ready(data, now):
                return None
            data.update(
                status="sending",
                lease_until=now + lease_seconds,
                claim_id=uuid.uuid4().hex,
                attempts=data["attempts"] + 1,
            )
            encoded = self._encode(data)
            if not self.db.replace(key, raw, encoded, due_at=due_at(data)):
                return None
            return NotificationClaim(key, encoded, data)
        except Exception as error:
            raise NotificationPersistenceError("通知认领失败") from error

    def complete(self, claim: NotificationClaim, now: float, message_id: str = "") -> None:
        """保存送达回执和长期去重标记，移除已发送卡片正文。"""
        data = {k: v for k, v in claim.data.items() if k not in {"card", "last_error"}}
        data.update(status="sent", delivered_at=now, message_id=message_id)
        self._replace(claim, data)

    def cancel(self, claim: NotificationClaim, now: float, reason: str) -> None:
        """撤销待发卡片，仅保留去重与核对所需字段，不伪造送达回执。"""
        data = {k: claim.data[k] for k in ("uuid", "created_at", "attempts")}
        data.update(status="cancelled", reason=reason, cancelled_at=now)
        self._replace(claim, data)

    def defer(self, claim: NotificationClaim, now: float, error: str) -> None:
        """失败通知不丢弃，按一分钟起的退避补发，最长间隔一小时。"""
        delay = min(3600, 60 * (2 ** min(claim.data["attempts"] - 1, 6)))
        data = {**claim.data, "status": "pending", "next_attempt": now + delay, "last_error": error}
        self._replace(claim, data)

    def _replace(self, claim: NotificationClaim, data: dict) -> None:
        try:
            assert_run_lock()
            if not self.db.replace(claim.key, claim.raw, self._encode(data), due_at=due_at(data)):
                raise RuntimeError("通知占位已变化，停止旧执行者确认")
        except Exception as error:
            raise NotificationPersistenceError("通知结果未保存，保留记录等待恢复") from error

    @staticmethod
    def _ready(data: dict, now: float) -> bool:
        deadline = due_at(data)
        return deadline is not None and deadline <= now

    @staticmethod
    def _encode(data: dict) -> str:
        return json.dumps(data, ensure_ascii=False, sort_keys=True)
