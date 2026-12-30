"""Real SQLite claim, freeze and publication with deterministic interruption points."""
from contextlib import closing
import json

import pytest

from app.db import connect, tx
from app.errors import Conflict, UpstreamFailure
from app.services import daily_atomic_memories as atomic
from app.services import daily_distillation as dd
from test_daily_distillation import _make_model
from test_daily_distillation_operations import add_turns, setup_chat


@pytest.fixture
def chat(client, settings, monkeypatch):
    _, conversation = setup_chat(client, settings, monkeypatch)
    add_turns(client, conversation, 0, 2)
    return conversation


def snapshot(settings, chat):
    with closing(connect(settings.db_path)) as conn:
        batch, = conn.execute("SELECT * FROM daily_distillations WHERE conversation_id=?", (chat,))
        owner = conn.execute(
            "SELECT distill_owner FROM daily_conversations WHERE id=?", (chat,)
        ).fetchone()[0]
        atoms = [row[0] for row in conn.execute(
            "SELECT id FROM daily_atomic_memories WHERE conversation_id=? ORDER BY item_ordinal", (chat,)
        )]
        events = [row[0].split(".")[-1] for row in conn.execute(
            "SELECT type FROM daily_events WHERE conversation_id=? AND type LIKE 'daily.distillation.%' "
            "ORDER BY seq", (chat,)
        )]
    return dict(batch), owner, atoms, events


def unexpected_model(*args, **kwargs):
    pytest.fail("staged output or a held lease must prevent a second call")


@pytest.mark.parametrize("cause", ["snapshot_write_failed", "commit_failed", "lease_expired"])
def test_staged_recovery_preserves_material_order_and_commit(settings, chat, monkeypatch, cause):
    calls = []
    write = atomic.materialize_batch_snapshot
    insert = atomic.insert_batch_atomic_memories_tx
    points = []

    def snapshot_hook(*args, **kwargs):
        batch, owner, atoms, events = snapshot(settings, chat)
        assert batch["status"] == "running" and owner == batch["owner_token"]
        assert not atoms and events == ["started"]
        assert json.loads(batch["staged_items_json"]) == kwargs["payload"]["items"]
        with closing(connect(settings.db_path)) as conn, tx(conn):
            if cause == "lease_expired":
                conn.execute("UPDATE daily_conversations SET distill_expires_at=? WHERE id=?",
                             ("2000-01-01T00:00:00Z", chat))
        points.append("staged")
        if cause == "snapshot_write_failed":
            raise OSError("injected snapshot failure")
        return write(*args, **kwargs)

    def after_insert(conn, *args, **kwargs):
        created = insert(conn, *args, **kwargs)
        assert conn.in_transaction and len(created) == 1
        points.append("inserted")
        raise RuntimeError("injected rollback after atomic insert")

    with monkeypatch.context() as patch:
        patch.setattr(atomic, "materialize_batch_snapshot", snapshot_hook)
        patch.setattr(atomic, "insert_batch_atomic_memories_tx", after_insert)
        with pytest.raises(Conflict if cause == "lease_expired" else UpstreamFailure):
            dd.run_distillation(settings, chat, intent="manual", request_model=_make_model(calls=calls))
    assert points == (["staged", "inserted"] if cause == "commit_failed" else ["staged"])
    before, owner, atoms, events = snapshot(settings, chat)
    assert (before["status"], before["error_code"], owner, atoms) == ("staged", cause, None, [])
    assert events == ["started", "staged"]
    assert len(calls) == 1
    messages = json.loads(calls[0]["messages"][1]["content"])["messages"]
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "原文 0"), ("assistant", "收到。"), ("user", "原文 1"), ("assistant", "收到。")]
    scope = json.loads(before["scope_json"])
    assert scope["input_policy"] == "dialogue_and_images"
    assert [m["message_id"] for m in scope["messages"]] == [m["message_id"] for m in messages]
    result = dd.run_distillation(settings, chat, intent="manual", request_model=unexpected_model)
    after, owner, atoms, events = snapshot(settings, chat)
    for key in ("id", "operation_id", "digest", "scope_json", "staged_items_json", "trigger_source"):
        assert before[key] == after[key]
    assert before["owner_token"] != after["owner_token"] and after["attempt_count"] == 2
    assert owner is None and after["error_code"] is None
    assert events == ["started", "staged", "started", "succeeded"]
    assert after["status"] == result["status"] == "succeeded"
    assert result["atomic_ids"] == atoms and len(atoms) == result["atomic_count"] == 1
    assert result["batch_id"] == before["id"] and result["operation_id"] == before["operation_id"]
    assert result["message_count"] == 4 and result["remainder_messages"] == 0
    assert result["snapshot_sha256"] == after["snapshot_sha256"]
    with pytest.raises(Conflict) as no_more:
        dd.run_distillation(settings, chat, intent="manual", request_model=unexpected_model)
    assert no_more.value.detail == {"code_hint": "nothing_to_distill"}
    assert snapshot(settings, chat) == (after, None, atoms, events)


def test_expired_owner_cannot_finish_after_successful_takeover(settings, chat, monkeypatch):
    write = atomic.materialize_batch_snapshot
    winner = {}

    def handoff(*args, **kwargs):
        saved = write(*args, **kwargs)
        with pytest.raises(Conflict, match="正在整理"):
            dd._run_batch(settings, chat, intent="manual", request_model=unexpected_model)
        with closing(connect(settings.db_path)) as conn, tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_expires_at=? WHERE id=?",
                         ("2000-01-01T00:00:00Z", chat))
        monkeypatch.setattr(atomic, "materialize_batch_snapshot", write)
        winner.update(dd._run_batch(settings, chat, intent="manual", request_model=unexpected_model))
        return saved

    monkeypatch.setattr(atomic, "materialize_batch_snapshot", handoff)
    with pytest.raises(Conflict, match="失去处理权"):
        dd.run_distillation(settings, chat, intent="manual", request_model=_make_model())
    batch, owner, atoms, events = snapshot(settings, chat)
    assert batch["attempt_count"] == 2 and batch["status"] == winner["status"] == "succeeded"
    assert batch["id"] == winner["batch_id"] and batch["error_code"] is None
    assert owner is None and atoms == winner["atomic_ids"] and len(atoms) == 1
    assert events == ["started", "started", "succeeded"]


def test_changed_source_before_publication_invalidates_whole_batch(settings, chat, monkeypatch):
    write = atomic.materialize_batch_snapshot

    def change(*args, **kwargs):
        saved = write(*args, **kwargs)
        with closing(connect(settings.db_path)) as conn, tx(conn):
            conn.execute("UPDATE daily_messages SET content='变更后的原文' WHERE conversation_id=?", (chat,))
        return saved

    monkeypatch.setattr(atomic, "materialize_batch_snapshot", change)
    with pytest.raises(Conflict, match="scope_changed"):
        dd.run_distillation(settings, chat, intent="manual", request_model=_make_model())
    batch, owner, atoms, events = snapshot(settings, chat)
    assert (batch["status"], batch["error_code"], owner, atoms) == ("failed", "scope_changed", None, [])
    assert events == ["started", "failed"]
