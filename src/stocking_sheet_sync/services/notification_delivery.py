"""只发送与补发通知，不重新读取或写入任何业务表。"""

from stocking_sheet_sync.infrastructure.feishu.errors import FeishuApiError
from stocking_sheet_sync.infrastructure.notification_outbox import NotificationOutbox


class NotificationDelivery:
    def __init__(
        self,
        outbox: NotificationOutbox,
        client,
        logger,
        now,
        lease_seconds: int,
        *,
        recipients: set[str],
        monitor: str,
    ):
        self.recipients = recipients
        self.monitor = monitor
        self.outbox = outbox
        self.client = client
        self.logger = logger
        self.now = now
        self.lease_seconds = lease_seconds

    def send(self, event: str, recipients: tuple[str, ...], card: dict) -> None:
        """全部入队成功后再尝试发送；部分收件人失败不影响其余人。"""
        keys = [
            self.outbox.enqueue(event, who, card, self.now()) for who in dict.fromkeys(recipients)
        ]
        for key in keys:
            self._deliver(key)

    def retry(self) -> None:
        """后台每轮处理到期通知，进程重启后继续读取相同持久记录。"""
        for key in self.outbox.due(self.now()):
            self._deliver(key)

    def _deliver(self, key: str) -> None:
        claim = self.outbox.claim(key, self.now(), self.lease_seconds)
        if claim is None:
            return
        data = claim.data
        if data["recipient"] not in self.recipients:
            self.outbox.cancel(claim, self.now(), "removed")
            return
        try:
            result = self.client.send_card(
                data["recipient"], data["card"], message_uuid=data["uuid"]
            )
        except Exception as error:
            if isinstance(error, FeishuApiError) and error.code == 230013:
                self._unavailable(claim)
                return
            self.outbox.defer(claim, self.now(), str(error))
            self.logger.exception("通知发送失败，已保存待补发：recipient=%s", data["recipient"])
            return
        message_id = (result or {}).get("message_id", "")
        self.outbox.complete(claim, self.now(), message_id)
        self.logger.info("通知已发送：recipient=%s message_id=%s", data["recipient"], message_id)

    def _unavailable(self, claim):
        """仅处理飞书确认的不可达用户，先持久化独立告警，再结束原通知。"""
        recipient = claim.data["recipient"]
        self.logger.error("飞书拒投 230013，停止此卡片补发：接收人尾号=%s", recipient[-6:])
        if self.monitor and self.monitor in self.recipients and self.monitor != recipient:
            card = {
                "header": {
                    "template": "orange",
                    "title": {"tag": "plain_text", "content": "下单需求 · 通知未送达"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "plain_text",
                            "content": f"接收人 ID 尾号 {recipient[-6:]} 不在机器人可用范围内"
                            "（230013）。"
                            "已停止向该用户补发本条消息，请核对通知名单和应用权限。",
                        },
                    }
                ],
            }
            self.outbox.enqueue("unavailable:" + claim.data["uuid"], self.monitor, card, self.now())
        self.outbox.cancel(claim, self.now(), "unavailable")
