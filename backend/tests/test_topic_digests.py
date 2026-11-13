"""主题摘要第二步：新候选综合与候选到期。

全部用可控响应与可控时钟：没有一行测试真的连模型，也没有一行真的等 14 天。
这一批只验机制——恰好一份、去重、隔离、恢复、不覆盖、不回流。

**不验"摘要写得好不好"**——那要真材料真模型看，不是单元测试能回答的。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from app.db import connect
from app.ids import new_id
from app.services import daily_materials, daily_memories, daily_topic_digests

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

THREE_PARAGRAPHS = "买了鱼。\n\n摊主说看眼睛。\n\n明天再试一次。"
_TS = "2026-11-01T00:00:00Z"


# ── 造数据 ──────────────────────────────────────────────────
def _persona(client) -> dict:
    response = client.post(
        "/api/daily/personas", json={"label": "摘要测试人格", "ai_persona": "简洁"}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str) -> dict:
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _seed_turns(settings, conversation_id: str, count: int) -> None:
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
        f"digest-{key}", memory_kind="batch",
    )


def _configure(client, role: str, *, max_input_tokens: int | None = None) -> None:
    payload: dict = {"base_url": "https://models.invalid/v1", "model": f"{role}-test",
                     "api_key": "k"}
    if max_input_tokens is not None:
        payload["max_input_tokens"] = max_input_tokens
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
    assert response.status_code == 200, response.text


def _register(settings, persona_id: str, memory: dict) -> dict:
    material = daily_materials.register_material(
        settings, persona_id=persona_id, revision_id=memory["revision_id"],
    )
    assert material is not None
    return material


def _judge(settings, persona_id: str, items) -> dict:
    def fake(profile, messages):
        return json.dumps({"items": items}, ensure_ascii=False)

    return daily_materials.run_judge_batch(settings, persona_id=persona_id, request_model=fake)


def _judge_all(settings, persona_id: str, name: str) -> dict:
    """判"这一段归这个主题"，且覆盖**本次送判的全部段落**。

    覆盖全段很重要：留几段没判会变成待补判，下一次 `_judge` 会去补它，
    而假响应是固定的——补判必然对不上段号，反而测成了"模型输出不可用"。
    """

    def fake(profile, messages):
        prompt = messages[-1]["content"]
        refs = sorted({
            int(line[1:line.index("] ")]) for line in prompt.splitlines()
            if line.startswith("[") and "] " in line
        })
        return json.dumps({"items": [{"judgement": "propose", "topic_name": name,
                                      "paragraphs": refs, "reason": "测试归属"}]},
                          ensure_ascii=False)

    return daily_materials.run_judge_batch(settings, persona_id=persona_id, request_model=fake)


def _propose(name: str, paragraphs: list[int]) -> dict:
    return {"judgement": "propose", "topic_name": name,
            "paragraphs": paragraphs, "reason": "测试归属"}


def _rows(settings, sql: str, params: tuple = ()) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _topic(settings, persona_id: str, name: str | None = None) -> dict:
    sql = "SELECT * FROM daily_topics WHERE persona_id=?"
    params: tuple = (persona_id,)
    if name is not None:
        sql += " AND name=?"
        params = (persona_id, name)
    rows = _rows(settings, sql, params)
    assert len(rows) == 1, rows
    return rows[0]


def _later(days: float) -> str:
    """可控时钟：把"现在"推到未来。用真实 now + timedelta，只影响传进去的 now。"""
    moment = datetime.now(timezone.utc) + timedelta(days=days)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _minutes(count: float) -> str:
    """可控时钟：分钟级推进（租约 300 秒，用天数会一步跨过租约）。"""
    moment = datetime.now(timezone.utc) + timedelta(minutes=count)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _create_reply(cited: list[dict], body: str = "这份摘要只依据材料写成。",
                  title: str = "周末买菜") -> str:
    return json.dumps({
        "decision": "CREATE", "title": title, "body": body,
        "cited": cited, "reason": "材料足够",
    }, ensure_ascii=False)


def _calls() -> dict:
    return {"count": 0}


def _counter_reply(store: dict, reply: str):
    def fake(profile, messages):
        store["count"] += 1
        store["prompt"] = messages[-1]["content"]
        if isinstance(reply, Exception):
            raise reply
        return reply
    return fake


# ── D1 恰好一份、转正、可追溯 ────────────────────────────────
def test_create_publishes_exactly_one_digest_and_promotes(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    first = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d1-1")
    second = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "d1-2")
    m1 = _register(settings, persona["id"], first)
    m2 = _register(settings, persona["id"], second)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])

    topic = _topic(settings, persona["id"], "周末买菜")
    assert _rows(settings, "SELECT * FROM daily_topic_round_materials") != []

    store = _calls()
    reply = _create_reply([
        {"material_id": m1["id"], "paragraphs": [1, 2]},
        {"material_id": m2["id"], "paragraphs": [1]},
    ])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store, reply),
        now=_later(0),
    )
    assert out["status"] == "published", out
    assert out["sources"] == 2

    digests = _rows(settings, "SELECT * FROM daily_topic_digests")
    revisions = _rows(settings, "SELECT * FROM daily_topic_digest_revisions")
    sources = _rows(settings, "SELECT * FROM daily_topic_digest_sources")
    dispositions = _rows(settings, "SELECT * FROM daily_material_dispositions")
    assert len(digests) == 1 and len(revisions) == 1 and len(sources) == 2
    assert revisions[0]["revision_no"] == 1 and revisions[0]["state"] == "current"
    assert len(dispositions) == 2
    assert {row["outcome"] for row in dispositions} == {"synthesized"}

    after = _topic(settings, persona["id"])
    assert after["status"] == "active" and after["promoted_at"] is not None
    assert digests[0]["current_revision_id"] == revisions[0]["id"]

    # 来源可追溯：material_revision_id → daily_memory_sources → T0 消息。
    linked = _rows(
        settings,
        "SELECT s.material_id, COUNT(*) AS n FROM daily_topic_digest_sources s"
        " JOIN daily_memory_sources ms ON ms.revision_id = s.material_revision_id"
        " GROUP BY s.material_id",
    )
    assert len(linked) == 2 and all(row["n"] >= 1 for row in linked)
    for row in sources:
        assert json.loads(row["cited_paragraphs"])
        assert row["material_revision_id"] in {first["revision_id"], second["revision_id"]}

    # 路径带 revision_id，不是固定的 000001.md。
    assert revisions[0]["id"] in revisions[0]["relative_path"]
    assert revisions[0]["relative_path"].endswith(f"{revisions[0]['id']}.md")

    # 再扫不会再产第二份（已 active，不再是候选）。这里也传假响应：万一
    # 过滤松了，用例必须靠计数炸出来，而不是靠真去连一个不存在的地址。
    again = daily_topic_digests.run_digest_round(
        settings, request_model=_counter_reply(store, reply), now=_later(0.1),
    )
    assert again["published"] == 0 and again["declined"] == 0
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1
    assert store["count"] == 1


# ── D2 DECLINE 后无新材料不重问 ──────────────────────────────
def test_decline_is_not_reasked_without_new_material(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d2-1")
    _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "d2-2")
    _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "周末买菜")

    store = _calls()
    decline = json.dumps({"decision": "DECLINE", "reason": "还太碎，等更多材料"}, ensure_ascii=False)
    fake = _counter_reply(store, decline)
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=fake, now=_later(0),
    )
    assert out["status"] == "declined", out
    topic = _topic(settings, persona["id"])
    assert topic["decline_count"] == 1 and topic["status"] == "candidate"
    # DECLINE 不释放材料、不写处理结果。
    assert _rows(settings, "SELECT * FROM daily_material_dispositions") == []

    # 同一份输入：再扫三次都不再问（含"时间过去三天"——冷却时间不触发）。
    for offset in (0.1, 0.2, 3.0):
        daily_topic_digests.run_digest_round(
            settings, request_model=fake, now=_later(offset),
        )
    assert store["count"] == 1

    # 新增材料后才会再问。
    third = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "d2-3")
    _register(settings, persona["id"], third)
    _judge_all(settings, persona["id"], "周末买菜")
    daily_topic_digests.run_digest_round(settings, request_model=fake, now=_later(3.5))
    assert store["count"] == 2


# ── D3 到期释放不删 T1 ─────────────────────────────────────
def test_expiry_releases_without_deleting_memory(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d3-1")
    _register(settings, persona["id"], memory)
    # 单份 2 段：不达标（阈值 3 段），到期直接释放。
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2])])

    # 到达期之前：不释放。
    daily_topic_digests.expire_candidates(settings, now=_later(13))
    assert _topic(settings, persona["id"])["status"] == "candidate"

    result = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert result["released"], result
    topic = _topic(settings, persona["id"])
    assert topic["status"] == "archived" and topic["rejected_at"] is None
    dispositions = _rows(settings, "SELECT * FROM daily_material_dispositions")
    assert [row["outcome"] for row in dispositions] == ["released_expired"]

    # T1、正文文件、判定、轮次成员都还在。
    assert _rows(settings, "SELECT * FROM daily_memories WHERE id=?", (memory["id"],))
    assert _rows(settings, "SELECT * FROM daily_material_pool WHERE memory_id=?",
                 (memory["id"],))
    assert _rows(settings, "SELECT * FROM daily_material_judgements WHERE topic_id=?",
                 (topic["id"],))
    assert _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE topic_id=?",
                 (topic["id"],))


# ── D4 同一材料 A/B 分别处理 ────────────────────────────────
def test_same_material_serves_two_candidates_independently(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d4-1")
    _register(settings, persona["id"], memory)
    # 一段同时归两个候选（判定允许一段归两个主题）。
    _judge(settings, persona["id"], [
        _propose("主题A", [1, 2, 3]),
        _propose("主题B", [4, 5]),
    ])
    topic_a = _topic(settings, persona["id"], "主题A")
    topic_b = _topic(settings, persona["id"], "主题B")

    store = _calls()
    reply = _create_reply([{"material_id": _material_id(settings, memory), "paragraphs": [1, 2, 3]}],
                          title="主题A摘要")
    out = daily_topic_digests.run_synthesis(
        settings, topic_id=topic_a["id"], request_model=_counter_reply(store, reply),
        now=_later(0),
    )
    assert out["status"] == "published", out
    assert _topic(settings, persona["id"], "主题A")["status"] == "active"
    # A 转正后，B 仍是候选、仍有待处理材料。
    assert _topic(settings, persona["id"], "主题B")["status"] == "candidate"

    # B 只有 2 段 → 不达标，到期释放；A 的摘要与来源不受影响。
    result = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert topic_b["id"] in result["released"]
    assert topic_a["id"] not in result["released"]
    assert _topic(settings, persona["id"], "主题A")["status"] == "active"
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_sources")) == 1
    outcomes = {row["topic_id"]: row["outcome"] for row in
                _rows(settings, "SELECT * FROM daily_material_dispositions")}
    assert outcomes[topic_a["id"]] == "synthesized"
    assert outcomes[topic_b["id"]] == "released_expired"


def _material_id(settings, memory: dict) -> str:
    rows = _rows(settings, "SELECT id FROM daily_material_pool WHERE memory_id=?",
                 (memory["id"],))
    assert len(rows) == 1
    return str(rows[0]["id"])


# ── D5 失败恢复、重复执行不重复发布 ─────────────────────────
def test_failure_then_retry_publishes_once(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d5-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)

    store = _calls()
    broken = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=_counter_reply(store, RuntimeError("连接被重置")), now=_later(0),
    )
    assert broken["status"] == "failed", broken
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    assert _topic(settings, persona["id"])["decline_count"] == 0
    # 材料没被释放，仍在待处理里。
    assert _rows(settings, "SELECT * FROM daily_material_dispositions") == []

    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    retry = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store, reply),
        now=_later(0.2),
    )
    assert retry["status"] == "published", retry
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1

    # 重复执行发布：不会建第二份。
    again = daily_topic_digests.publish_artifact(settings, retry["run_id"], now=_later(0.3))
    assert again["status"] == "already_published", again
    assert len(_rows(settings, "SELECT * FROM daily_topic_digest_revisions")) == 1

    # 并发领取：第二次拿到 None（部分唯一索引挡住），不是"两个人同时判"。
    second_claim = daily_topic_digests.claim_candidate(
        settings, persona_id=persona["id"], now=_later(0.4),
    )
    assert second_claim is None


def test_three_failures_block_instead_of_releasing(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d5b-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])

    store = _calls()
    fake = _counter_reply(store, RuntimeError("模型一直不通"))
    # 分钟级推进：间隔重试是 60s×失败次数（0 → +1 → +3 分钟），用天数会一步
    # 跨过 300 秒租约，测的就不是"间隔"了。
    for offset in (0, 1, 3):
        daily_topic_digests.run_synthesis(
            settings, persona_id=persona["id"], request_model=fake, now=_minutes(offset),
        )
    assert store["count"] == 3
    topic = _topic(settings, persona["id"])
    assert topic["synthesis_blocked_at"] is not None

    # 已 blocked 不再自动重试。
    daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=fake, now=_minutes(4),
    )
    assert store["count"] == 3

    # 内部恢复：清标记后可再试，且不消耗已有额度（这里是新的一次尝试）。
    assert daily_topic_digests.resume_blocked(
        settings, topic["id"], now=_minutes(10))["status"] == "resumed"
    daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=fake, now=_minutes(12),
    )
    assert store["count"] == 4
    # 恢复前的三次失败不追认到恢复之后：只算恢复后这一次，还没到上限。
    assert _topic(settings, persona["id"])["synthesis_blocked_at"] is None

    # 到期扫描不释放它：失败 ≠ 不值得建主题。
    result = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert topic["id"] in result["blocked"]
    after = _topic(settings, persona["id"])
    assert after["status"] == "candidate" and after["synthesis_blocked_at"] is not None
    assert after["rejected_at"] is None
    assert _rows(settings, "SELECT * FROM daily_material_dispositions") == []
    # T1 与判定都还在。
    assert _rows(settings, "SELECT * FROM daily_memories WHERE id=?", (memory["id"],))
    assert _rows(settings, "SELECT * FROM daily_material_judgements WHERE topic_id=?",
                 (topic["id"],))


# ── D6a 换版：不发布 ───────────────────────────────────────
def test_revision_replaced_before_publish_is_not_published(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d6a-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)

    def fake(profile, messages):
        # 模型调用期间旧 revision 退出 current（换版的判定效果）。
        conn = connect(settings.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE daily_memory_revisions SET state='superseded' WHERE id=?",
                         (memory["revision_id"],))
            conn.execute("COMMIT")
        finally:
            conn.close()
        return _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])

    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=fake, now=_later(0),
    )
    assert out["status"] == "aborted", out
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    assert _topic(settings, persona["id"])["status"] == "candidate"


# ── D6b 判定变化：不发布 ───────────────────────────────────
def test_judgement_changed_before_publish_is_not_published(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d6b-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)
    topic = _topic(settings, persona["id"])

    def fake(profile, messages):
        # 调用期间改判：当前判定换掉（旧的 is_current=0，新增一条 defer）。
        conn = connect(settings.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE daily_material_judgements SET is_current=0 WHERE material_id=? AND topic_id=?",
                (material, topic["id"]),
            )
            conn.execute(
                "INSERT INTO daily_material_judgements "
                "(id,persona_id,material_id,topic_id,decision_no,is_current,judgement,"
                "paragraph_refs,decided_by,reason,judge_run_id,created_at,last_checked_at) "
                "VALUES (?,?,?,?,2,1,'defer','[1,2,3]','model','改判暂缓',NULL,?,?)",
                (new_id("judgement"), persona["id"], material, topic["id"], _TS, _TS),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
        return _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])

    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=fake, now=_later(0),
    )
    assert out["status"] == "aborted" and out["reason"] == "input_changed", out
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []


# ── D6c 到期：拒绝发布，且不被当成"材料不足"释放 ───────────
def test_expired_before_publish_keeps_artifact_pending(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d6c-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)
    topic = _topic(settings, persona["id"])

    # 真实场景是"到期前领走、任务还在跑时到点"：把到期时间压到租约之内。
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE daily_topics SET round_expires_at=? WHERE id=?",
                     (_minutes(1), topic["id"]))
        conn.execute("COMMIT")
    finally:
        conn.close()

    claimed = daily_topic_digests.claim_candidate(
        settings, topic_id=topic["id"], now=_later(0),
    )
    assert claimed is not None
    artifact = daily_topic_digests._parse_output(
        _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}]),
        claimed["members"], settings.topic_digest_body_chars,
    )
    saved = daily_topic_digests.save_artifact(
        settings, claimed, artifact, input_chars=500, now=_later(0),
    )
    assert saved["status"] == "saved"

    # 到期扫描：有有效租约 → 跳过、不释放。
    early = daily_topic_digests.expire_candidates(settings, now=_minutes(2))
    assert topic["id"] in early["skipped"], early

    # 任务自己发现过期：拒绝发布，保留产物为 expired_pending。
    published = daily_topic_digests.publish_artifact(
        settings, claimed["run_id"], now=_minutes(2),
    )
    assert published["status"] == "expired_pending", published
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    after = _topic(settings, persona["id"])
    assert after["status"] == "candidate" and after["synthesis_blocked_at"] is not None

    # 租约结束后再扫：仍不按"材料不足"释放（产物与原因要留着）。
    later = daily_topic_digests.expire_candidates(settings, now=_minutes(6))
    assert after["id"] in later["blocked"], later
    assert _topic(settings, persona["id"])["status"] == "candidate"


# ── D7 新轮不回流旧轮材料 ──────────────────────────────────
def test_new_round_does_not_reuse_previous_materials(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    first = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d7-1")
    second = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "d7-2")
    _register(settings, persona["id"], first)
    _register(settings, persona["id"], second)
    _judge_all(settings, persona["id"], "周末买菜")
    topic = _topic(settings, persona["id"])
    assert len(_rows(settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=1")) == 2

    # DECLINE 后到期释放第一轮。
    store = _calls()
    daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=_counter_reply(store, json.dumps(
            {"decision": "DECLINE", "reason": "还太碎"}, ensure_ascii=False)),
        now=_later(0),
    )
    daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert _topic(settings, persona["id"])["status"] == "archived"

    # 新材料 M3 进来：开第二轮。
    third = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "d7-3")
    _register(settings, persona["id"], third)
    _judge_all(settings, persona["id"], "周末买菜")
    reopened = _topic(settings, persona["id"])
    assert reopened["status"] == "candidate" and reopened["current_round_no"] == 2
    round2 = _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE round_no=2")
    assert len(round2) == 1
    assert round2[0]["material_id"] == _material_id(settings, third)

    # 第二轮输入只含 M3：旧材料不进阈值、不进提示词。
    store2 = _calls()
    reply = _create_reply([{"material_id": round2[0]["material_id"], "paragraphs": [1, 2, 3]}],
                          title="第二轮摘要")
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=_counter_reply(store2, reply),
        now=_later(0),
    )
    assert out["status"] == "published", out
    prompt = store2["prompt"]
    assert "今天去菜市场" not in prompt
    assert "买了鱼" in prompt


# ── N1 失去租约不能覆盖已发布正文 ──────────────────────────
def test_lost_lease_cannot_overwrite_published_body(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "n1-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)

    # 新任务：领到并发布。
    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply, now=_later(0),
    )
    assert out["status"] == "published"
    revision = _rows(settings, "SELECT * FROM daily_topic_digest_revisions")[0]

    # 旧任务：手里还拿着过期的 claimed（token 已被回收），产物写自己的文件、
    # 更新 0 行 → 直接丢弃，不会碰已发布的那一份。
    stale = daily_topic_digests.claim_candidate(settings, persona_id=persona["id"], now=_later(1))
    assert stale is None  # 已 active，不是候选

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
                "INSERT INTO daily_topic_synthesis_runs "
                "(id,persona_id,topic_id,round_no,attempt_no,trigger,input_digest,input_snapshot,"
                "material_count,model_role,model_name,prompt_version,status,token,lease_until,started_at) "
                "VALUES (?,?,?,1,99,'manual',?,?,'1','topic_digest','x','v1','running',?,?,?)",
                ("run_stale", persona["id"], _topic(settings, persona["id"])["id"],
                 "0" * 64, json.dumps({"config": {}, "materials": []}),
                 "stale-token", _later(0), _later(0)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    stale_artifact = {"decision": "CREATE", "title": "旧任务", "body": "覆盖正文尝试",
                      "reason": "x", "cited": [{"material_id": material, "paragraphs": [1]}]}
    lost = daily_topic_digests.save_artifact(
        settings, {"run_id": "run_stale", "token": "wrong-token", "topic": _topic(settings, persona["id"])},
        stale_artifact, input_chars=10, now=_later(2),
    )
    assert lost["status"] == "lost", lost

    # 已发布正文仍在，且只有一份版本。
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == [revision]
    body = daily_topic_digests.read_digest(settings, persona["id"], revision["topic_id"])["body"]
    assert body == "这份摘要只依据材料写成。"


# ── N2 产物恢复不重新调模型 ────────────────────────────────
def test_artifact_recovery_makes_no_extra_model_call(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "n2-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)
    topic = _topic(settings, persona["id"])

    store = _calls()
    claimed = daily_topic_digests.claim_candidate(
        settings, topic_id=topic["id"], now=_later(0),
    )
    assert claimed is not None
    artifact = daily_topic_digests._parse_output(
        _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}]),
        claimed["members"], settings.topic_digest_body_chars,
    )
    store["count"] += 1  # 这一次模型调用
    daily_topic_digests.save_artifact(settings, claimed, artifact, input_chars=400, now=_later(0))

    # 模拟"发布失败后重来"：直接再发布一次，模型调用计数不变。
    published = daily_topic_digests.publish_artifact(settings, claimed["run_id"], now=_later(0.1))
    assert published["status"] == "published"
    assert store["count"] == 1


# ── N4 部分引用：来源与已评估分开 ──────────────────────────
def test_partial_citation_marks_only_cited_as_sources(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memories = [_memory(client, settings, persona["id"], FIVE_PARAGRAPHS, f"n4-{i}")
                for i in range(3)]
    for memory in memories:
        _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    ids = [_material_id(settings, memory) for memory in memories]

    reply = _create_reply([{"material_id": ids[0], "paragraphs": [1, 2]},
                           {"material_id": ids[1], "paragraphs": [3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply, now=_later(0),
    )
    assert out["status"] == "published" and out["sources"] == 2

    sources = _rows(settings, "SELECT * FROM daily_topic_digest_sources")
    dispositions = _rows(settings, "SELECT * FROM daily_material_dispositions")
    assert {row["material_id"] for row in sources} == {ids[0], ids[1]}
    counted = {row["material_id"]: row["outcome"] for row in dispositions}
    assert counted == {ids[0]: "synthesized", ids[1]: "synthesized", ids[2]: "considered"}
    # 未引用的第三份：没有任何来源记录，正文里也没有它的段号。
    assert all(row["material_id"] != ids[2] for row in sources)


# ── N5 历史处理冻结：补判扩展不改已有含义 ──────────────────
def test_history_is_frozen_after_judgement_merge(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "n5-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)

    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply, now=_later(0),
    )
    assert out["status"] == "published"
    before_source = _rows(settings, "SELECT * FROM daily_topic_digest_sources")[0]
    before_disposition = _rows(settings, "SELECT * FROM daily_material_dispositions")[0]

    # 补判把判定行的段落合并到 4 段（真实行为：同目标同结论原地合并）。
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE daily_material_judgements SET paragraph_refs='[1,2,3,4]' "
            "WHERE material_id=? AND topic_id=? AND is_current=1",
            (material, out["topic_id"]),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    after_source = _rows(settings, "SELECT * FROM daily_topic_digest_sources")[0]
    after_disposition = _rows(settings, "SELECT * FROM daily_material_dispositions")[0]
    assert after_source["cited_paragraphs"] == before_source["cited_paragraphs"] == "[1, 2]"
    assert (after_disposition["judgement_paragraphs"]
            == before_disposition["judgement_paragraphs"] == "[1, 2, 3]")
    # 第 4 段没有被记成"已处理"：它不在任何冻结快照里。
    assert "4" not in json.loads(after_disposition["judgement_paragraphs"])


# ── 只读面板口径 ───────────────────────────────────────────
def test_overview_and_digest_are_read_only(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "ui-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])
    material = _material_id(settings, memory)
    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply, now=_later(0),
    )

    overview = client.get(f"/api/daily/personas/{persona['id']}/topics")
    assert overview.status_code == 200, overview.text
    payload = overview.json()
    assert payload["active"][0]["name"] == "周末买菜"
    assert payload["digest"]["configured"] is True

    topic_id = payload["active"][0]["id"]
    detail = client.get(f"/api/daily/personas/{persona['id']}/topics/{topic_id}/digest")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["body"] == "这份摘要只依据材料写成。"
    assert [row["cited_paragraphs"] for row in body["sources"]] == [[1, 2, 3]]


def test_digest_paused_when_model_not_configured(client, settings):
    persona = _persona(client)
    # 模型配置写在同一份 model_profiles.json 里，前面的用例已经配过 topic_digest；
    # 这个用例要验"没配就暂停"，必须先把它清掉（数据库是每个用例一份，配置不是）。
    (settings.db_path.parent / "model_profiles.json").unlink(missing_ok=True)
    _configure(client, "material_judge")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "pause-1")
    _register(settings, persona["id"], memory)
    _judge(settings, persona["id"], [_propose("周末买菜", [1, 2, 3])])

    out = daily_topic_digests.run_digest_round(settings, now=_later(0))
    assert out["status"] == "paused"
    assert _rows(settings, "SELECT * FROM daily_topic_synthesis_runs") == []
    # 主题、材料、判定都不受影响。
    assert _topic(settings, persona["id"])["status"] == "candidate"
    assert _rows(settings, "SELECT * FROM daily_material_judgements") != []


# ══ 复验回归（2026-11-01，源自独立复现 /tmp/aevora-digest-review）═════════
# 三个缺口：① 发布期限用开始时刻判 ② 核验在发布事务外 ③ 落盘失败丢产物。
# 用例名与验证意图沿用复现文件，注入点适配新结构（核验已并入发布事务）。

def _review_setup(client, settings):
    """一份材料、一个候选，判定覆盖全部段落。"""
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "review")
    _register(settings, persona["id"], memory)
    _judge_all(settings, persona["id"], "周末买菜")
    material = _material_id(settings, memory)
    topic = _topic(settings, persona["id"])
    return persona, material, topic


def test_deadline_is_judged_at_publication_time(client, settings, monkeypatch):
    """缺口①：模型返回的那一刻已经到期 → 拒绝发布，不当成功。"""
    persona, material, topic = _review_setup(client, settings)

    base = datetime.now(timezone.utc).replace(microsecond=0)
    clock = {"value": base}

    def fake_clock() -> str:
        return clock["value"].isoformat().replace("+00:00", "Z")

    # 用例级可控时钟：模型调用期间把钟拨过期限。
    monkeypatch.setattr(daily_topic_digests, "utcnow_iso", fake_clock)
    expiry = (base + timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE daily_topics SET round_expires_at=? WHERE id=?",
                     (expiry, topic["id"]))
        conn.execute("COMMIT")
    finally:
        conn.close()

    def slow_model(profile, messages):
        # 模型跑了这一分钟，期限（base+30s）在期间过去。
        clock["value"] = base + timedelta(seconds=60)
        return _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])

    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=slow_model,
    )
    assert out["status"] == "expired_pending", out
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    after = _topic(settings, persona["id"])
    assert after["status"] == "candidate" and after["synthesis_blocked_at"] is not None
    run = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs")[0]
    # 产物保留：到期只是"不发布"，不是"扔掉模型已经做出的判断"。
    assert run["status"] == "expired_pending" and run["artifact_body"]


def test_input_invalidated_between_check_and_write_is_rejected(client, settings, monkeypatch):
    """缺口②：核验通过之后、写入之前撤销判定 → 发布事务重新核验，拒绝。"""
    persona, material, topic = _review_setup(client, settings)
    original = daily_topic_digests._publish_create

    def invalidate_then_publish(*args, **kwargs):
        # 注入点在发布事务开闸前一刻：模拟"核验完到写下去之间有人改判"。
        conn = connect(settings.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE daily_material_judgements SET is_current=0 WHERE material_id=?",
                (material,),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
        return original(*args, **kwargs)

    monkeypatch.setattr(daily_topic_digests, "_publish_create", invalidate_then_publish)
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=lambda p, m: _create_reply(
            [{"material_id": material, "paragraphs": [1, 2, 3]}]),
        now=_later(0),
    )
    assert out["status"] == "aborted" and out["reason"] == "input_changed", out
    assert _rows(settings, "SELECT * FROM daily_topic_digest_revisions") == []
    assert _topic(settings, persona["id"])["status"] == "candidate"


def test_file_failure_keeps_artifact_and_recovers_without_model(
    client, settings, monkeypatch,
):
    """缺口③：首次落盘失败 → 产物已在库里，run 不丢；恢复零模型调用。"""
    persona, material, topic = _review_setup(client, settings)
    original_write = daily_topic_digests._write_digest_file
    store = _calls()

    def broken(_settings, _path, _body):
        raise OSError("disk temporarily unavailable")

    monkeypatch.setattr(daily_topic_digests, "_write_digest_file", broken)
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"],
        request_model=_counter_reply(store, _create_reply(
            [{"material_id": material, "paragraphs": [1, 2, 3]}])),
        now=_later(0),
    )
    assert out["status"] == "storage_failed", out
    run = _rows(settings, "SELECT * FROM daily_topic_synthesis_runs")[0]
    # 修复前：artifact_body 为空、任务还挂在 running，既恢复不了也查不清。
    assert run["status"] == "artifact_ready", run
    assert run["artifact_body"], "模型产物必须先落库，不能随文件一起丢"

    # 磁盘恢复：下一次 tick 捡起来发布——不调模型、不建第二个 run。
    monkeypatch.setattr(daily_topic_digests, "_write_digest_file", original_write)
    summary = daily_topic_digests.run_digest_round(settings, now=_minutes(6))
    assert summary["recovered"] == 1, summary
    assert store["count"] == 1
    assert _topic(settings, persona["id"])["status"] == "active"
    assert len(_rows(settings, "SELECT * FROM daily_topic_synthesis_runs")) == 1
    detail = daily_topic_digests.read_digest(settings, persona["id"], topic["id"])
    assert detail["body"] == "这份摘要只依据材料写成。"

# ── 同一材料服务两个主题：一边到期释放，另一边不能被带走 ──────
def test_expiry_release_of_one_topic_does_not_touch_another(client, settings):
    persona = _persona(client)
    _configure(client, "material_judge")
    _configure(client, "topic_digest")
    memory = _memory(client, settings, persona["id"], FIVE_PARAGRAPHS, "ab-1")
    _register(settings, persona["id"], memory)
    # 同一份材料归 A（2 段，不够阈值）和 B（3 段，够阈值）。
    _judge(settings, persona["id"], [
        _propose("主题A", [1, 2]),
        _propose("主题B", [3, 4, 5]),
    ])
    topic_a = _topic(settings, persona["id"], "主题A")
    topic_b = _topic(settings, persona["id"], "主题B")
    # 两轮到期时间不同：A 先到期，B 还在积累期。
    _set_expiry(settings, topic_a["id"], _later(15))
    _set_expiry(settings, topic_b["id"], _later(25))

    result = daily_topic_digests.expire_candidates(settings, now=_later(16))
    assert topic_a["id"] in result["released"], result
    # B 没到期：不在释放名单里，也没被顺手处理掉。
    assert topic_b["id"] not in result["released"], result
    assert _topic(settings, persona["id"], "主题A")["status"] == "archived"
    assert _topic(settings, persona["id"], "主题B")["status"] == "candidate"

    # A 的处理记录只落在 A 名下；B 名下一张单据都没有。
    outcomes = {row["topic_id"]: row["outcome"] for row in
                _rows(settings, "SELECT * FROM daily_material_dispositions")}
    assert outcomes == {topic_a["id"]: "released_expired"}
    # B 的判定与轮次成员原封不动，材料本身也不动。
    assert _rows(settings, "SELECT * FROM daily_material_judgements WHERE topic_id=?",
                 (topic_b["id"],))
    assert _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE topic_id=?",
                 (topic_b["id"],))
    members = daily_topic_digests._round_members(
        connect(settings.db_path), persona["id"], topic_b["id"],
        int(_topic(settings, persona["id"], "主题B")["current_round_no"]),
    )
    assert [(m["material_id"], m["judgement_paragraphs"]) for m in members] == [
        (_material_id(settings, memory), [3, 4, 5])]

    # B 还能正常综合并发布：A 的释放没有波及它的待处理状态。
    reply = _create_reply([{"material_id": _material_id(settings, memory),
                            "paragraphs": [3, 4, 5]}], title="主题B摘要")
    out = daily_topic_digests.run_synthesis(
        settings, topic_id=topic_b["id"], request_model=lambda p, m: reply,
        now=_later(17),
    )
    assert out["status"] == "published", out
    assert _topic(settings, persona["id"], "主题B")["status"] == "active"


def _set_expiry(settings, topic_id: str, stamp: str) -> None:
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE daily_topics SET round_expires_at=? WHERE id=?",
                     (stamp, topic_id))
        conn.execute("COMMIT")
    finally:
        conn.close()


def _drop_round_members(settings, topic_id: str) -> None:
    """模拟 v105 之前的存量候选：成员登记是 v105 才有的机制，把行删掉。"""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM daily_topic_round_materials WHERE topic_id=?",
                     (topic_id,))
        conn.execute("COMMIT")
    finally:
        conn.close()


def test_backfill_makes_waiting_materials_usable_again(client, settings):
    """补记成员之后，存量候选的材料重新可用（补记幂等）。"""
    persona, material, topic = _review_setup(client, settings)
    _drop_round_members(settings, topic["id"])

    first = daily_topic_digests.backfill_round_members(
        settings, topic_id=topic["id"], now=_later(0))
    assert first["added"][topic["id"]] == 1, first
    second = daily_topic_digests.backfill_round_members(
        settings, topic_id=topic["id"], now=_later(0))
    assert second["added"][topic["id"]] == 0, second

    reply = _create_reply([{"material_id": material, "paragraphs": [1, 2, 3]}])
    out = daily_topic_digests.run_synthesis(
        settings, persona_id=persona["id"], request_model=lambda p, m: reply,
        now=_later(1),
    )
    assert out["status"] == "published", out
    assert _topic(settings, persona["id"])["status"] == "active"


def test_expiry_does_not_release_candidates_with_unregistered_materials(
    client, settings,
):
    """成员没登记的存量候选到期：拦下（blocked），不按"零材料"归档。"""
    persona, material, topic = _review_setup(client, settings)
    _drop_round_members(settings, topic["id"])

    result = daily_topic_digests.expire_candidates(settings, now=_later(15))
    assert topic["id"] in result["blocked"], result
    assert topic["id"] not in result["released"], result
    after = _topic(settings, persona["id"])
    assert after["status"] == "candidate" and after["rejected_at"] is None
    assert _rows(settings, "SELECT * FROM daily_material_dispositions") == []
    assert "未登记" in (after["synthesis_blocked_reason"] or "")

    # 显式补记之后，这道拦就撤了：再扫不再报"未登记"。
    daily_topic_digests.backfill_round_members(
        settings, topic_id=topic["id"], now=_later(15))
    again = daily_topic_digests.expire_candidates(settings, now=_later(16))
    assert topic["id"] not in again["released"], again
    refreshed = _topic(settings, persona["id"])
    assert "未登记" not in (refreshed["synthesis_blocked_reason"] or "")



# ── 补登记的主键：一次补齐多份，不能共用一个 id ────────────────
def test_backfill_adds_all_pending_members_in_one_pass(client, settings):
    """三份未登记材料：一次补 3 份，再跑新增 0 份。

    修复前 ``INSERT ... SELECT`` 的参数里只有一个 ``new_id("roundmat")``，多行共用一个
    主键 → 第 2、3 行撞 PRIMARY KEY 被 ``INSERT OR IGNORE`` 静默吞掉，于是"点一次补一份"，
    每点一次都要再点一次，永远补不完。
    """
    persona, material, topic = _review_setup(client, settings)
    extras: list[str] = []
    for index in range(2):
        memory = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, f"multi-{index}")
        _register(settings, persona["id"], memory)
        _judge_all(settings, persona["id"], "周末买菜")
        extras.append(_material_id(settings, memory))

    # 模拟 v105 之前的存量候选：三份材料都在等这个主题，成员行一条都没有。
    _drop_round_members(settings, topic["id"])
    assert _rows(settings, "SELECT * FROM daily_topic_round_materials WHERE topic_id=?",
                 (topic["id"],)) == []

    first = daily_topic_digests.backfill_round_members(settings, topic_id=topic["id"])
    assert first["added"][topic["id"]] == 3, first

    rows = _rows(settings, "SELECT id, material_id, round_no FROM daily_topic_round_materials"
                           " WHERE topic_id=? ORDER BY material_id", (topic["id"],))
    assert sorted(row["material_id"] for row in rows) == sorted([material, *extras])
    # 主键必须各不相同：一行一个号，不是同一个号复制三行。
    assert len({row["id"] for row in rows}) == 3
    assert {row["round_no"] for row in rows} == {int(topic["current_round_no"])}

    second = daily_topic_digests.backfill_round_members(settings, topic_id=topic["id"])
    assert second["added"][topic["id"]] == 0, second
    assert len(_rows(settings, "SELECT * FROM daily_topic_round_materials WHERE topic_id=?",
                     (topic["id"],))) == 3


def test_backfill_does_not_revive_released_or_synthesized_materials(client, settings):
    """已有终态处理记录的材料不参与补登记：释放过、综合过的都不回流。"""
    persona, material, topic = _review_setup(client, settings)
    other = _memory(client, settings, persona["id"], THREE_PARAGRAPHS, "noflow")
    _register(settings, persona["id"], other)
    _judge_all(settings, persona["id"], "周末买菜")
    other_id = _material_id(settings, other)
    _drop_round_members(settings, topic["id"])

    judgement = _rows(settings, "SELECT id, paragraph_refs FROM daily_material_judgements"
                                " WHERE material_id=? AND topic_id=? AND is_current=1",
                      (other_id, topic["id"]))[0]
    # 把"这份材料对这个主题已经处理完"的历史账写进去（模拟上一轮已释放）。
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO daily_material_dispositions "
            "(id,persona_id,material_id,topic_id,topic_round_no,judgement_id,"
            " judgement_paragraphs,attempt_no,is_current,outcome,reason,closed_at) "
            "VALUES (?,?,?,?,?,?,?,1,1,'released_expired','上一轮到期释放',?)",
            ("disp_released_" + other_id, persona["id"], other_id, topic["id"],
             int(topic["current_round_no"]), judgement["id"],
             judgement["paragraph_refs"], _later(1)),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    first = daily_topic_digests.backfill_round_members(settings, topic_id=topic["id"])
    # 只补没处理过的那份；已释放的那份不被"补"回来。
    assert first["added"][topic["id"]] == 1, first
    members = _rows(settings, "SELECT material_id FROM daily_topic_round_materials"
                              " WHERE topic_id=?", (topic["id"],))
    assert [row["material_id"] for row in members] == [material]
    assert other_id not in [row["material_id"] for row in members]
