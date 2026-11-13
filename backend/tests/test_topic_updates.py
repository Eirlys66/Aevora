"""更新轮与积压接入：只登记归属，不调模型。

这一批验的是**边界**，不是文案：
候选主题不许接、已处理/已释放的不许回流、换过版的不许接、点名里有一份不合格
整笔不落地、重复接入不重复建轮也不重复加成员、原归属时间不被改写成"今天"。

模型全是假响应；时间用 ``now=`` 推，不真等 7 天。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.db import connect
from app.errors import Conflict, InvalidRequest
from app.services import daily_materials, daily_topic_digests, daily_topic_updates

from test_topic_digests import (  # noqa: F401 — 复用同一套造数据工具
    FIVE_PARAGRAPHS,
    _configure,
    _create_reply,
    _judge,
    _judge_all,
    _later,
    _material_id,
    _memory,
    _persona,
    _register,
    _rows,
    _topic,
)


def _iso(delta: timedelta) -> str:
    moment = datetime.now(timezone.utc) + delta
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _active_topic(client, settings, *, key: str = "upd") -> tuple[dict, dict]:
    """一个 active 主题：一份材料、一次综合、一轮 published。

    转正之后第 1 轮就关闭了，成员带着 ``synthesized``——这正是"积压"要排除的那类。
    """
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, key)
    material = _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "周末买菜")
    topic = _topic(settings, persona["id"], "周末买菜")
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=lambda profile, messages: _create_reply(
            [{"material_id": material["id"], "paragraphs": [1, 2, 3]}]
        ),
        now=_later(0),
    )
    assert out["status"] == "published", out
    after = _topic(settings, persona["id"], "周末买菜")
    assert after["status"] == "active", after
    return persona, after


def _assign(settings, persona_id: str, topic_id: str, paragraphs: list[int]) -> None:
    """把新登记的材料归到这个正式主题。"""
    _judge(settings, persona_id, [{
        "judgement": "assign", "topic_id": topic_id,
        "paragraphs": paragraphs, "reason": "测试归属",
    }])


def _backlog_material(
    client, settings, persona: dict, topic: dict, *, key: str,
    paragraphs: list[int] | None = None, body: str = FIVE_PARAGRAPHS,
) -> str:
    """造一份**历史积压**：已归进 active 主题、没有处理记录，躺在早已关闭的候选轮里。

    为什么不走判定：正常路径已经造不出这种数据了——材料一被归进 active 主题就会
    直接进更新轮（M-121）。这里按 v107 时期的形状手工落一条当前判定 + 第 1 轮成员行，
    正是 ``adopt_pending`` 要处理的陈料；"新材料自动进更新轮"另有专门用例。
    """
    memory = _memory(client, settings, persona["id"], body, key)
    material = _register(settings, persona["id"], memory)
    refs = paragraphs or [1, 2, 3, 4, 5]
    stamp = _later(0)
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_material_judgements "
            "(id,persona_id,material_id,topic_id,decision_no,is_current,judgement,"
            "paragraph_refs,decided_by,reason,judge_run_id,created_at,last_checked_at) "
            "VALUES (?,?,?,?,1,1,'assign',?,'model','历史积压',NULL,?,?)",
            (f"judgement_hist_{key}", persona["id"], material["id"], topic["id"],
             json.dumps(refs), stamp, stamp),
        )
        conn.execute(
            "INSERT INTO daily_topic_round_materials "
            "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"roundmat_hist_{key}", persona["id"], topic["id"], 1, material["id"],
             f"judgement_hist_{key}", stamp),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return str(material["id"])


def _new_material(
    client, settings, persona: dict, topic: dict, *, key: str,
    paragraphs: list[int] | None = None, body: str = FIVE_PARAGRAPHS,
) -> str:
    """走真实链路加一份**新材料**：判定把它归进这个 active 主题。"""
    memory = _memory(client, settings, persona["id"], body, key)
    material = _register(settings, persona["id"], memory)
    _assign(settings, persona["id"], str(topic["id"]), paragraphs or [1, 2, 3, 4, 5])
    return str(material["id"])


def _age(settings, material_id: str, delta: timedelta) -> str:
    """把轮次成员的原归属时间改成过去——模拟"它已经等了很久"。"""
    stamp = _iso(delta)
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE daily_topic_round_materials SET added_at=? WHERE material_id=?",
            (stamp, material_id),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return stamp


def _count(settings, table: str) -> int:
    return int(_rows(settings, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])


# ── U1 预览只读 ─────────────────────────────────────────────
def test_preview_lists_backlog_and_writes_nothing(client, settings):
    persona, topic = _active_topic(client, settings)
    material = _backlog_material(client, settings, persona, topic, key="u1")
    added = _age(settings, material, timedelta(days=-20))

    before = {
        table: _count(settings, table)
        for table in ("daily_topic_rounds", "daily_topic_round_materials",
                      "daily_material_dispositions", "daily_topic_synthesis_runs")
    }
    view = daily_topic_updates.preview_adoption(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    after = {table: _count(settings, table) for table in before}
    assert before == after

    assert view["model_calls"] == 0
    (one,) = view["topics"]
    assert one["topic"]["status"] == "active"
    assert one["target_round"]["mode"] == "create"
    assert one["target_round"]["round_no"] == int(topic["current_round_no"]) + 1
    assert [item["material_id"] for item in one["to_add"]] == [material]
    assert one["to_add"][0]["first_added_at"] == added
    # 20 天前就归进来了，最长等待线早过：这是"它已经等了很久"，不是异常。
    assert one["wait_line"]["satisfied"] is True
    assert one["threshold"]["met"] is True
    # 转正那一轮的成员带着 synthesized，不接。
    assert [item["last_outcome"] for item in one["skipped"]] == ["synthesized"]


# ── U2 接入建更新轮、原归属时间不变 ─────────────────────────
def test_adopt_creates_update_round_and_keeps_original_added_at(client, settings):
    persona, topic = _active_topic(client, settings)
    material = _backlog_material(client, settings, persona, topic, key="u2")
    added = _age(settings, material, timedelta(days=-20))
    runs_before = _count(settings, "daily_topic_synthesis_runs")

    result = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
        key="adopt-u2", operator="tester",
    )
    assert result["status"] == "adopted", result
    assert result["round_created"] is True
    assert result["model_calls"] == 0
    assert _count(settings, "daily_topic_synthesis_runs") == runs_before

    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert [row["kind"] for row in rounds] == ["candidate", "update"]
    update = rounds[1]
    assert update["round_no"] == result["round_no"]
    assert update["closed_at"] is None
    assert update["expires_at"] == _plus(added, 7)

    members = _rows(
        settings,
        "SELECT * FROM daily_topic_round_materials WHERE round_no=?",
        (update["round_no"],),
    )
    assert [row["material_id"] for row in members] == [material]
    # 原归属时间：不是"今天"，否则 20 天的等待被悄悄清零。
    assert members[0]["added_at"] == added

    after = _topic(settings, persona["id"], "周末买菜")
    assert int(after["current_round_no"]) == update["round_no"]
    assert result["pending"]["materials"] == 1
    assert result["wait_line"]["satisfied"] is True

    events = _rows(
        settings,
        "SELECT * FROM daily_memory_events WHERE type='daily.topic.update.adopted'",
    )
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["material_ids"] == [material] and payload["round_created"] is True


def _plus(stamp: str, days: int) -> str:
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (moment + timedelta(days=days)).isoformat().replace("+00:00", "Z")


# ── U3 重复接入不重复建轮、不重复加成员 ─────────────────────
def test_adopt_twice_reuses_round_and_keeps_one_member_row(client, settings):
    persona, topic = _active_topic(client, settings)
    _backlog_material(client, settings, persona, topic, key="u3")

    first = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]), key="k1",
    )
    assert first["status"] == "adopted", first
    rounds_after_first = _count(settings, "daily_topic_rounds")
    members_after_first = _count(settings, "daily_topic_round_materials")

    second = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]), key="k2",
    )
    assert second["status"] == "noop", second
    assert second["round_no"] == first["round_no"]
    assert _count(settings, "daily_topic_rounds") == rounds_after_first
    assert _count(settings, "daily_topic_round_materials") == members_after_first

    # 再来一份新材料：更新轮已经开着，登记时就直接进这一轮，不需要再接入一次。
    # 这也是"更新轮开着"和"开更新轮"的区别：前者是自动登记，后者要人按。
    third = _new_material(client, settings, persona, topic, key="u3-b")
    fourth = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    assert fourth["status"] == "noop", fourth
    assert third in fourth["already_in_round"]
    assert _count(settings, "daily_topic_rounds") == rounds_after_first
    row = _rows(
        settings, "SELECT * FROM daily_topic_round_materials WHERE material_id=?", (third,)
    )[0]
    assert int(row["round_no"]) == first["round_no"]


# ── U4 已处理/已释放不回流 ──────────────────────────────────
def test_adopt_never_brings_back_processed_or_released(client, settings):
    persona, topic = _active_topic(client, settings)
    # 转正那轮的材料已经被 synthesized；再造一份 released_expired 的。
    released = _backlog_material(client, settings, persona, topic, key="u4")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_material_dispositions "
            "(id,persona_id,material_id,topic_id,topic_round_no,judgement_id,"
            "judgement_paragraphs,attempt_no,is_current,outcome,reason,closed_at) "
            "SELECT 'disp_test_released', persona_id, material_id, topic_id, round_no,"
            " judgement_id, '[]', 1, 1, 'released_expired', '到期释放', ?"
            " FROM daily_topic_round_materials WHERE material_id=?",
            (_iso(timedelta(days=-1)), released),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    fresh = _backlog_material(client, settings, persona, topic, key="u4-b")
    result = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    assert [item["material_id"] for item in result["adopted"]] == [fresh]
    reasons = {item["material_id"]: item["reason"] for item in result["skipped"]}
    assert released in reasons and "released_expired" in reasons[released]
    # 释放记录一条没改：不是"删了它再当没发生"。
    rows = _rows(
        settings,
        "SELECT * FROM daily_material_dispositions WHERE material_id=?",
        (released,),
    )
    assert len(rows) == 1 and rows[0]["outcome"] == "released_expired"

    # 点名要接已释放的那份：整笔拒绝，不是"跳过去接别的"。
    with pytest.raises(InvalidRequest):
        daily_topic_updates.adopt_pending(
            settings, persona_id=persona["id"], topic_id=str(topic["id"]),
            material_ids=[released],
        )


# ── U5 换过版的不接 ────────────────────────────────────────
def test_adopt_refuses_material_whose_revision_was_replaced(client, settings):
    from app.services import daily_memories

    persona, topic = _active_topic(client, settings)
    material = _backlog_material(client, settings, persona, topic, key="u5")
    pool = _rows(settings, "SELECT * FROM daily_material_pool WHERE id=?", (material,))[0]
    memory = _rows(settings, "SELECT * FROM daily_memories WHERE id=?", (pool["memory_id"],))[0]
    # 用原来那条 T1 的来源消息做修订（来源必须属于同一人格、真实存在）。
    refs = [
        {"kind": "user" if row["source_user_message_id"] else "assistant",
         "id": row["source_user_message_id"] or row["source_assistant_message_id"]}
        for row in _rows(
            settings, "SELECT * FROM daily_memory_sources WHERE revision_id=?",
            (memory["current_revision_id"],),
        )
    ]
    daily_memories.revise_memory(
        settings, str(memory["id"]), persona["id"], "测试记忆",
        FIVE_PARAGRAPHS + "\n\n补一段。", refs, "revise-u5",
        expected_revision_id=str(memory["current_revision_id"]),
    )

    view = daily_topic_updates.preview_adoption(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    (one,) = view["topics"]
    assert one["to_add"] == []
    reasons = {item["material_id"]: item["reason"] for item in one["skipped"]}
    assert "版本已被替换" in reasons[material]
    with pytest.raises(InvalidRequest):
        daily_topic_updates.adopt_pending(
            settings, persona_id=persona["id"], topic_id=str(topic["id"]),
            material_ids=[material],
        )
    assert _count(settings, "daily_topic_rounds") == 1


# ── U6 候选主题不进这个入口 ─────────────────────────────────
def test_adopt_refuses_candidate_topic(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "u6")
    _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "还没转正")
    topic = _topic(settings, persona["id"], "还没转正")
    assert topic["status"] == "candidate"

    with pytest.raises(Conflict):
        daily_topic_updates.adopt_pending(
            settings, persona_id=persona["id"], topic_id=str(topic["id"]),
        )


# ── U7 整笔回滚：成员写了、事件写不进去，也要退回去 ─────────
def test_adopt_rolls_back_everything_when_event_write_fails(
    client, settings, monkeypatch,
):
    persona, topic = _active_topic(client, settings)
    _backlog_material(client, settings, persona, topic, key="u7")
    rounds_before = _count(settings, "daily_topic_rounds")
    members_before = _count(settings, "daily_topic_round_materials")

    def boom(*args, **kwargs):
        raise RuntimeError("事件写不进去")

    monkeypatch.setattr(daily_materials, "_event", boom)
    with pytest.raises(RuntimeError):
        daily_topic_updates.adopt_pending(
            settings, persona_id=persona["id"], topic_id=str(topic["id"]),
        )

    assert _count(settings, "daily_topic_rounds") == rounds_before
    assert _count(settings, "daily_topic_round_materials") == members_before
    after = _topic(settings, persona["id"], "周末买菜")
    assert int(after["current_round_no"]) == int(topic["current_round_no"])


# ── U8 接入之后来的新材料，进的是更新轮 ─────────────────────
def test_new_material_after_adoption_joins_update_round(client, settings):
    persona, topic = _active_topic(client, settings)
    _backlog_material(client, settings, persona, topic, key="u8")
    result = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    update_round = result["round_no"]

    fresh = _new_material(client, settings, persona, topic, key="u8-b")
    rows = _rows(
        settings,
        "SELECT * FROM daily_topic_round_materials WHERE material_id=?", (fresh,),
    )
    assert len(rows) == 1
    assert int(rows[0]["round_no"]) == update_round


# ── U9 最长等待线按最早那份的原归属时间算 ───────────────────
def test_wait_line_is_max_wait_not_frequency(client, settings):
    persona, topic = _active_topic(client, settings)
    material = _backlog_material(client, settings, persona, topic, key="u9")
    _age(settings, material, timedelta(hours=-2))

    view = daily_topic_updates.preview_adoption(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    (one,) = view["topics"]
    assert one["wait_line"]["wait_hours"] == 168
    assert one["wait_line"]["satisfied"] is False
    assert 165 <= one["wait_line"]["hours_left"] <= 168

    _age(settings, material, timedelta(days=-8))
    view = daily_topic_updates.preview_adoption(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    assert view["topics"][0]["wait_line"]["satisfied"] is True


# ── U10 旧轮账本一行不改 ───────────────────────────────────
def test_adopt_leaves_closed_round_row_untouched(client, settings):
    persona, topic = _active_topic(client, settings)
    _backlog_material(client, settings, persona, topic, key="u10")
    before = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    after = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert after[0] == before[0]
    assert len(after) == len(before) + 1


# ── U11 一个主题只有一个未关闭的更新轮（索引兜底）───────────
def test_only_one_open_update_round_per_topic(client, settings):
    persona, topic = _active_topic(client, settings)
    daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
        material_ids=[],
    )  # 没有积压：什么都不做
    _backlog_material(client, settings, persona, topic, key="u11")
    first = daily_topic_updates.adopt_pending(
        settings, persona_id=persona["id"], topic_id=str(topic["id"]),
    )
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(Exception):
            conn.execute(
                "INSERT INTO daily_topic_rounds "
                "(id,persona_id,topic_id,round_no,kind,started_at,expires_at) "
                "VALUES ('round_dup',?,?,?, 'update', ?, ?)",
                (persona["id"], topic["id"], first["round_no"] + 1,
                 _iso(timedelta(0)), _iso(timedelta(days=7))),
            )
    finally:
        conn.execute("ROLLBACK")
        conn.close()


# ── U12 预览可按人格扫全部 active 主题 ──────────────────────
def test_preview_without_topic_lists_all_active(client, settings):
    persona, topic = _active_topic(client, settings)
    _backlog_material(client, settings, persona, topic, key="u12")
    view = daily_topic_updates.preview_adoption(settings, persona_id=persona["id"])
    assert view["totals"]["topics"] == 1
    assert view["totals"]["with_backlog"] == 1
    assert view["totals"]["to_add"] == 1
    assert view["update_enabled"] is False


# ── U13 新材料直接进更新轮（M-121）──────────────────────────
def test_new_material_on_active_topic_opens_update_round(client, settings):
    persona, topic = _active_topic(client, settings)
    assert _count(settings, "daily_topic_rounds") == 1      # 只有转正那一轮

    material = _new_material(client, settings, persona, topic, key="u13")
    rounds = _rows(settings, "SELECT * FROM daily_topic_rounds ORDER BY round_no")
    assert [row["kind"] for row in rounds] == ["candidate", "update"]
    update = rounds[1]
    assert update["closed_at"] is None

    rows = _rows(
        settings,
        "SELECT * FROM daily_topic_round_materials WHERE material_id=?", (material,),
    )
    assert len(rows) == 1 and int(rows[0]["round_no"]) == update["round_no"]

    after = _topic(settings, persona["id"], "周末买菜")
    assert int(after["current_round_no"]) == update["round_no"]
    # 候选轮的 14 天窗口原样不动：那是另一套口径，不跟 168 小时共用一列。
    assert after["round_expires_at"] == topic["round_expires_at"]
    assert after["round_started_at"] == topic["round_started_at"]

    events = _rows(
        settings,
        "SELECT * FROM daily_memory_events "
        "WHERE type='daily.topic.update.round_opened'",
    )
    assert len(events) == 1
    assert json.loads(events[0]["payload"])["round_no"] == update["round_no"]


def test_second_new_material_reuses_the_open_update_round(client, settings):
    persona, topic = _active_topic(client, settings)
    first = _new_material(client, settings, persona, topic, key="u14-a")
    rounds_after_first = _count(settings, "daily_topic_rounds")
    second = _new_material(client, settings, persona, topic, key="u14-b")

    assert _count(settings, "daily_topic_rounds") == rounds_after_first
    update = _rows(
        settings,
        "SELECT * FROM daily_topic_rounds WHERE kind='update' AND closed_at IS NULL",
    )
    assert len(update) == 1
    members = _rows(
        settings,
        "SELECT material_id, added_at FROM daily_topic_round_materials WHERE round_no=? "
        "ORDER BY added_at, material_id",
        (int(update[0]["round_no"]),),
    )
    assert {row["material_id"] for row in members} == {first, second}
    # 最长等待线按本轮最早的**原归属时间**算，两次登记都在同一轮里累加。
    assert update[0]["expires_at"] == _plus(members[0]["added_at"], 7)


def test_opening_the_round_rolls_back_with_the_member_row(
    client, settings, monkeypatch,
):
    """开轮与成员登记同一个事务：事件写不进去，轮与成员都不许留下。"""
    persona, topic = _active_topic(client, settings)
    rounds_before = _count(settings, "daily_topic_rounds")
    members_before = _count(settings, "daily_topic_round_materials")

    def boom(*args, **kwargs):
        raise RuntimeError("事件写不进去")

    monkeypatch.setattr(daily_materials, "_event", boom)
    with pytest.raises(RuntimeError):
        _new_material(client, settings, persona, topic, key="u15")

    assert _count(settings, "daily_topic_rounds") == rounds_before
    assert _count(settings, "daily_topic_round_materials") == members_before
    after = _topic(settings, persona["id"], "周末买菜")
    assert int(after["current_round_no"]) == int(topic["current_round_no"])
