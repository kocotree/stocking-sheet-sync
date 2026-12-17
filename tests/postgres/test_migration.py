import json
import time

import psycopg
import pytest

from stocking_sheet_sync.infrastructure import migration
from stocking_sheet_sync.infrastructure.postgres import RunLock, database
from stocking_sheet_sync.infrastructure.queue import TaskQueue
from stocking_sheet_sync.infrastructure.state import StateStore


def snapshot():
    old = {
        "record_id": "rec",
        "source_token": "src",
        "synced_at": "2026-12-10",
        "target_url": "https://example.com/original",
        "target_name": "原表",
    }

    def receipt(at, token):
        return json.dumps(
            {
                "record_id": "rec",
                "source_token": "src",
                "source_name": "雨具",
                "source_url": "u",
                "record_url": "r",
                "status": "copied",
                "target_name": "工作表",
                "target_url": "https://example.com/" + token,
                "target_token": token,
                "attempt_id": at,
                "request_id": at,
                "copied_at": at,
                "delivery_folder_token": "folder",
                "backup_name": "",
            }
        )

    def job(status, attempts):
        return {
            "record_id": "rec",
            "updated_at": "2026-12-10T12:00:00+08:00",
            "status": status,
            "attempts": str(attempts),
        }

    return {
        "format": 1,
        "prefix": "test",
        "mode": "cutover",
        "records": {
            "test:rec:src": json.dumps(old),
            "test:force:rec:2026-12-10": receipt("2026-12-10", "original"),
            "test:force:rec:2026-12-12": receipt("2026-12-12", "duplicate"),
            "test:force:rec:2026-12-12:working": json.dumps(
                {"request_id": "2026-12-10", "token": "original", "attempt_id": "2026-12-12"}
            ),
            "test:notifications:outbox:" + "a" * 64: json.dumps(
                {
                    "uuid": "a" * 32,
                    "status": "sending",
                    "lease_until": 100,
                    "recipient": "me",
                    "card": {},
                    "created_at": 1,
                    "attempts": 1,
                }
            ),
        },
        "tasks": [["99-0", {"record_id": "rec"}], ["100-0", {"record_id": "rec"}]],
        "jobs": {
            "100-0": [job("queued", 0), -1],
            "99-0": [job("running", 2), -1],
            "80-0": [dict(job("completed", 1), result="{}"), int(time.time() * 1000) + 123400],
        },
    }


def test_import_restores_original_binding_pending_retry_ttl_and_sending_claim(empty_db):
    snap = snapshot()
    migration.install(empty_db, snap)
    migration.verify(empty_db, snap)
    with database(empty_db) as db:
        store = StateStore(db)
        assert store.working_target(store.latest_order("rec")).target_token == "original"
        assert store.get_state("rec", "src").target_token == "original"
        assert list(store.notifications.due(100)) == ["test:notifications:outbox:" + "a" * 64]
        queue = TaskQueue(db, RunLock(db, worker=True).acquire_run_lock(300), 604800)
        assert queue.take().task_id == "99-0"
        assert queue.begin(queue.take()) == 3
        assert queue.status("80-0")["result"] == "{}"
        assert (
            db.conn.execute(
                "SELECT extract(epoch FROM expires_at)*1000 FROM ss_jobs WHERE task_id='80-0'"
            ).fetchone()[0]
            == snap["jobs"]["80-0"][1]
        )
    with pytest.raises(ValueError):
        migration.verify(empty_db, snap)
    with pytest.raises(psycopg.errors.DuplicateTable):
        migration.install(empty_db, snap)


@pytest.mark.parametrize("error", ["prefix", "binding", "orphan", "task", "ttl", "unknown", "mode"])
def test_unsafe_import_never_leaves_partial_database(empty_db, error):
    snap = snapshot()
    if error == "prefix":
        snap["prefix"] = "wrong"
    if error == "binding":
        del snap["records"]["test:force:rec:2026-12-10"]
    if error == "orphan":
        snap["tasks"].pop()
    if error == "task":
        snap["jobs"]["100-0"][0]["record_id"] = "other"
    if error == "ttl":
        snap["jobs"]["99-0"][1] = 100
    if error == "unknown":
        snap["records"]["test:force:rec:2026-12-12:weird"] = "extra"
    if error == "mode":
        snap["mode"] = "rehearsal"
    with pytest.raises(ValueError):
        migration.install(empty_db, snap)
    with psycopg.connect(empty_db.state_database_url) as conn:
        assert conn.execute("SELECT to_regclass('ss_install')").fetchone() == (None,)


def test_rehearsal_rolls_back_and_supports_a_second_run(empty_db):
    snap = snapshot()
    snap["mode"] = "rehearsal"
    for _ in range(2):
        result = migration.install(empty_db, snap, rehearse=True)
        assert result["bindings"] == 1 and result["pending"] == 2


def test_obsolete_link_needs_explicit_hold_and_cannot_be_resent(empty_db):
    snap = snapshot()
    key = "test:notifications:outbox:" + "a" * 64
    notice = json.loads(snap["records"][key])
    notice["card"] = {"url": "https://example.com/duplicate"}
    snap["records"][key] = json.dumps(notice)
    assert migration.install(empty_db, snap, rehearse=True)["superseded"] == 1
    with pytest.raises(ValueError, match="旧链接"):
        migration.install(empty_db, snap)
    migration.install(empty_db, snap, hold_superseded=True)
    counts = migration.verify(empty_db, snap, hold_superseded=True)
    assert counts["superseded_keys"] == [key] and counts["held"] == 1
    with database(empty_db) as db:
        box = StateStore(db).notifications
        assert not list(box.due(101))
        assert box.claim(key, 101, 20) is None
        assert json.loads(db.get(key))["card"] == notice["card"]


def test_migration_cli_needs_only_app_database_and_original_prefix(
    empty_db, monkeypatch, tmp_path, capsys
):
    import io
    import sys

    from stocking_sheet_sync.entrypoints.migrate import run

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/config.toml").write_text('[redis]\nkey_prefix="test"\n')
    monkeypatch.setenv("STATE_DATABASE_URL", empty_db.state_database_url)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(snapshot())))
    assert run(["rehearse"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["batches"] == 3 and result["pending"] == 2


def test_verify_refuses_read_only_connection_and_leaves_real_rows_untouched(empty_db):
    from dataclasses import replace

    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    snap = snapshot()
    migration.install(empty_db, snap)
    dsn = empty_db.state_database_url
    options = conninfo_to_dict(dsn)["options"] + " -c default_transaction_read_only=on"
    readonly = replace(empty_db, state_database_url=make_conninfo(dsn, options=options))
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        migration.verify(readonly, snap)
    for _ in range(2):
        assert migration.verify(empty_db, snap)["pending"] == 2
    with database(empty_db) as db:
        assert db.conn.execute("SELECT count(*) FROM ss_jobs").fetchone() == (3,)
        assert db.conn.execute("SELECT count(*) FROM ss_records").fetchone() == (5,)
        assert db.conn.execute("SELECT count(*) FROM ss_leases").fetchone() == (0,)


def test_empty_initialization_needs_explicit_new_environment_ack(empty_db, monkeypatch, tmp_path):
    from stocking_sheet_sync.entrypoints.migrate import run

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config/config.toml").write_text('[state]\nkey_prefix="test"\n')
    monkeypatch.setenv("STATE_DATABASE_URL", empty_db.state_database_url)
    with pytest.raises(SystemExit) as exc:
        run(["init-empty"])
    assert exc.value.code == 2
    assert run(["init-empty", "--new-environment"]) == 0
    with database(empty_db) as db:
        assert not db.orders("rec")


def test_cancelled_notice_cannot_be_recreated_or_sent_after_migration(empty_db):
    snap = snapshot()
    key = "test:notifications:outbox:" + "a" * 64
    receipt = dict(
        uuid="a" * 32,
        status="cancelled",
        created_at=1,
        attempts=100,
        cancelled_at=10,
        reason="superseded",
    )
    snap["records"][key] = json.dumps(receipt)
    migration.install(empty_db, snap)
    assert migration.verify(empty_db, snap)["cancelled"] == 1
    with database(empty_db) as db:
        assert not db.create(key, "replacement")
        outbox = StateStore(db).notifications
        assert not list(outbox.due(1000)) and not outbox.claim(key, 1000, 1)
    snap["records"][key] = json.dumps(dict(receipt, card={}))
    with pytest.raises(ValueError):
        migration.verify(empty_db, snap)


def test_pooled_state_transactions_scope_timeouts_and_rollback(config):
    from stocking_sheet_sync.infrastructure.postgres import PoolSession, connect

    with connect(config) as conn:
        session = PoolSession(conn)
        assert session.execute("SHOW statement_timeout").fetchone() == ("15s",)
        assert session.execute("SHOW lock_timeout").fetchone() == ("3s",)
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        with session.transaction(force_rollback=True):
            session.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            session.execute("INSERT INTO ss_records(key,body) VALUES ('probe', 'value')")
            assert session.execute("SELECT body FROM ss_records").fetchone() == ("value",)
        assert session.execute("SELECT body FROM ss_records").fetchone() is None
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
