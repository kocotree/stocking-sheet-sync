import json
from dataclasses import replace
from unittest.mock import Mock

from stocking_sheet_sync.infrastructure.feishu.errors import FeishuApiError
from tests.services.test_three_copy import setup


def test_unavailable_recipient_is_retired_and_owner_gets_one_alert(tmp_path, monkeypatch):
    service, client, store, clock, *_ = setup(tmp_path)
    service.config = replace(
        service.config, notify_open_ids=("ou_gone", "ou_test"), monitor_open_id="ou_test"
    )
    sent = client.send_card
    failed = []

    def send(recipient, card, **kwargs):
        if recipient == "ou_gone":
            failed.append(recipient)
            raise FeishuApiError("unavailable", 230013, 400)
        return sent(recipient, card, **kwargs)

    monkeypatch.setattr(client, "send_card", send)
    assert service.run_record("rec_test").result == "copied"
    for _ in range(3):
        clock.advance(minutes=90)
        service.retry_notifications()
    assert failed == ["ou_gone"]
    assert client.sent_to == ["ou_test", "ou_test"]
    assert "230013" in str(client.sent_cards[-1])
    assert "copy-3" not in str(client.sent_cards[-1])
    assert client.copy_count == 3
    cancelled = [
        json.loads(v)
        for k, v in store.strings.items()
        if "notifications:" in k and json.loads(v)["status"] == "cancelled"
    ]
    assert len(cancelled) == 1
    assert not {"recipient", "card", "last_error", "next_attempt"} & cancelled[0].keys()


def test_owner_unavailable_does_not_loop_or_create_self_alert(tmp_path, monkeypatch):
    service, client, _, clock, *_ = setup(tmp_path)
    service.config = replace(service.config, monitor_open_id="ou_test")
    send = Mock(side_effect=FeishuApiError("unavailable", 230013, 400))
    monkeypatch.setattr(client, "send_card", send)
    service.run_record("rec_test")
    for _ in range(3):
        clock.advance(minutes=90)
        service.retry_notifications()
    assert send.call_count == 1


def test_retry_rechecks_recipient_list_and_only_stops_for_confirmed_rejection(
    tmp_path, monkeypatch
):
    service, client, _, clock, *_ = setup(tmp_path)
    service.config = replace(service.config, notify_open_ids=("ou_other", "ou_test"))
    send = Mock(side_effect=FeishuApiError("limit", 230020, 429))
    monkeypatch.setattr(client, "send_card", send)
    service.run_record("rec_test")
    service.config = replace(service.config, notify_open_ids=("ou_test",))
    clock.advance(minutes=2)
    service.retry_notifications()
    assert [c.args[0] for c in send.call_args_list] == ["ou_other", "ou_test", "ou_test"]
