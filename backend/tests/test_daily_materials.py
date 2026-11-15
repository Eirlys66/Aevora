"""主题材料池第一步：登记、段落编号、判定、只读查询。

全部用可控的假响应（没有一行测试真的连模型）。这一批只验机制：
段落编号稳不稳、登记幂不幂等、判定落库对不对、补判只补缺口、换版结果作不作废、
并发领取会不会双判、模型没配置/调不通时 T1 受不受影响。

**不验"归得准不准"**——那要靠真实材料看，不是单元测试能回答的。
"""

from __future__ import annotations

import json
from dataclasses import replace

from app.db import connect, tx
from app.errors import Conflict
from app.ids import new_id
from app.services import (
    daily_distillation,
    daily_materials,
    daily_memories,
    daily_topic_digests,
)

FIVE_PARAGRAPHS = (
    "今天去菜市场买了点菜，顺便问了摊主怎么挑鱼。\n"
    "\n"
    "他说看眼睛，清亮的就新鲜。\n"
    "\n"
    "\n"
    "回来的路上想了一下下周的安排，周三要交的东西还没动。\n"
    "\n"
    "晚上试着做了个汤，盐放少了。\n"
    "\n"
    "明天打算再买一条鱼试试。"
)


def _persona(client) -> dict:
    response = client.post(
        "/api/daily/personas", json={"label": "材料池测试人格", "ai_persona": "简洁"}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str) -> dict:
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


_TS = "2026-11-01T00:00:00Z"


def _seed_turns(settings, conversation_id: str, count: int) -> None:
    """直接插 turn 与两条消息。

    走 API 发消息要配聊天模型、还要处理 409，测材料池不需要那一层；
    这里只造"存在且已完成"的对话轮次，来源引用能指过去就行。外键是延迟的，
    所以 turn 可以先于消息插入（单事务内 defer_foreign_keys）。
    """
    conn = connect(settings.db_path)
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for index in range(1, count + 1):
            turn_id = f"turn_{conversation_id}_{index}"
            user_id = f"srcmsg_{conversation_id}_{index}"
            assistant_id = f"msg_{conversation_id}_{index}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,?,?,?,?,?)",
                (turn_id, conversation_id, f"seed-{index}", "digest", index,
                 user_id, assistant_id, _TS, _TS),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)",
                (user_id, conversation_id, turn_id, f"用户第 {index} 句。", _TS),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)",
                (assistant_id, conversation_id, turn_id, f"助手第 {index} 句。", _TS),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()


def _memory(client, settings, persona_id: str, body: str, key: str) -> dict:
    conversation = _conversation(client, persona_id)
    _seed_turns(settings, conversation["id"], 1)
    return daily_memories.create_memory(
        settings, persona_id, "测试记忆", body,
        [{"kind": "user", "id": f"srcmsg_{conversation['id']}_1"},
         {"kind": "assistant", "id": f"msg_{conversation['id']}_1"}],
        f"material-pool-{key}", memory_kind="batch",
    )


def _configure_judge(client, *, max_input_tokens: int | None = None) -> None:
    payload: dict = {"base_url": "https://judge.invalid/v1", "model": "judge-test", "api_key": "k"}
    if max_input_tokens is not None:
        payload["max_input_tokens"] = max_input_tokens
    response = client.put("/api/daily/model-profiles/material_judge", json=payload)
    assert response.status_code == 200, response.text


def _sent_refs(prompt: str) -> list[int]:
    """从组装好的 user 消息里读回"这一段送了哪些段号"。"""
    refs = []
    for line in prompt.splitlines():
        if line.startswith("[") and "] " in line:
            refs.append(int(line[1:line.index("]")]))
    return refs


def _revise_refs(settings, memory) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT source_user_message_id FROM daily_memory_sources WHERE memory_id=? LIMIT 1",
            (memory["id"],),
        ).fetchone()
    finally:
        conn.close()
    return [{"kind": "user", "id": str(row["source_user_message_id"])}]


def _judge(settings, persona_id: str, items, *, paragraphs_seen: list | None = None):
    """跑一次判定，返回 (结果, 模型收到的 user 内容)。"""

    def fake(profile, messages):
        if paragraphs_seen is not None:
            paragraphs_seen.append(messages[-1]["content"])
        return json.dumps({"items": items}, ensure_ascii=False)

    return daily_materials.run_judge_batch(
        settings, persona_id=persona_id, request_model=fake,
    )


def _rows(settings, sql: str, params: tuple = ()) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _material(settings, persona_id: str) -> dict:
    rows = _rows(
        settings,
        "SELECT * FROM daily_material_pool WHERE persona_id=? ORDER BY registered_at",
        (persona_id,),
    )
    assert len(rows) == 1, rows
    return rows[0]


def _insert_topic(
    settings, persona_id: str, name: str, status: str,
    expires_at: str = "2099-01-01T00:00:00Z",
) -> str:
    """直接造一个主题。第一步没有摘要，没有把候选转正的产品入口，只能这样造。"""
    topic_id = new_id("topic")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,"
                "current_round_no,round_started_at,round_expires_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'human',1,?,?,?,?)",
                (topic_id, persona_id, name, daily_materials.normalize_topic_name(name), status,
                 _TS, expires_at, _TS, _TS),
            )
    finally:
        conn.close()
    return topic_id


def _insert_digest(settings, persona_id: str, topic_id: str, body: str) -> str:
    """给主题挂一版摘要：正文按真实布局写文件，摘要头指向这一版。

    不走 ``run_synthesis`` 是因为这个文件只验机制，不验模型；而从判定那条路
    造摘要要配模型、造材料、跑判定，链条太长，失败了也不知道是谁的问题。
    """
    digest_id = new_id("digest")
    revision_id = new_id("digestrev")
    relative = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"
    sha = daily_topic_digests._write_digest_file(settings, relative, body)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,"
                "current_revision_id,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'ok',?,?)",
                (digest_id, persona_id, topic_id, revision_id, _TS, _TS),
            )
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,"
                "revision_no,title,relative_path,sha256,body_chars,state,model_role,"
                "prompt_version,created_at) "
                "VALUES (?,?,?,?,1,'测试摘要',?,?,?,'current','topic_digest','',?)",
                (revision_id, digest_id, persona_id, topic_id, relative, sha, len(body), _TS),
            )
    finally:
        conn.close()
    return revision_id


# ── 段落编号 ────────────────────────────────────────────────
def test_split_paragraphs_is_stable_and_skips_blank_runs():
    paragraphs = daily_materials.split_paragraphs(FIVE_PARAGRAPHS)
    assert len(paragraphs) == 5
    assert paragraphs[0].startswith("今天去菜市场")
    # 连续空行不产生空段；重复切分结果必须一致，否则段号语义就不成立了。
    assert daily_materials.split_paragraphs(FIVE_PARAGRAPHS) == paragraphs
    assert daily_materials.split_paragraphs("\n\n  \n\n") == []


def test_register_is_idempotent(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "reg-1")

    first = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    second = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    assert first is not None and second is not None
    assert first["id"] == second["id"]
    assert first["paragraph_count"] == 5
    assert json.loads(first["unresolved_refs"]) == [1, 2, 3, 4, 5]
    assert len(_rows(settings, "SELECT id FROM daily_material_pool")) == 1


def test_backfill_registers_published_but_unregistered_once(client, settings):
    persona = _persona(client)
    _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "backfill-1")

    # 模拟"发布后、登记前进程退出"：库里只有 T1，池里没有。
    assert _rows(settings, "SELECT id FROM daily_material_pool") == []
    assert daily_materials.backfill_pending(settings)["added"] == 1
    assert daily_materials.backfill_pending(settings)["added"] == 0
    assert len(_rows(settings, "SELECT id FROM daily_material_pool")) == 1


# ── 判定落库 ────────────────────────────────────────────────
def test_mixed_judgements_coexist(client, settings):
    """部分归属 + 部分暂缓 + 部分无需整理，三类同时存在。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "mix-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )

    topic = _rows(settings, "SELECT id FROM daily_topics")
    assert topic == []  # 还没有任何主题
    _configure_judge(client)

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "做饭", "reason": "买菜做饭"},
        {"paragraphs": [3], "judgement": "defer", "reason": "像是待办，看不出主题"},
        {"paragraphs": [4, 5], "judgement": "no_need", "reason": "一次性琐事"},
    ])
    assert result["judged"] == 1

    judgements = _rows(
        settings,
        "SELECT * FROM daily_material_judgements WHERE is_current=1 ORDER BY judgement",
    )
    # 一条挂候选主题、一条无目标 defer、一条无目标 no_need —— 无目标的两条按
    # judgement 分开存。
    assert len(judgements) == 3
    by_kind = {row["judgement"]: row for row in judgements}
    assert by_kind["propose"]["topic_id"] is not None
    assert json.loads(by_kind["propose"]["paragraph_refs"]) == [1, 2]
    assert by_kind["defer"]["topic_id"] is None
    assert json.loads(by_kind["defer"]["paragraph_refs"]) == [3]
    assert by_kind["no_need"]["topic_id"] is None
    assert json.loads(by_kind["no_need"]["paragraph_refs"]) == [4, 5]

    material = _material(settings, persona["id"])
    assert material["state"] == "judged"
    assert json.loads(material["unresolved_refs"]) == []


def test_same_paragraph_can_belong_to_two_topics(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "two-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "买菜", "reason": "买菜"},
        {"paragraphs": [1], "judgement": "propose", "topic_name": "做饭", "reason": "也提到做饭"},
        {"paragraphs": [3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1

    rows = _rows(
        settings,
        "SELECT j.topic_id, j.paragraph_refs, t.name FROM daily_material_judgements j "
        "JOIN daily_topics t ON t.id=j.topic_id WHERE j.is_current=1",
    )
    by_topic = {row["name"]: json.loads(row["paragraph_refs"]) for row in rows}
    assert len(by_topic) == 2
    # 第 1 段同时出现在两个主题的归属里，两份都保留。
    assert by_topic["买菜"] == [1, 2]
    assert by_topic["做饭"] == [1]


def test_conflicting_paragraph_rejected(client, settings):
    """同一段既归主题又"无需整理"是自相矛盾，整份拒收。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "conflict-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "propose", "topic_name": "做饭", "reason": "x"},
        {"paragraphs": [1], "judgement": "no_need", "reason": "y"},
    ])
    assert result["failed"] == 1
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    material = _material(settings, persona["id"])
    assert material["state"] == "pending"
    assert material["judge_failures"] == 1


def test_out_of_range_ref_rejected(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "range-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    result = _judge(settings, persona["id"], [
        {"paragraphs": [9], "judgement": "propose", "topic_name": "越界", "reason": "x"},
    ])
    assert result["failed"] == 1
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    assert _rows(settings, "SELECT id FROM daily_topics") == []


# ── 补判 ────────────────────────────────────────────────────
def test_topup_only_sends_missing_paragraphs_and_merges(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "topup-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    # 首次只判了 1、2 两段，3/4/5 漏判。
    seen: list[str] = []
    _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "做饭", "reason": "首次"},
    ], paragraphs_seen=seen)
    material = _material(settings, persona["id"])
    assert material["state"] == "judged"
    assert json.loads(material["unresolved_refs"]) == [3, 4, 5]
    assert material["judge_attempts"] == 1

    # 补判：只送 3、4、5，且同一主题的段落要合并进原来那条判定。
    _judge(settings, persona["id"], [
        {"paragraphs": [3], "judgement": "propose", "topic_name": "做饭", "reason": "补判"},
        {"paragraphs": [4, 5], "judgement": "no_need", "reason": "琐事"},
    ], paragraphs_seen=seen)
    prompt = seen[-1]
    assert "[1]" not in prompt and "[2]" not in prompt
    for ref in ("[3]", "[4]", "[5]"):
        assert ref in prompt

    topic_judgements = _rows(
        settings,
        "SELECT * FROM daily_material_judgements WHERE topic_id IS NOT NULL AND is_current=1",
    )
    assert len(topic_judgements) == 1
    assert json.loads(topic_judgements[0]["paragraph_refs"]) == [1, 2, 3]
    material = _material(settings, persona["id"])
    assert json.loads(material["unresolved_refs"]) == []
    # 这一轮把送出去的 3/4/5 全判到了 → 没有漏判，不消耗补判额度。
    # 额度只记"送出却没判到"，判干净了就是判干净了。
    assert material["judge_attempts"] == 1
    # 合并要留痕：事件里能查到 before/after。
    merged = _rows(
        settings,
        "SELECT payload FROM daily_memory_events WHERE type='daily.material.judgement_merged'",
    )
    assert merged and json.loads(merged[0]["payload"])["before"] == [1, 2]


def test_topup_exhausted_marks_stalled_not_fake_no_need(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "stall-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    settings = replace(settings, material_judge_topup_rounds=0)

    _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "做饭", "reason": "x"},
    ])
    material = _material(settings, persona["id"])
    assert material["state"] == "stalled"
    assert material["last_error"] == "unresolved_paragraphs"
    # 关键：漏掉的段落没有被编造成 no_need。
    assert _rows(
        settings, "SELECT id FROM daily_material_judgements WHERE judgement='no_need'"
    ) == []
    assert json.loads(material["unresolved_refs"]) == [3, 4, 5]


# ── 换版与并发 ──────────────────────────────────────────────
def test_result_dropped_when_revision_replaced_during_judge(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "rev-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    # 模型调用进行中，T1 被人工改版。落库前必须发现版本已换、结果作废。
    def fake(profile, messages):
        daily_memories.revise_memory(
            settings, memory["id"], persona["id"], "测试记忆", "改过之后的正文。",
            _revise_refs(settings, memory), "material-pool-rev-1-new", memory["revision_id"],
        )
        return json.dumps({"items": [
            {"paragraphs": [1], "judgement": "propose", "topic_name": "做饭", "reason": "旧结果"},
        ]}, ensure_ascii=False)

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    assert result["materials"][0]["status"] == "dropped"
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    assert _rows(settings, "SELECT id FROM daily_topics") == []
    material = _material(settings, persona["id"])
    assert material["last_error"] == "superseded"
    assert material["superseded_by_revision_id"] is not None


def test_replaced_material_leaves_queue_without_waiting_for_the_sweep(client, settings):
    """换版后旧材料立刻退出待判队列，**不依赖 mark_superseded 跑过**。

    修的是"只在读正文时报错拦截"的漏洞：旧材料每轮都被选进队列、占掉一个批内
    名额、读正文抛 Conflict、记一笔失败、打回 pending 等下一轮——它永远清不掉，
    还把"模型老失败"写进 judge_failures。判据必须落在查询与领取里，不能等执行
    到一半才发现。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "queue-old")
    old = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    daily_memories.revise_memory(
        settings, memory["id"], persona["id"], "测试记忆", "改版后的正文。",
        _revise_refs(settings, memory), "material-pool-queue-old-new", memory["revision_id"],
    )
    # 故意不调 mark_superseded：标记是事后扫描写的，判据不能等它。

    assert daily_materials._next_materials(settings, persona["id"], 10) == []
    assert daily_materials.queue_preview(settings, persona["id"])["items"] == []
    assert daily_materials.claim_material(settings, old["id"], "token-x") is None
    # 只剩下旧材料的人格不该被排进这一轮。
    assert persona["id"] not in daily_materials._personas_with_pending(settings)

    overview = daily_materials.pool_overview(settings, persona["id"])
    assert overview["total"] == 1
    # 旧材料不再计入"待判几份"，但要有一个数说明它是留档，不是消失。
    assert overview["by_state"] == {}
    assert overview["not_current"] == 1
    assert _rows(settings, "SELECT id FROM daily_material_pool") != []


def test_replaced_material_does_not_spend_a_model_call(client, settings):
    """被替代的旧材料连队列都进不去，模型一次都不该被调用。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "queue-call")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    daily_memories.revise_memory(
        settings, memory["id"], persona["id"], "测试记忆", "改版后的正文。",
        _revise_refs(settings, memory), "material-pool-queue-call-new", memory["revision_id"],
    )
    _configure_judge(client)
    calls: list = []

    def fake(profile, messages):
        calls.append(messages)
        return json.dumps({"items": []})

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    assert calls == []
    assert result["judged"] == 0 and result["failed"] == 0 and result["superseded"] == 0
    assert result["materials"] == []


def test_revision_replaced_during_failed_judge_counts_as_superseded_not_failure(client, settings):
    """判定期间换版、且这次调用失败：作废，不计失败、不回待判。

    旧实现里失败路径不看版本，直接 judge_failures+1 并打回 pending。于是"换版"
    被记成"模型又失败一次"，攒到三次还会 stalled 去等一个永远等不到的补判。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "fail-old")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    def fake(profile, messages):
        # 模型调用进行中换了版，然后这次调用失败。
        daily_memories.revise_memory(
            settings, memory["id"], persona["id"], "测试记忆", "改版后的正文。",
            _revise_refs(settings, memory), "material-pool-fail-old-new", memory["revision_id"],
        )
        raise RuntimeError("模型连接断了")

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    assert result["failed"] == 0
    assert result["superseded"] == 1
    assert result["materials"][0]["status"] == "dropped"
    row = _material(settings, persona["id"])
    assert row["judge_failures"] == 0
    # 收尾了，不是一直挂着 judging 等一个不会来的结果。
    assert row["state"] == "judged"
    assert row["last_error"] == "superseded"
    assert row["judge_token"] is None
    assert daily_materials._next_materials(settings, persona["id"], 10) == []
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []


def test_claim_is_exclusive(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "claim-1")
    material = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )

    first = daily_materials.claim_material(settings, material["id"], "token-a")
    second = daily_materials.claim_material(settings, material["id"], "token-b")
    assert first is not None and first["state"] == "judging"
    assert second is None


def test_late_failure_from_handed_over_worker_cannot_touch_new_owner(client, settings):
    """失去处理权的执行者，**失败也不能改状态**。

    场景：A 领取后卡住 → 租约过期 → B 接管正在判 → A 迟到的错误返回。
    旧实现按材料 id 直接改状态并清掉 judge_token，把 B 正在处理的材料打回
    pending；B 随后提交必然被拒（它已经不是持有者），这次判定白跑，而状态是
    一个已经失去资格的人改的。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "stale-1")
    material = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    assert daily_materials.claim_material(settings, material["id"], "token-a") is not None
    # 把 A 的租约改成早已过期，B 才接得上
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_material_pool SET judging_since=? WHERE id=?",
                ("2020-01-01T00:00:00Z", material["id"]),
            )
    finally:
        conn.close()
    taken = daily_materials.claim_material(settings, material["id"], "token-b")
    assert taken is not None and taken["judge_token"] == "token-b"

    # A 迟到报错：不能清掉 B 的处理权，也不该记成失败。
    daily_materials._note_failure(settings, material["id"], "A 迟到的错误", token="token-a")
    current = _material(settings, persona["id"])
    assert current["judge_token"] == "token-b"
    assert current["state"] == "judging"
    assert current["judge_failures"] == 0
    assert _rows(
        settings, "SELECT seq FROM daily_memory_events WHERE type='daily.material.judge_failed'"
    ) == []

    # 没领取就失败的那条路径（正文读不出来）同样不许动有人持有的材料。
    daily_materials._note_failure(settings, material["id"], "没领取也想记一笔")
    current = _material(settings, persona["id"])
    assert current["judge_token"] == "token-b"
    assert current["judge_failures"] == 0

    # 负责人自己失败才作数。
    daily_materials._note_failure(settings, material["id"], "B 自己的错误", token="token-b")
    current = _material(settings, persona["id"])
    assert current["judge_token"] is None
    assert current["state"] == "pending"
    assert current["judge_failures"] == 1


# ── 归属契约：落库的 assign 只对正式主题，propose 只对候选/新主题 ──
def test_assign_to_candidate_is_normalized_to_propose(client, settings):
    """assign 指向候选主题 → 落库前改写成 propose，不是整份拒收。

    真实数据里 19 条 assign 有 15 条指向候选主题（模型就爱用 assign 带 id）。
    整份拒收会让这一步直接判不动；目标本身清楚，错的只是标签，按目标状态归正。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    candidate = _insert_topic(settings, persona["id"], "做饭", "candidate")
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "assign", "topic_id": candidate, "reason": "归到候选"},
        {"paragraphs": [2], "judgement": "assign", "topic_id": active, "reason": "归到正式主题"},
        {"paragraphs": [3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    stored = {row["topic_id"]: row for row in _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE topic_id IS NOT NULL"
    )}
    assert stored[candidate]["judgement"] == "propose"  # 标签被归正
    assert stored[active]["judgement"] == "assign"
    # 库里不存在"assign 指向候选"这种行——这正是契约要对上的。
    assert _rows(
        settings,
        "SELECT j.id FROM daily_material_judgements j JOIN daily_topics t ON t.id=j.topic_id "
        "WHERE j.judgement='assign' AND t.status<>'active'",
    ) == []
    events = _rows(
        settings, "SELECT payload FROM daily_memory_events WHERE type='daily.material.judged'"
    )
    coerced = json.loads(events[0]["payload"])["coerced"]
    assert {(item["from"], item["to"]) for item in coerced} == {("assign", "propose")}


def test_propose_to_active_topic_is_normalized_to_assign(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-2")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_id": active, "reason": "x"},
        {"paragraphs": [3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    stored = _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE topic_id IS NOT NULL"
    )
    assert len(stored) == 1
    assert stored[0]["judgement"] == "assign"
    assert stored[0]["topic_id"] == active


def test_unknown_topic_id_still_rejects_the_whole_batch(client, settings):
    """归正只处理"目标存在、标签不对"；目标不存在仍然是整份拒收。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-3")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "assign", "topic_id": "topic_不存在", "reason": "编的"},
    ])
    assert result["failed"] == 1
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    material = _material(settings, persona["id"])
    assert "主题不存在" in (material["last_error"] or "")


def test_propose_name_hitting_an_active_topic_is_recorded_as_assign(client, settings):
    """名字撞上已转正的正式主题：收料时改写为 assign，不让混用进库。

    清单只给前 12 条主题，模型完全可能看不见某个正式主题、只凭名字提出来。
    名字对上之后它就是"属于正式主题"，judgement 跟着改，库里的语义才是单义的。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": " 日常 ", "reason": "名字撞上"},
        {"paragraphs": [3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    stored = _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE topic_id IS NOT NULL"
    )
    assert len(stored) == 1
    assert stored[0]["judgement"] == "assign"
    assert stored[0]["topic_id"] == active
    judged_events = _rows(
        settings, "SELECT payload FROM daily_memory_events WHERE type='daily.material.judged'"
    )
    assert json.loads(judged_events[0]["payload"])["coerced"][0]["stage"] == "resolve"


def test_defer_without_target_stays_targetless(client, settings):
    """无目标暂缓：连归到哪都不知道，topic_id 为空。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4a")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "reason": "拿不准"},
        {"paragraphs": [2, 3], "judgement": "assign", "topic_id": active, "reason": "归日常"},
        {"paragraphs": [4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    deferred = _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE judgement='defer'"
    )
    assert len(deferred) == 1
    assert deferred[0]["topic_id"] is None
    assert json.loads(deferred[0]["paragraph_refs"]) == [1]


def test_defer_with_valid_target_keeps_the_target(client, settings):
    """有目标的暂缓 = "对 A 先放一放"，目标必须留下。

    剥掉目标会把"对 A 暂缓"改写成"不知道归哪"——那是替模型改了一个它已经说清
    的判断，而且 `settled` 要按目标分别算待处理，剥了就无从计算。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4b")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_id": active, "reason": "先放一放"},
        {"paragraphs": [2, 3], "judgement": "assign", "topic_id": active, "reason": "归日常"},
        {"paragraphs": [4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    rows = _rows(
        settings,
        "SELECT * FROM daily_material_judgements WHERE topic_id=? ORDER BY judgement",
        (active,),
    )
    by_kind = {row["judgement"]: row for row in rows}
    assert set(by_kind) == {"assign", "defer"}
    assert json.loads(by_kind["defer"]["paragraph_refs"]) == [1]
    assert json.loads(by_kind["assign"]["paragraph_refs"]) == [2, 3]


def test_defer_can_target_a_candidate_too(client, settings):
    """暂缓的目标可以是候选主题：它只是"先不判给这个候选"，不是转正判断。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4c")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    candidate = _insert_topic(settings, persona["id"], "做饭", "candidate")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_id": candidate, "reason": "先放一放"},
        {"paragraphs": [2, 3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    deferred = _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE judgement='defer'"
    )
    assert deferred[0]["topic_id"] == candidate


def test_defer_with_unknown_topic_id_rejects_the_batch(client, settings):
    """非法目标明确拒收，**不静默改成无目标**。

    静默降级会把"模型给了个错目标"伪装成"模型没给目标"——后者是正常情况，
    前者是要人看的事故，混在一起就再也分不出模型是不是在瞎编 id。
    """
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4d")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_id": "topic_不存在", "reason": "x"},
        {"paragraphs": [2, 3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["failed"] == 1
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    material = _material(settings, persona["id"])
    assert "主题不存在" in (material["last_error"] or "")


def test_defer_with_foreign_persona_topic_rejects_with_a_distinct_reason(client, settings):
    """跨人格目标也要拒收，且理由和"不存在"分开——那是另一种事故。"""
    other_persona = _persona(client)
    foreign = _insert_topic(settings, other_persona["id"], "别人的主题", "active")
    me = _persona(client)
    memory = _memory(client, settings, me["id"], FIVE_PARAGRAPHS, "contract-4e")
    daily_materials.register_material(
        settings, persona_id=me["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    result = _judge(settings, me["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_id": foreign, "reason": "x"},
        {"paragraphs": [2, 3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["failed"] == 1
    material = _material(settings, me["id"])
    assert "跨人格" in (material["last_error"] or "")


def test_defer_with_name_only_resolves_against_the_shown_list(client, settings):
    """只给名字的暂缓：在本轮清单里按名字找；找不到不建主题、不降级成无目标。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4f")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    active = _insert_topic(settings, persona["id"], "日常", "active")

    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_name": " 日常 ", "reason": "先放一放"},
        {"paragraphs": [2, 3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["judged"] == 1
    deferred = _rows(
        settings, "SELECT * FROM daily_material_judgements WHERE judgement='defer'"
    )
    assert deferred[0]["topic_id"] == active

    # 名字对不上：拒收，且没有顺手建一个新候选。
    daily_materials.register_material(
        settings, persona_id=persona["id"],
        revision_id=_memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "contract-4g")["revision_id"],
    )
    result = _judge(settings, persona["id"], [
        {"paragraphs": [1], "judgement": "defer", "topic_name": "没这个主题", "reason": "x"},
        {"paragraphs": [2, 3, 4, 5], "judgement": "no_need", "reason": "琐事"},
    ])
    assert result["failed"] == 1
    names = [row["name"] for row in _rows(settings, "SELECT name FROM daily_topics")]
    assert "没这个主题" not in names


def test_duplicate_topic_name_reuses_the_same_candidate(client, settings):
    persona = _persona(client)
    first = _memory(client, settings, persona["id"], "第一份：今天去买菜了，顺便聊了聊怎么挑鱼。", "dup-1")
    second = _memory(client, settings, persona["id"], "第二份：又去买菜，摊主还记得我。", "dup-2")
    for memory in (first, second):
        daily_materials.register_material(
            settings, persona_id=persona["id"], revision_id=memory["revision_id"]
        )
    _configure_judge(client)

    for _ in range(2):
        _judge(settings, persona["id"], [
            {"paragraphs": [1], "judgement": "propose", "topic_name": " 做饭 ", "reason": "x"},
        ])
    topics = _rows(settings, "SELECT id,name,normalized_name,status FROM daily_topics")
    assert len(topics) == 1
    assert topics[0]["normalized_name"] == "做饭"
    assert topics[0]["status"] == "candidate"


# ── 模型与预算：都不能伤到 T1 ────────────────────────────────
def test_unconfigured_model_pauses_and_leaves_material_pending(client, settings):
    # model_profiles.json 不在 conftest 的清理范围内：前面用例配过的角色会残留，
    # 这里显式清空，才是在验"没配置"。
    (settings.db_path.parent / "model_profiles.json").unlink(missing_ok=True)
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "noconf-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )

    result = daily_materials.run_judge_batch(settings, persona_id=persona["id"])
    assert result["status"] == "paused"
    material = _material(settings, persona["id"])
    assert material["state"] == "pending"  # 没被判过，也没被标错
    assert material["judge_attempts"] == 0
    assert _rows(settings, "SELECT id FROM daily_material_judgements") == []
    # T1 本身不受影响。
    assert daily_memories.read_memory(settings, memory["id"])["status"] == "active"


def test_model_failure_keeps_t1_and_material_retryable(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "fail-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)

    def boom(_profile, _messages):
        raise RuntimeError("模型挂了")

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=boom,
    )
    assert result["failed"] == 1
    material = _material(settings, persona["id"])
    assert material["state"] == "pending"  # 还能重试
    assert material["judge_failures"] == 1
    assert material["judge_attempts"] == 0
    assert daily_memories.read_memory(settings, memory["id"])["status"] == "active"


def test_request_is_measured_after_assembly_not_by_body_chars(client, settings):
    """容量核账按**组装后的请求**算：正文单独看没超，加上提示词就超了。

    这是回归用例。旧实现只累加段落正文字数（1606 字），模型容量配成 2000 时
    判定"没超"照样发出去，实际请求 2300 字——超了。

    现在两件事同时成立：
    * 核账按组装结果算，超了就不发那一段（不截断、不硬发）；
    * 装不下的那一段**不拖累同批的其他段**——第二段照送，第一段挂 blocked。
      早先从头往下砍、砍到空就整份报"装不下"，会让一段长文把整份材料卡死。
    """
    persona = _persona(client)
    body = "长" * 1600 + "\n\n" + "短的一段。"
    memory = _memory(client, settings, persona["id"], body, "cap-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    # max_input_tokens=5280 → 容量 4000-2000(JUDGE_OUTPUT_RESERVE_CHARS)=2000
    _configure_judge(client, max_input_tokens=5280)
    calls: list[list[int]] = []
    sizes: list[int] = []

    def fake(_profile, messages):
        prompt = messages[-1]["content"]
        calls.append(_sent_refs(prompt))
        sizes.append(sum(len(message["content"]) for message in messages))
        return json.dumps({"items": [
            {"paragraphs": _sent_refs(prompt), "judgement": "no_need", "reason": "琐事"},
        ]}, ensure_ascii=False)

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    assert result["capacity_chars"] == 2000
    # 正文 1606 < 2000，但组装后 2300 > 2000：那一段绝不发出去。
    assert calls == [[2]]
    assert sizes[0] <= 2000
    material = _material(settings, persona["id"])
    assert material["judge_failures"] == 0  # 容量不足不是模型失败
    assert json.loads(material["blocked_refs"]) == [1]
    assert json.loads(material["unresolved_refs"]) == [1]
    assert material["state"] != "stalled"  # 装不下不锁死，调大容量就继续

    # 再跑一轮：第 1 段依然装不下 → 不发、不记失败、状态不动，只留原因。
    before = _material(settings, persona["id"])
    again = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    assert again["skipped_over_budget"] == 1
    assert len(calls) == 1  # 没有多调一次模型
    after = _material(settings, persona["id"])
    assert after["judge_failures"] == before["judge_failures"]
    assert after["state"] == before["state"]
    assert json.loads(after["blocked_refs"]) == [1]
    assert "装不下" in (after["last_error"] or "")
    assert "2000" in (after["last_error"] or "")


def test_chunking_sends_whole_paragraphs_and_keeps_the_rest_unresolved(client, settings):
    """超出单次上限时按**整段**分批，不截断任何一段；没送到的留在 unresolved。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS * 20, "chunk-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client, max_input_tokens=5280)  # 容量 2000
    sizes: list[int] = []
    rounds: list[list[int]] = []

    def fake(_profile, messages):
        prompt = messages[-1]["content"]
        sizes.append(sum(len(message["content"]) for message in messages))
        refs = _sent_refs(prompt)
        rounds.append(refs)
        # 逐段断言：送出来的每一段都是完整原文，没有半截。
        for ref in refs:
            assert f"[{ref}] " in prompt
        return json.dumps({"items": [
            {"paragraphs": refs, "judgement": "no_need", "reason": "琐事"},
        ]}, ensure_ascii=False)

    daily_materials.run_judge_batch(settings, persona_id=persona["id"], request_model=fake)
    material = _material(settings, persona["id"])
    total = int(material["paragraph_count"])
    assert sizes[0] <= 2000  # 一次都没超容量
    assert rounds[0] == list(range(1, len(rounds[0]) + 1))  # 从第一段连续取
    assert len(rounds[0]) < total  # 没一口气送完
    assert json.loads(material["unresolved_refs"]) == list(range(len(rounds[0]) + 1, total + 1))
    assert material["state"] == "judged"

    # 下一轮只送漏掉的，两轮拼起来正好覆盖全部段落、且没有重复。
    daily_materials.run_judge_batch(settings, persona_id=persona["id"], request_model=fake)
    material = _material(settings, persona["id"])
    assert json.loads(material["unresolved_refs"]) == []
    assert sorted(rounds[0] + rounds[1]) == list(range(1, total + 1))
    assert sizes[1] <= 2000


def test_four_normal_batches_finish_without_consuming_topup_quota(client, settings, monkeypatch):
    """一份要四批才送完的材料，每批都判得干干净净 → **不该 stalled**。

    这是"正常分批"和"模型漏判"必须分开记账的直接后果：早先每提交一批就
    ``judge_attempts+1``，四批走完必然超过"首次一次+补判两次"，第三批就
    ``stalled``——明明每一批模型都判得完整，却被记成连续失手。
    """
    persona = _persona(client)
    body = "\n\n".join(f"第{i}段：今天的流水账，写满一句能让它像一段的样子。" for i in range(1, 9))
    memory = _memory(client, settings, persona["id"], body, "batch-4")
    material = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    paragraphs, _title = daily_materials._load_paragraphs(
        settings, persona["id"], memory["revision_id"]
    )
    assert len(paragraphs) == 8

    def cap_for(refs: list[int]) -> int:
        return daily_materials._assembled_chars(
            daily_materials._assemble(material, paragraphs, refs, [])
        )

    cap = cap_for([1, 2])
    # 只装得下两段：装三段就超，保证每批恰好两段、总共四批。
    assert cap_for([1, 2, 3]) > cap
    monkeypatch.setattr(daily_materials, "_input_capacity", lambda _profile: cap)
    settings = replace(settings, material_judge_batch_chars=10_000)

    rounds: list[list[int]] = []

    def fake(_profile, messages):
        refs = _sent_refs(messages[-1]["content"])
        rounds.append(refs)
        return json.dumps({"items": [
            {"paragraphs": refs, "judgement": "no_need", "reason": "琐事"},
        ]}, ensure_ascii=False)

    for index in range(4):
        daily_materials.run_judge_batch(
            settings, persona_id=persona["id"], request_model=fake,
        )
        current = _material(settings, persona["id"])
        assert current["state"] != "stalled", f"第 {index + 1} 批就被记成漏判耗尽了"
        # 正常分批不消耗补判额度。
        assert int(current["judge_attempts"]) == 0

    assert [len(item) for item in rounds] == [2, 2, 2, 2]
    assert sorted(sum(rounds, [])) == list(range(1, 9))
    final = _material(settings, persona["id"])
    assert final["state"] == "judged"
    assert json.loads(final["unresolved_refs"]) == []
    assert json.loads(final["blocked_refs"]) == []


def test_paragraph_too_big_alone_is_marked_blocked_not_faked(client, settings):
    """单段始终装不下：别的段照判，这一段挂 blocked，不 stalled、不伪造完成。

    早先的写法从头往下砍，砍到空就整份报"装不下"——第一段特别长、后面都很短
    时，一段坏的全部陪葬，明明能判的段落也跟着停在 pending。
    """
    persona = _persona(client)
    huge = "这一整段特别长，长到单独送出去都超容量。" * 200
    body = "\n\n".join([
        "第一段很短。",
        huge,
        "第三段也很短。",
        "第四段同样很短。",
    ])
    memory = _memory(client, settings, persona["id"], body, "blocked-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client, max_input_tokens=5280)  # 单次上限 2000
    rounds: list[list[int]] = []

    def fake(_profile, messages):
        refs = _sent_refs(messages[-1]["content"])
        rounds.append(refs)
        return json.dumps({"items": [
            {"paragraphs": refs, "judgement": "no_need", "reason": "琐事"},
        ]}, ensure_ascii=False)

    for _ in range(3):
        daily_materials.run_judge_batch(
            settings, persona_id=persona["id"], request_model=fake,
        )

    # 第 2 段一次都没被送出去——装不下就是装不下，不截断冒充完整输入。
    assert all(2 not in item for item in rounds)
    material = _material(settings, persona["id"])
    assert material["state"] != "stalled"
    assert json.loads(material["blocked_refs"]) == [2]
    assert json.loads(material["unresolved_refs"]) == [2]
    # 其余段落全部判到，没有因为一段装不下就一起卡住。
    judged = _rows(
        settings, "SELECT paragraph_refs FROM daily_material_judgements WHERE is_current=1"
    )
    covered = sorted({ref for row in judged for ref in json.loads(row["paragraph_refs"])})
    assert covered == [1, 3, 4]
    assert "输入装不下" in (material["last_error"] or "")


def test_batch_budget_is_a_hard_cap_for_one_request_too(client, settings):
    """批预算比容量还小时，单次请求也不能破它（否则"批预算"形同虚设）。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS * 20, "budget-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    settings = replace(settings, material_judge_batch_chars=500)
    calls: list[str] = []

    def fake(_profile, messages):
        calls.append(messages[-1]["content"])
        return json.dumps({"items": []})

    result = daily_materials.run_judge_batch(
        settings, persona_id=persona["id"], request_model=fake,
    )
    # 500 字连系统提示词都装不下（提示词本身约 1.2k 字），所以一份都没送。
    assert result["skipped_over_budget"] == 1
    assert calls == []  # 绝不截断正文冒充完整输入
    material = _material(settings, persona["id"])
    assert material["state"] == "pending"
    assert "装不下" in (material["last_error"] or "")


def test_register_failure_does_not_break_distillation(client, settings, monkeypatch):
    """登记炸了，蒸馏照样成功、T1 照样可见。"""
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])
    client.put(
        "/api/daily/model-profiles/memory_processing",
        json={"base_url": "https://mp.invalid/v1", "model": "mp-test", "api_key": "k"},
    )
    # 保留 40 条、触发线为 150 条待蒸：192 条消息有 152 条可蒸。
    _seed_turns(settings, conversation["id"], 192)

    def explode(*_args, **_kwargs):
        raise RuntimeError("登记故障")

    monkeypatch.setattr(daily_materials, "register_material", explode)

    def fake_model(_profile, messages):
        return {"content": json.dumps({"title": "一批", "content": "正文若干。"},
                                      ensure_ascii=False), "tool_calls": []}

    outcome = daily_distillation.run_distillation(
        settings, conversation["id"], request_model=fake_model,
    )
    assert outcome["status"] == "succeeded"
    memories = _rows(settings, "SELECT id,status FROM daily_memories WHERE memory_kind='batch'")
    assert len(memories) == 1 and memories[0]["status"] == "active"
    # 池里没有登记成功，但这是可补的：补漏扫描会发现它。
    settings_rows = _rows(settings, "SELECT id FROM daily_material_pool")
    assert settings_rows == []


# ── 只读面板接口 ────────────────────────────────────────────
def test_panel_endpoints_report_what_is_in_the_pool(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "panel-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "做饭", "reason": "买菜做饭"},
        {"paragraphs": [3], "judgement": "defer", "reason": "看不出"},
        {"paragraphs": [4, 5], "judgement": "no_need", "reason": "琐事"},
    ])

    overview = client.get(f"/api/daily/personas/{persona['id']}/material-pool")
    assert overview.status_code == 200, overview.text
    body = overview.json()
    assert body["total"] == 1
    assert body["by_state"] == {"judged": 1}
    assert body["topics"] == {"candidate": 1}
    assert body["judge"]["configured"] is True

    listing = client.get(f"/api/daily/personas/{persona['id']}/material-pool/judgements")
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert len(items) == 3
    assigned = [item for item in items if item["topic_name"] == "做饭"][0]
    assert assigned["paragraph_refs"] == [1, 2]
    assert assigned["excerpts"][0]["text"].startswith("今天去菜市场")
    assert assigned["reason"] == "买菜做饭"

    queue = client.get(f"/api/daily/personas/{persona['id']}/material-pool/queue")
    assert queue.status_code == 200
    assert queue.json()["total"] == 0


def test_manual_judgement_change_keeps_history(client, settings):
    """结论变了要走新的 decision_no，旧判定行不删。"""
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "hist-1")
    material = daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            daily_materials._upsert_judgement(
                conn, persona_id=persona["id"], material_id=material["id"], topic_id=None,
                judgement="defer", paragraphs=[1, 2], reason="第一次拿不准",
                memory_id=memory["id"], revision_id=memory["revision_id"],
                stamp="2026-11-01T00:00:00Z", settings=settings,
            )
            daily_materials._upsert_judgement(
                conn, persona_id=persona["id"], material_id=material["id"], topic_id=None,
                judgement="no_need", paragraphs=[1, 2], reason="再看确实无需保留",
                memory_id=memory["id"], revision_id=memory["revision_id"],
                stamp="2026-11-01T00:10:00Z", settings=settings,
            )
    finally:
        conn.close()

    rows = _rows(settings, "SELECT judgement,is_current FROM daily_material_judgements")
    # 两类无目标结论各自独立，互不覆盖。
    assert {row["judgement"] for row in rows} == {"defer", "no_need"}
    assert all(row["is_current"] == 1 for row in rows)


def test_superseded_material_marked_but_history_kept(client, settings):
    persona = _persona(client)
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "sup-1")
    daily_materials.register_material(
        settings, persona_id=persona["id"], revision_id=memory["revision_id"]
    )
    _configure_judge(client)
    _judge(settings, persona["id"], [
        {"paragraphs": [1, 2], "judgement": "propose", "topic_name": "做饭", "reason": "x"},
        {"paragraphs": [3, 4, 5], "judgement": "no_need", "reason": "y"},
    ])

    revised = daily_memories.revise_memory(
        settings, memory["id"], persona["id"], "测试记忆", "改版后的正文。",
        _revise_refs(settings, memory), "material-pool-sup-1-new", memory["revision_id"],
    )
    assert daily_materials.mark_superseded(settings) == 1
    old = _rows(settings, "SELECT * FROM daily_material_pool WHERE revision_id=?",
                (memory["revision_id"],))
    assert old[0]["superseded_by_revision_id"] == revised["revision_id"]
    # 旧判定一条都没少。
    assert len(_rows(settings, "SELECT id FROM daily_material_judgements")) == 2


# ── 参考清单：过期候选不进 ──────────────────────────────────
def test_expired_candidate_not_offered_to_judge(client, settings):
    """过期候选不能出现在判定清单里。

    过期候选领不到（``claim_candidate`` 认 ``round_expires_at > now`` 是硬条件），
    也退不出（本轮已达标时 ``expire_candidates`` 只标 blocked，从不 ``_release``）。
    模型一旦把新段落 propose 给它，材料就沉进一个既建不出摘要、也退不出来的池子。
    所以这个名字不该被递给模型看见。
    """
    persona = _persona(client)
    live = _insert_topic(settings, persona["id"], "服务器日志", "candidate")
    dead = _insert_topic(
        settings, persona["id"], "服务器日志清理", "candidate",
        expires_at="2026-01-01T00:00:00Z",
    )
    formal = _insert_topic(
        settings, persona["id"], "租房搬家", "active",
        expires_at="2026-01-01T00:00:00Z",
    )

    conn = connect(settings.db_path)
    try:
        related = daily_materials.relevant_topics(
            conn, persona["id"], ["服务器日志又满了，logrotate 一直没装。"],
            now="2026-11-15T00:00:00Z",
        )
    finally:
        conn.close()

    ids = [item["id"] for item in related]
    assert live in ids                      # 未过期候选：照常给
    assert dead not in ids                  # 过期候选：拿掉
    # 正式主题的 round_expires_at 是候选轮的遗留值，转正之后通常早就过去了。
    # 只拿时间过滤会把 active 一起扫掉，所以这一条必须钉住。
    assert formal in ids


# ── 参考清单：带上摘要首尾节选 ──────────────────────────────
def test_topic_excerpt_keeps_short_body_whole():
    """不超过 400 字就整段给——半截摘要比没有更误导。"""
    body = "短摘要内容" * 60   # 300 字
    assert len(body) == 300
    assert daily_materials._topic_excerpt(body) == body


def test_topic_excerpt_trims_long_body_to_head_and_tail():
    """超过 400 字：开头 200 + 结尾 200，中间明确标省略。"""
    head, middle, tail = "开" * 200, "中" * 300, "尾" * 200
    excerpt = daily_materials._topic_excerpt(head + middle + tail)
    assert excerpt.startswith(head)
    assert excerpt.endswith(tail)
    assert "中" not in excerpt          # 中间整段被掐掉，不是随机抽一段
    assert "……" in excerpt              # 省略必须有信号，不能让模型当全文
    assert len(excerpt) == 200 + len("\n……\n") + 200


def test_topic_excerpt_of_empty_body_is_empty():
    assert daily_materials._topic_excerpt("") == ""
    assert daily_materials._topic_excerpt("   \n\n  ") == ""


def test_topic_list_carries_digest_excerpt(client, settings):
    """正式主题的摘要正文要从文件读出来，接在名字后面给模型看。"""
    persona = _persona(client)
    topic = _insert_topic(settings, persona["id"], "租房搬家", "active")
    body = "搬家前整理了三箱书。\n" + ("中" * 400) + "\n最后把钥匙还给了房东。"
    _insert_digest(settings, persona["id"], topic, body)

    conn = connect(settings.db_path)
    try:
        related = daily_materials.relevant_topics(
            conn, persona["id"], ["周末搬家，东西太多"], now="2026-11-15T00:00:00Z",
        )
    finally:
        conn.close()

    assert related[0]["id"] == topic
    assert related[0]["digest_path"].endswith(".md")

    enriched = daily_materials._attach_topic_excerpts(settings, related)
    excerpt = enriched[0]["excerpt"]
    assert excerpt.startswith("搬家前整理了三箱书。")
    assert excerpt.endswith("最后把钥匙还给了房东。")
    assert "……" in excerpt


def test_candidate_without_digest_shows_placeholder(client, settings):
    """候选没有摘要，清单要明说"暂无"，而不是留一行空白让模型猜。"""
    payload = daily_materials._build_user_payload(
        {"id": "material_1"}, ["第一段", "第二段"], [1],
        [
            {"id": "topic_a", "name": "租房搬家", "status": "active", "excerpt": "搬家正文"},
            {"id": "topic_b", "name": "猫咪夜闹", "status": "candidate"},
        ],
    )
    assert "已有主题清单（id | 名称 | 状态 + 摘要节选）" in payload
    assert "    搬家正文" in payload
    assert "    暂无摘要" in payload
    # 节选必须挂在各自的主题名下面：模型照着顺序读，串行就会归错地方。
    assert payload.index("topic_a") < payload.index("搬家正文") < payload.index("topic_b")


def test_unreadable_digest_file_degrades_to_name_only(client, settings, caplog):
    """正文文件读不出来时只降级，绝不让整批判定失败；但必须留一行 warning。"""
    topic = {
        "id": "topic_missing", "name": "旧主题", "status": "active",
        "digest_path": "personas/nobody/topic-digests/topic_missing/revisions/none.md",
        "digest_sha256": "0" * 64,
    }
    with caplog.at_level("WARNING"):
        enriched = daily_materials._attach_topic_excerpts(settings, [topic])
    assert enriched[0]["excerpt"] == ""
    assert "摘要正文读不出来" in caplog.text
