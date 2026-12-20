import hashlib
import json
import sqlite3
import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.errors import Conflict
from app.services import daily_atomic_memories as atomic_svc
from app.services import daily_domains, daily_emotion_cards, daily_memory_store


def _seed_persona_and_messages(client, settings):
    persona = client.post("/api/daily/personas", json={"label": "测试人格", "ai_persona": "温柔直接"}).json()
    persona_id = persona["id"]
    conv = client.post(
        "/api/daily/conversations",
        json={"persona_id": persona_id, "title": "测试会话"},
    ).json()
    conv_id = conv["id"]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns "
                "(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,"
                "user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES ('turn_1',?,'idem_1','req_1','completed',1,1,'umsg_1',NULL,?,?)",
                (conv_id, now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES ('umsg_1',?,'turn_1','我昨天在首尔调试 Aevora 记忆模块',?)",
                (conv_id, now),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,created_at) "
                "VALUES ('amsg_1',?,'turn_1','assistant','我建议先把原子记忆表建好再接召回',?)",
                (conv_id, now),
            )
            conn.execute(
                "UPDATE daily_turns SET assistant_message_id='amsg_1' WHERE id='turn_1'"
            )
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('batch_1',?,?,'succeeded',0,1,1,2,40,'dig_1','{}','atomic',?,?)",
                (conv_id, persona_id, now, now),
            )
    finally:
        conn.close()
    return persona_id, conv_id


def test_domains_seed_v1_to_v2_upgrade_and_custom_collision(client, settings):
    persona = client.post("/api/daily/personas", json={"label": "域升级", "ai_persona": "直率"}).json()
    pid = persona["id"]
    now = utcnow_iso()

    # 模拟老库 seed_version=1：旧五域 + 一个与新内置域重名的用户自建域「工作与项目」
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("DELETE FROM daily_domains WHERE persona_id=?", (pid,))
            conn.execute(
                "UPDATE daily_domain_seeds SET seed_version=1 WHERE persona_id=?", (pid,),
            )
            for idx, (nm, fb) in enumerate([("外出", 0), ("游戏", 0), ("工作", 0), ("日常", 0), ("其他", 1)]):
                conn.execute(
                    "INSERT INTO daily_domains "
                    "(id,persona_id,system_key,name,normalized_name,scope,aliases_json,origin,status,"
                    "is_fallback,created_at,updated_at) "
                    "VALUES (?,?,NULL,?,?,'old','[]','human','active',?,?,?)",
                    (f"old_{idx}", pid, nm, daily_domains.normalize_name(nm), fb, now, now),
                )
            conn.execute(
                "INSERT INTO daily_domains "
                "(id,persona_id,system_key,name,normalized_name,scope,aliases_json,origin,status,"
                "is_fallback,created_at,updated_at) "
                "VALUES ('custom_work',?,NULL,'工作与项目',?,'我的自定义工作域','[]','human','active',0,?,?)",
                (pid, daily_domains.normalize_name("工作与项目"), now, now),
            )
    finally:
        conn.close()

    domains = daily_domains.list_domains(settings, pid)
    assert all(not d["is_fallback"] for d in domains), "升级后取消全部旧兜底标记"
    by_id = {d["id"]: d for d in domains}
    assert "custom_work" in by_id
    assert by_id["custom_work"]["system_key"] is None, "不接管用户自建同名域"
    assert by_id["custom_work"]["name"] == "工作与项目"

    sys_keys = {d["system_key"] for d in domains if d["system_key"]}
    assert sys_keys == {"work", "life", "play", "social", "mood", "bond", "private"}
    work_sys = next(d for d in domains if d["system_key"] == "work")
    assert work_sys["name"] == "工作与项目（内置）", "撞名时内置域自动避让"

    extractable = daily_domains.list_active_extraction_domains(settings, pid)
    assert all(d["system_key"] != "private" for d in extractable)
    assert any(d["id"] == "custom_work" for d in extractable), "自定义域纳入活跃抽取域清单"


def test_atomic_validators_strict_rules():
    # 日期精度：month/year/unknown 绝不伪造具体某日
    assert atomic_svc.validate_event_date("2026-11-20", "month") == ("2026-11", "month", None)
    assert atomic_svc.validate_event_date("2025-03", "year") == ("2025", "year", None)
    assert atomic_svc.validate_event_date("大概去年", "unknown") == (None, "unknown", None)
    assert atomic_svc.validate_event_date("2026-11-20", "day") == ("2026-11-20", "day", None)

    # 事实状态：仅助手单方发言不得自动标 confirmed
    assert atomic_svc.validate_epistemic_status("confirmed", source_kinds={"assistant"}) == "suggestion"
    assert atomic_svc.validate_epistemic_status("confirmed", source_kinds={"user"}) == "confirmed"

    # Cue 禁名：防单字中文误杀“凌晨”，但拦截称呼主语“凌说”
    cues = atomic_svc.validate_cues(
        ["凌晨被惊醒睡不着", "凌说想换个方案", "User 提到的咖啡店", "Aevora 记忆重构"],
        forbidden_names=["凌", "小鱼"],
    )
    assert "凌晨被惊醒睡不着" in cues
    assert "Aevora 记忆重构" in cues
    assert "凌说想换个方案" not in cues
    assert "User 提到的咖啡店" not in cues

    # 实体逐字核对
    ents = atomic_svc.validate_entities(
        ["Aevora", "首尔", "脑补出的实体"],
        content="我陪你调试 Aevora",
        source_texts=["昨天在首尔调试"],
    )
    assert ents == ["Aevora", "首尔"]


def test_atomic_memory_crud_revision_clears_absorption_and_delete_preserves_batch(client, settings):
    pid, conv_id = _seed_persona_and_messages(client, settings)
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")

    u_sha = hashlib.sha256("我昨天在首尔调试 Aevora 记忆模块".encode()).hexdigest()
    a_sha = hashlib.sha256("我建议先把原子记忆表建好再接召回".encode()).hexdigest()

    # 快照落盘在事务外
    snap_path, snap_sha = atomic_svc.materialize_batch_snapshot(
        settings, persona_id=pid, batch_id="batch_1", payload={"batch_id": "batch_1", "items": [{"content": "v1"}]}
    )
    assert len(snap_sha) == 64

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn,
                settings,
                batch_id="batch_1",
                persona_id=pid,
                conversation_id=conv_id,
                items=[{
                    "content": "我陪你调试了 Aevora 记忆模块，并建议先建原子记忆表。",
                    "domain_id": work_id,
                    "event_date": "2026-11-20",
                    "event_date_precision": "day",
                    "epistemic_status": "confirmed",
                    "cues": ["调试记忆模块"],
                    "entities": ["Aevora"],
                    "importance": 0.8,
                    "sources": [
                        {"kind": "user", "message_id": "umsg_1", "content_sha256": u_sha, "turn_id": "turn_1"},
                        {"kind": "assistant", "message_id": "amsg_1", "content_sha256": a_sha, "turn_id": "turn_1"},
                    ],
                }],
                enqueue_index=False,
            )
            # 幂等重放不重复插入
            created_again = atomic_svc.insert_batch_atomic_memories_tx(
                conn,
                settings,
                batch_id="batch_1",
                persona_id=pid,
                conversation_id=conv_id,
                items=[{
                    "content": "我陪你调试了 Aevora 记忆模块，并建议先建原子记忆表。",
                    "domain_id": work_id,
                    "sources": [],
                }],
                enqueue_index=False,
            )
            assert created[0]["id"] == created_again[0]["id"]
            # 模拟已归入并被旧摘要吸收
            conn.execute(
                "UPDATE daily_atomic_memories SET absorbed_in_revision='digrev_old', triage_status='assigned' "
                "WHERE id=?",
                (created[0]["id"],),
            )
    finally:
        conn.close()

    atom_id = created[0]["id"]
    detail = atomic_svc.read_atomic_memory(settings, atom_id, persona_id=pid)
    assert len(detail["sources"]) == 2
    assert {s["kind"] for s in detail["sources"]} == {"user", "assistant"}

    # 人工编辑产生新修订：清空 absorbed_in_revision 并重置 triage_status='pending'
    revised = atomic_svc.revise_atomic_memory(
        settings,
        pid,
        atom_id,
        content="我陪你完成了 Aevora 原子记忆模块的一期设计定稿。",
        expected_revision_id=detail["revision_id"],
        expected_sha256=detail["content_sha256"],
        enqueue_index=False,
    )
    assert revised["revision_no"] == 2
    assert revised["absorbed_in_revision"] is None
    assert revised["triage_status"] == "pending"
    assert len(revised["sources"]) == 2, "来源沿革保留到新修订"

    # 批次快照文件绝不随人工编辑重写
    snap_full = daily_memory_store._memory_root(settings) / snap_path
    assert hashlib.sha256(snap_full.read_bytes()).hexdigest() == snap_sha

    # 软删除原子记忆不影响所属批次的 succeeded 状态
    atomic_svc.delete_atomic_memory(settings, pid, atom_id)
    conn = connect(settings.db_path)
    try:
        batch_status = conn.execute(
            "SELECT status FROM daily_distillations WHERE id='batch_1'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert batch_status == "succeeded"


def test_emotion_card_link_to_atomic_memory_is_exclusive_and_immutable(client, settings):
    pid, conv_id = _seed_persona_and_messages(client, settings)
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn,
                settings,
                batch_id="batch_1",
                persona_id=pid,
                conversation_id=conv_id,
                items=[
                    {"content": "原子一：第一次联调", "domain_id": work_id, "sources": []},
                    {"content": "原子二：第二次联调", "domain_id": work_id, "sources": []},
                ],
                enqueue_index=False,
            )
    finally:
        conn.close()

    card = daily_emotion_cards.create_emotion_card(
        settings,
        pid,
        "联调顺利的开心",
        "第一次联调就很顺利。",
        [{"kind": "user", "id": "umsg_1"}],
        "idem-card-atomic-001",
        atomic_memory_id=created[0]["id"],
    )
    card_id = card["id"]

    listed = atomic_svc.list_atomic_memory_emotion_cards(settings, pid, created[0]["id"])
    assert listed["total"] == 1
    assert listed["items"][0]["card_id"] == card_id

    # 幂等重挂同一原子记忆正常通过
    res = atomic_svc.link_emotion_card_to_atomic_memory(settings, pid, created[0]["id"], card_id)
    assert res["linked"] is True

    # 互斥：同一心语卡不能再挂另一条原子记忆
    with pytest.raises(Conflict):
        atomic_svc.link_emotion_card_to_atomic_memory(settings, pid, created[1]["id"], card_id)

    # 不可变触发器：禁止直接 DELETE
    conn = connect(settings.db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute("DELETE FROM daily_atomic_memory_emotion_cards WHERE card_id=?", (card_id,))
    finally:
        conn.close()


@pytest.mark.parametrize('start,end,valid', [
    ('2026-99-99','2026-00-00',False), ('2026-03-01','2026-02-28',False),
    ('2026-02-29','2026-03-01',False), ('2024-02-29','2024-03-01',True),
    ('2026-01-01','',False), ('2026-00','2026-03',False),
    ('0000','2026',False), ('2026-11','2026',True), ('2026','2025-12',False),
])
def test_range_edit_rejects_invalid_while_model_degrades(client, settings, start, end, valid):
    from cleanup_fixtures import seed_atomic
    from app.errors import InvalidRequest
    case = seed_atomic(client, settings)
    atom = atomic_svc.read_atomic_memory(settings, case['atomic']['id'])
    normalized = atomic_svc.validate_event_date(start, 'range', end)
    assert (normalized[1] == 'range') is valid
    kwargs = dict(content=atom['content'], expected_revision_id=atom['revision_id'],
                  expected_sha256=atom['content_sha256'], event_date=start,
                  event_date_precision='range', event_date_end=end, enqueue_index=False)
    if valid:
        updated = atomic_svc.revise_atomic_memory(settings, case['p'], atom['id'], **kwargs)
        assert (updated['event_date'], updated['event_date_end'], updated['event_date_precision']) == (start, end, 'range')
        day = atomic_svc.revise_atomic_memory(settings, case['p'], atom['id'], content=atom['content'],
                expected_revision_id=updated['revision_id'], expected_sha256=updated['content_sha256'],
                event_date='2024-02-29', event_date_precision='day', enqueue_index=False)
        assert day['event_date_end'] is None
    else:
        with pytest.raises(InvalidRequest, match='日期'):
            atomic_svc.revise_atomic_memory(settings, case['p'], atom['id'], **kwargs)
        assert atomic_svc.read_atomic_memory(settings, atom['id']) == atom


def test_range_api_distinguishes_omission_from_explicit_null(client, settings):
    from cleanup_fixtures import seed_atomic
    case = seed_atomic(client, settings)
    url = f"/api/daily/personas/{case['p']}/memory-center/atomic/{case['atomic']['id']}/revisions"
    def post(payload):
        current = atomic_svc.read_atomic_memory(settings, case['atomic']['id'])
        return client.post(url, json={**payload, 'expected_revision_id': current['revision_id'],
                                     'expected_sha256': current['content_sha256']})
    first = post({'content': '有效范围', 'event_date': '2024-02-29',
                                 'event_date_precision': 'range', 'event_date_end': '2024-03-01'})
    assert first.status_code == 200, first.text
    # Omitted dates preserve the range during a content-only revision.
    kept = post({'content': '正文编辑'}).json()
    assert (kept['event_date'], kept['event_date_end']) == ('2024-02-29', '2024-03-01')
    for field in ('event_date', 'event_date_end'):
        invalid = post({'content': '不应保存', field: None})
        assert invalid.status_code == 422, invalid.text
        assert atomic_svc.read_atomic_memory(settings, kept['id'])['revision_id'] == kept['revision_id']
    cleared = post({'content': '时间不详', 'event_date': None,
                                   'event_date_end': None, 'event_date_precision': 'unknown'})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()['event_date'] is None and cleared.json()['event_date_end'] is None
