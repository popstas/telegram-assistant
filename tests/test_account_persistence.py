import sqlite3

import pytest

from telegram_assistant.persistence.folder_cache import FolderMembershipCache
from telegram_assistant.persistence.rate_gate import RateGateStore
from telegram_assistant.persistence.store import IdempotencyConflictError, OperationStore


def test_cross_account_group_replay_is_rejected(tmp_path):
    path = tmp_path / "state.db"
    first = OperationStore(path, account_id="sales")
    second = OperationStore(path, account_id="finance")
    op = first.begin_operation(
        operation_type="group_create", idempotency_key="client-1", request_payload={}
    )
    first.complete_operation(op.operation.id, {"chat_id": 123})
    with pytest.raises(IdempotencyConflictError, match="sales"):
        second.begin_operation(
            operation_type="group_create", idempotency_key="client-1", request_payload={}
        )
    with pytest.raises(IdempotencyConflictError):
        second.reset_operation_for_retry(op.operation.id)
    assert first.get_operation(op.operation.id).account_id == "sales"


def test_old_operations_remain_bound_after_repeated_bootstrap(tmp_path):
    path = tmp_path / "state.db"
    store = OperationStore(path)
    op = store.begin_operation(
        operation_type="group_create", idempotency_key="old", request_payload={}
    )
    assert OperationStore(path).get_operation(op.operation.id).account_id == "default"
    assert OperationStore(path).get_operation(op.operation.id).account_id == "default"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT account_id FROM operations").fetchone()[0] == "default"


def test_folder_cache_and_pacing_are_account_scoped(tmp_path):
    path = tmp_path / "state.db"
    first = FolderMembershipCache(path, account_id="sales")
    second = FolderMembershipCache(path, account_id="finance")
    first.save({1: ("Clients", {10})}, 100)
    second.save({1: ("Clients", {20})}, 100)
    first.clear()
    assert first.load() is None
    assert second.load()[0] == {1: ("Clients", {20})}
    a = RateGateStore(path, account_id="sales")
    b = RateGateStore(path, account_id="finance")
    assert a.reserve("pin:1", 10, 100) == 0
    assert b.reserve("pin:1", 10, 100) == 0
    assert a.reserve("pin:1", 10, 100) == 10


def test_actual_legacy_schema_and_items_migrate_without_losing_state(tmp_path):
    path = tmp_path / "legacy.db"
    original = OperationStore(path)
    operation = original.begin_operation(
        operation_type="topic_create",
        idempotency_key="legacy-task",
        request_payload={"topic_name": "Work"},
    ).operation
    item, _ = original.begin_item(
        operation_id=operation.id, idempotency_key="legacy-item", request_payload={"title": "Saved"}
    )
    original.complete_item(item.id, {"topic_id": 456})
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE operations DROP COLUMN account_id")
        connection.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
    migrated = OperationStore(path)
    assert migrated.get_operation(operation.id).account_id == "default"
    assert migrated.get_operation(operation.id).request_payload == {"topic_name": "Work"}
    assert migrated.list_items(operation.id)[0].result_payload == {"topic_id": 456}
    assert OperationStore(path).get_operation(operation.id).account_id == "default"
