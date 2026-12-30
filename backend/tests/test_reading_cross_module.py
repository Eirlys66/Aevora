"""Cross-module reading regressions with real temporary SQLite and local model callbacks."""
import json
from contextlib import closing
from datetime import timedelta

import pytest

from app.clock import utcnow
from app.db import connect, tx
from app.errors import Conflict, Forbidden, InvalidRequest
from app.services import (
    daily_persona_activity, notification_attention, reading_auto_organize as manual,
    reading_door, reading_export_backup, reading_notifications, reading_organize_worker as worker,
    reading_spaces, reading_stats, reading_summaries, worker_heartbeat,
)
from app.services.reading_permissions import owner_reader, persona_reader, record_chapter_opened
from test_reading_phase3_wrapup import prepare_long_chapter, prepare_queued_pair
from test_reading_phase4d_memorial_stats_backup import _settings, _import_book


def answer(profile, messages):
    return {"model": "mock-org", "content": json.dumps({"summary": "test book"})}


@pytest.mark.parametrize("reopen", [False, True])
def test_lock_between_chunks(tmp_path, reopen):
    s, sp, _ = prepare_long_chapter(tmp_path)
    calls = []

    def lock(profile, messages):
        calls.append(messages)
        if len(calls) == 1:
            reading_door.set_manual_lock(s)
            if reopen:
                reading_door.open_door(s)
        return answer(profile, messages)

    with pytest.raises((Conflict, Forbidden)):
        reading_summaries.generate_chapter_summary(
            s, sp, 0, owner_reader(), max_chunk_chars=300, model_fn=lock)
    assert len(calls) == 1
    with closing(connect(s.db_path)) as c:
        assert not c.execute("SELECT 1 FROM reading_chapter_summaries").fetchone()


def test_export_no_sibling_book(tmp_path):
    s = _settings(tmp_path)
    spaces = []
    for i in [1, 2]:
        bid = _import_book(s, f"BOOK{i}", f"第一章 b{i}\n\n正文{i}")
        sp = reading_spaces.invite_persona_space(s, bid, "p_soren")["id"]
        spaces.append(sp)
        for reader in [owner_reader(), persona_reader("p_soren")]:
            reading_stats.mark_reader_completed(s, sp, reader, evidence_note=f"NOTE{i}")
    for fmt in ("json", "markdown"):
        result = json.dumps(reading_export_backup.export_reading_data(s, space_id=spaces[0], fmt=fmt))
        assert "BOOK1" in result and "BOOK2" not in result and "NOTE2" not in result
    books = reading_stats.get_reading_stats(s, space_id=spaces[1])["completed_books"]
    assert len(books) == 1 and not books[0]["is_first_joint_book"]
    with pytest.raises(InvalidRequest):
        reading_export_backup.export_reading_data(s, space_id=spaces[0], persona_id="other")


def test_manual_cannot_reclaim_completed(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    job = worker.claim_next_organize_job(s, "worker")
    assert worker.process_claimed_job(s, job, model_fn=answer)["status"] == "succeeded"
    stale = dict(job, status="queued", attempts=0)
    manual._execute_single_job(s, stale, owner_reader(), model_fn=lambda *_: pytest.fail("duplicate"))
    with closing(connect(s.db_path)) as c:
        assert c.execute("SELECT attempts FROM reading_organize_jobs WHERE id=?", (job["id"],)).fetchone()[0] == 1


def test_interrupted_manual_recover_while_disabled(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)

    def interrupt(*_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        manual.run_auto_organize_queue(s, sp, owner_reader(), limit=1, model_fn=interrupt)
    assert worker.recover_stale_organize_jobs(s, now=utcnow()+timedelta(days=1)) == 1
    daily_persona_activity.set_enabled(s, "p_soren", False)


def test_late_result_cannot_replace_new_owner(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    old = worker.claim_next_organize_job(s, "same")

    def interleave(profile, messages):
        new = worker.claim_next_organize_job(s, "same", now=utcnow()+timedelta(hours=1))
        assert new["id"] == old["id"]
        assert worker.process_claimed_job(s, new, model_fn=answer)["status"] == "succeeded"
        return {"model": "mock-org", "content": json.dumps({"summary": "late"})}

    worker.process_claimed_job(s, old, model_fn=interleave)
    with closing(connect(s.db_path)) as c:
        row = c.execute("SELECT j.status,s.summary_text FROM reading_organize_jobs j "
                        "JOIN reading_chapter_summaries s ON j.summary_id=s.id WHERE j.id=?", (old["id"],)).fetchone()
        assert tuple(row) == ("succeeded", "test book")
    worker.process_claimed_job(s, old, model_fn=lambda *_: pytest.fail("late dispatch"))


def test_manual_override_is_skipped(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    job = worker.claim_next_organize_job(s, "worker")
    result = reading_summaries.generate_chapter_summary(s, sp, job["chapter_index"], owner_reader(), model_fn=answer)
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("UPDATE reading_chapter_summaries SET is_manual_override=1 WHERE id=?", (result["summary"]["id"],))
    assert worker.process_claimed_job(s, job, model_fn=answer)["status"] == "skipped_manual"


def test_dynamic_heartbeat(tmp_path):
    s = _settings(tmp_path)
    heartbeat = worker_heartbeat.Heartbeat(s, loops={"reading_organize": False})
    for enabled in (True, False):
        worker.set_worker_enabled(s, enabled)
        heartbeat._write()
        assert json.loads(worker_heartbeat.path(s).read_text())["loops"]["reading_organize"] is enabled


def test_attention_over_twenty(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    with closing(connect(s.db_path)) as c, tx(c):
        book = c.execute("SELECT book_id FROM reading_spaces WHERE id=?", (sp,)).fetchone()[0]
        for i in range(21):
            reading_notifications.upsert_reading_notification(
                c, space_id=sp, book_id=book, persona_id="p_soren", thread_key=f"thread{i}", kind="reply")
    first = notification_attention.collect_attention(s, limit=20)
    notification_attention.mark_attention_read(s, [item["id"] for item in first["items"]])
    current = notification_attention.collect_attention(s)
    assert current["total"] == 21 and current["unread"] == 1


def test_stage_stops_before_merge_when_door_changes(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    record_chapter_opened(s, sp, 1, owner_reader())
    for chapter in (0, 1):
        reading_summaries.generate_chapter_summary(
            s, sp, chapter, owner_reader(),
            model_fn=lambda *_: {"model": "org", "content": json.dumps({"summary": "文" * 220})},
        )
    calls = []

    def close_before_merge(profile, messages):
        calls.append(messages)
        if len(calls) == 2:
            reading_door.set_manual_lock(s)
        return answer(profile, messages)

    with pytest.raises((Conflict, Forbidden)):
        reading_summaries.generate_stage_summary(
            s, sp, 0, 1, owner_reader(), max_chunk_chars=300, model_fn=close_before_merge)
    assert len(calls) == 2
    with closing(connect(s.db_path)) as c:
        assert not c.execute("SELECT 1 FROM reading_stage_summaries").fetchone()


def test_legacy_manual_job_recovers_without_dispatch(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("UPDATE reading_organize_jobs SET status='running', claimed_at=NULL, "
                  "updated_at='2020-01-01T00:00:00Z' WHERE space_id=?", (sp,))
    result = worker.run_organize_worker_round(s, model_fn=lambda *_: pytest.fail("disabled"))
    assert result["skipped_reason"] == "disabled"
    assert manual.get_auto_organize_state(s, sp, owner_reader())["counts"]["failed"] == 2
    daily_persona_activity.set_enabled(s, "p_soren", False)


def test_attention_all_pages_and_same_second_receipts(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    with closing(connect(s.db_path)) as c, tx(c):
        book = c.execute("SELECT book_id FROM reading_spaces WHERE id=?", (sp,)).fetchone()[0]
        for i in range(101):
            reading_notifications.upsert_reading_notification(
                c, space_id=sp, book_id=book, persona_id="p_soren", thread_key=f"n{i}", kind="reply")
    seen = set()
    for offset in (0, 50, 100):
        result = notification_attention.collect_attention(s, offset=offset)
        assert result["total"] == 101 and result["unread"] == 101 - offset
        page = [item["id"] for item in result["items"]]
        assert not seen.intersection(page)
        seen.update(page)
        notification_attention.mark_attention_read(s, page)
    assert len(seen) == 101
    for _ in range(2):
        with closing(connect(s.db_path)) as c, tx(c):
            reading_notifications.upsert_reading_notification(
                c, space_id=sp, book_id=book, persona_id="p_soren", thread_key="n0", kind="reply")
        result = notification_attention.collect_attention(s, limit=0)
        assert result == {"total": 101, "unread": 1, "items": []}
        latest = next(item for item in notification_attention.collect_attention(s, limit=101)["items"] if not item["read_at"])
        assert latest["id"] not in seen
        notification_attention.mark_attention_read(s, [latest["id"]])
        seen.add(latest["id"])


def test_pause_reclaims_orphan_only_when_unlocked(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    job = worker.claim_next_organize_job(s, "worker")
    with pytest.raises(Conflict):
        daily_persona_activity.set_enabled(s, "p_soren", False)
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("UPDATE reading_organize_jobs SET claimed_at=NULL,updated_at='2020-01-01T00:00:00Z' "
                  "WHERE id=?", (job["id"],))
    with daily_persona_activity.activity(s, "p_soren", "reading") as allowed:
        assert allowed
        with pytest.raises(Conflict):
            daily_persona_activity.set_enabled(s, "p_soren", False)
    assert daily_persona_activity.set_enabled(s, "p_soren", False)["activity_enabled"] is False
    assert manual.get_auto_organize_state(s, sp, owner_reader())["counts"]["failed"] == 1


def test_running_backup_does_not_resume_original_claim(tmp_path):
    s, sp = prepare_queued_pair(tmp_path)
    source = worker.claim_next_organize_job(s, "worker")
    bundle, _ = reading_export_backup.create_reading_backup_bundle(s)
    dest = _settings(tmp_path, "restored.db")
    reading_export_backup.restore_reading_backup_bundle(dest, bundle, confirm=True)
    with closing(connect(dest.db_path)) as conn:
        row = conn.execute("SELECT status,claimed_by,claimed_at FROM reading_organize_jobs WHERE id=?",
                           (source["id"],)).fetchone()
        assert tuple(row) == ("failed", "", None)
    assert worker.process_claimed_job(s, source, model_fn=answer)["status"] == "succeeded"


def test_manual_and_worker_race_same_snapshot(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    s, sp = prepare_queued_pair(tmp_path)
    candidate = manual.get_auto_organize_state(s, sp, owner_reader())["jobs"][0]
    with closing(connect(s.db_path)) as c, tx(c):
        c.execute("DELETE FROM reading_organize_jobs WHERE id!=?", (candidate["id"],))
    both = Barrier(2)
    calls = []

    def generate(profile, messages):
        calls.append(1)
        return answer(profile, messages)

    def run_manual():
        both.wait(timeout=5)
        return manual._execute_single_job(s, candidate, owner_reader(), model_fn=generate)

    def run_worker():
        both.wait(timeout=5)
        job = worker.claim_next_organize_job(s, "worker")
        return job and worker.process_claimed_job(s, job, model_fn=generate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fn) for fn in (run_manual, run_worker)]
        results = [f.result(timeout=10) for f in futures]
    assert [r["status"] for r in results if r] == ["succeeded"]
    assert calls == [1]


def _claim_in_child(settings, barrier, pipe):
    barrier.wait(timeout=20)
    pipe.send(worker.claim_next_organize_job(settings, "restarted"))
    pipe.close()


def test_process_exit_reclaim_and_late_result(tmp_path):
    """两个独立进程争同一任务，获胜者领取后退出，重启沿用执行者名称。"""
    import multiprocessing

    s, sp = prepare_queued_pair(tmp_path)
    with closing(connect(s.db_path)) as conn, tx(conn):
        conn.execute("DELETE FROM reading_organize_jobs WHERE id != "
                     "(SELECT id FROM reading_organize_jobs ORDER BY chapter_index LIMIT 1)")
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    pipes = [ctx.Pipe(False) for _ in range(2)]
    children = [ctx.Process(target=_claim_in_child, args=(s, barrier, writer)) for _, writer in pipes]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(30)
            assert child.exitcode == 0
        results = [reader.recv() for reader, _ in pipes]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(5)
        for reader, writer in pipes:
            reader.close()
            writer.close()
    old, = [row for row in results if row]
    assert old["space_id"] == sp
    assert worker.claim_next_organize_job(s, "restarted") is None
    new = worker.claim_next_organize_job(s, "restarted", now=utcnow()+timedelta(hours=1))
    assert old["id"] == new["id"] and old["claimed_by"] != new["claimed_by"]
    stale = worker.process_claimed_job(s, old, model_fn=lambda *_: pytest.fail("late dispatch"))
    assert stale["status"] == "superseded"
    assert worker.process_claimed_job(s, new, model_fn=answer)["status"] == "succeeded"
