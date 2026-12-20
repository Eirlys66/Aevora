"""worker 心跳：页面必须能分清「配置里开了循环」和「进程真的在跑」。

这一组用例只验心跳本身的口径。它们故意不碰模型、不碰数据库表——心跳的全部
意义就是"不需要这些东西也能说出进程在不在"。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.services import worker_heartbeat


def _iso(seconds_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@pytest.fixture()
def beat_file(settings):
    path = worker_heartbeat.path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    yield path
    path.unlink(missing_ok=True)


def test_missing_file_is_reported_as_not_running(settings, beat_file):
    state = worker_heartbeat.read(settings)
    assert state["seen"] is False
    assert state["running"] is False
    assert state["reason"] and "心跳文件" in state["reason"]


def test_fresh_beat_is_running(settings, beat_file):
    worker_heartbeat.beat(settings, loops={"recall_index": True, "nightly_consolidation": True})
    state = worker_heartbeat.read(settings)
    assert state["seen"] is True
    assert state["running"] is True
    assert state["loops"] == {"recall_index": True, "nightly_consolidation": True}
    assert state["age_seconds"] is not None and state["age_seconds"] >= 0
    assert state["pid"] and state["pid"] > 0


def test_stale_beat_is_not_running(settings, beat_file):
    beat_file.write_text(
        json.dumps({"version": 1, "at": _iso(240), "pid": 999, "running": True,
                    "loops": {"nightly_consolidation": True}}),
        encoding="utf-8",
    )
    state = worker_heartbeat.read(settings)
    # 文件在，但过期了：这不是"在跑"，也不是"从没启动过"。
    assert state["seen"] is True
    assert state["running"] is False
    assert "已超过" in (state["reason"] or "")


def test_clean_stop_is_not_running(settings, beat_file):
    worker_heartbeat.beat(settings, loops={"nightly_consolidation": True}, running=False)
    state = worker_heartbeat.read(settings)
    assert state["seen"] is True
    assert state["running"] is False
    assert "已停止" in (state["reason"] or "")


def test_corrupt_file_is_not_evidence(settings, beat_file):
    beat_file.write_text('{"version": 1, "at": ', encoding="utf-8")
    state = worker_heartbeat.read(settings)
    assert state["seen"] is False
    assert state["running"] is False


def test_future_stamp_is_not_evidence(settings, beat_file):
    beat_file.write_text(
        json.dumps({"version": 1, "at": _iso(-600), "pid": 999, "running": True,
                    "loops": {"nightly_consolidation": True}}),
        encoding="utf-8",
    )
    state = worker_heartbeat.read(settings)
    assert state["running"] is False


def test_loops_are_reported_as_written(settings, beat_file):
    """进程在跑但没开夜间巩固：页面必须能说出这一点，不能含混成"已启用"。"""
    worker_heartbeat.beat(settings, loops={"recall_index": True, "nightly_consolidation": False})
    state = worker_heartbeat.read(settings)
    assert state["running"] is True
    assert state["loops"]["nightly_consolidation"] is False


def test_heartbeat_thread_writes_then_clears(settings, beat_file):
    thread = worker_heartbeat.Heartbeat(
        settings, loops={"recall_index": False, "nightly_consolidation": True}, interval=60.0,
    )
    thread.start()
    assert thread.is_alive()
    state = worker_heartbeat.read(settings)
    assert state["running"] is True, "线程一起来就该先写一次心跳"

    thread.stop()
    state = worker_heartbeat.read(settings)
    assert state["seen"] is True
    assert state["running"] is False, "干净退出后不能还说在跑"


def test_beat_is_atomic_and_leaves_no_temp_file(settings, beat_file):
    worker_heartbeat.beat(settings, loops={"nightly_consolidation": True})
    leftovers = [p.name for p in Path(beat_file).parent.iterdir() if p.name.startswith(".worker-heartbeat")]
    assert leftovers == []
