"""Batch A regression tests: subject boundary, topic continuity, stage vs overall,
expired state isolation, partial-failure visibility, repair_keys protection,
cross-persona / cross-window sharing, and custom prompt precedence.
All fixtures are synthetic and sanitized.
"""
import json
import time

import pytest
from app.db import connect
from app.services import (
    daily_user_profile_digest as digest,
    daily_user_profile_jobs as jobs,
    daily_user_profile_policy as policy,
    daily_user_profile_prompts as prompts,
    daily_user_profile_store as store,
    daily_user_profile_worker as worker,
)
from test_daily_user_profile import configured, change, seed, item, response

URL = "/api/daily/user-profile"


def test_expired_current_state_and_ended_entries_excluded_from_maintenance_material(configured):
    client, settings = configured
    # Save one active item and one done item, plus an expired ongoing state
    change(client, "save", {"topic": "老计划", "content": "已经做完的事情", "kind": "task", "status": "done"})
    change(client, "save", {"topic": "在办事项", "content": "这周继续整理书房", "kind": "project", "status": "active"})
    change(client, "state", {"text": "正在坐车赶路", "phase": "ongoing", "ttl_minutes": 1})

    # Force current_state to be already expired in DB
    conn = connect(settings.db_path)
    try:
        row, doc = store.read(conn)
        doc["current_state"]["expires_at"] = time.time() - 3600
        store.write(conn, row, doc)
        conn.commit()
    finally:
        conn.close()

    seed(client, settings, text="今天准备休息一下")
    job = jobs.claim(settings)
    assert job is not None
    msgs = worker.request_messages(job)
    sys_prompt = msgs[0]["content"]
    # Expired current_state must not be fed as ongoing
    assert "此刻活动：null" in sys_prompt
    assert "正在坐车赶路" not in sys_prompt
    # Ended entry must not appear in 现有清单, while active entry preserves P2 ref
    assert "老计划" not in sys_prompt
    active_ref = next(k for k, v in job["payload"]["frozen"]["refs"].items() if v["topic"] == "在办事项")
    assert f'"ref": "{active_ref}"' in sys_prompt
    assert "在办事项" in sys_prompt


def test_done_entry_clears_stale_next_step_and_blocks_ref_hijack(configured):
    client, settings = configured
    saved = change(
        client, "save",
        {"topic": "旧行程", "content": "准备出发", "next_step": "买票", "kind": "task", "status": "active"},
    )
    key = saved["items"][0]["key"]
    seed(client, settings, text="旧行程全部结束了")
    assert worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "旧行程", "content": "旧行程已全部结束", "kind": "task", "status": "done", "sources": ["U1"]}
        ]),
    )
    view = client.get(URL).json()
    done_item = next(it for it in view["items"] if it["key"] == key)
    assert done_item["status"] == "done"
    assert done_item["next_step"] == ""

    # A later message trying to hijack the done P1 ref without continues=True must be rejected
    seed(client, settings, text="明天想去学画画")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "学画画", "content": "明天开始学画画", "kind": "task", "status": "active", "sources": ["U2"]}
        ]),
    )
    assert ok is False
    view_after = client.get(URL).json()
    still_done = next(it for it in view_after["items"] if it["key"] == key)
    assert still_done["status"] == "done" and still_done["topic"] == "旧行程"


def test_stage_end_finishes_activity_while_keeping_ongoing_trip(configured):
    client, settings = configured
    change(client, "save", {
        "topic": "海岛探亲一周", "content": "计划在海岛住一周，周日返程",
        "next_step": "周日坐车返程", "kind": "task", "status": "active",
    })
    change(client, "state", {"text": "在高铁上赶路", "phase": "ongoing", "ttl_minutes": 120})
    seed(client, settings, text="安全到家啦，先躺下休息")

    ok = worker.run_once(
        settings,
        request_model=lambda *a: response(
            [{"ref": "P1", "topic": "海岛探亲一周", "content": "已安全抵达住处，计划继续停留一周",
              "next_step": "周日坐车返程", "kind": "task", "status": "active",
              "continuity": "同一海岛探亲行程的抵达阶段，后续继续停留一周", "sources": ["U1"]}],
            state={"text": "高铁行程已到达", "phase": "finished", "ttl_minutes": 60, "sources": ["U1"]},
        ),
    )
    assert ok is True
    view = client.get(URL).json()
    assert view["current_state"]["phase"] == "finished"
    assert view["current_state"]["included"] is False
    trip = next(it for it in view["items"] if it["topic"] == "海岛探亲一周")
    assert trip["status"] == "active"
    assert "停留一周" in trip["content"]
    assert trip["next_step"] == "周日坐车返程"


def test_work_end_does_not_create_persona_drawing_task(configured):
    client, settings = configured
    change(client, "state", {"text": "在远程加班", "phase": "ongoing", "ttl_minutes": 90})
    seed(client, settings, text="终于下班啦，你刚画完的那幅画真好看")

    ok = worker.run_once(
        settings,
        request_model=lambda *a: response(
            [],
            state={"text": "远程加班已结束", "phase": "finished", "ttl_minutes": 60, "sources": ["U1"]},
        ),
    )
    assert ok is True
    view = client.get(URL).json()
    assert view["items"] == []
    assert view["current_state"]["phase"] == "finished"


def test_distinct_topics_gardening_and_study_stay_separate_and_no_cross_renewal(configured):
    client, settings = configured
    change(client, "save", {
        "topic": "阳台园艺", "content": "周末给阳台植物换盆",
        "kind": "task", "status": "active",
    })
    seed(client, settings, text="对了，下周起我们一起每天学半小时语法")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"subcategory": "plans", "topic": "共同学习语法", "content": "计划下周起每天共学半小时语法",
             "next_step": "下周一开第一课", "kind": "task", "status": "active",
             "reason": "明确新共同学习安排", "sources": ["U1"]},
        ]),
    )
    assert ok is True
    view = client.get(URL).json()
    topics = {it["topic"]: it for it in view["items"]}
    assert "阳台园艺" in topics and "共同学习语法" in topics
    assert topics["阳台园艺"]["content"] == "周末给阳台植物换盆"


def test_ambiguous_completion_with_multiple_open_items_makes_no_guess(configured):
    client, settings = configured
    change(client, "save", {"topic": "整理书架", "content": "周末整理客厅书架", "kind": "task", "status": "active"})
    change(client, "save", {"topic": "核对账单", "content": "核对本月水电账单", "kind": "task", "status": "active"})
    seed(client, settings, text="收完了")

    ok = worker.run_once(settings, request_model=lambda *a: response([]))
    assert ok is True
    view = client.get(URL).json()
    assert all(it["status"] == "active" for it in view["items"])
    assert len(view["items"]) == 2


def test_partial_failure_records_job_error_and_preserves_repair_keys(configured):
    client, settings = configured
    uid1, cid = seed(client, settings, text="周六去医院复查")
    # Simulate an earlier failed digest job in the same epoch
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        actual = store.source(conn, uid1)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
            "VALUES('digest:old_failed','digest',?,?, 'failed','旧校对失败', '2026-12-30T00:00:00Z','2026-12-30T00:00:00Z')",
            (row["epoch"], store.dumps({"evidence": {uid1: actual}})),
        )
        conn.commit()
    finally:
        conn.close()

    # Prepare digest job that picks up old_failed in repair_keys
    prepared = digest.prepare(settings)
    assert prepared is not None
    assert [r["job_key"] for r in prepared["repairs"]] == ["digest:old_failed"]

    # Return 1 valid update + 1 invalid update (unknown ref P99) -> partial write!
    uid2, _ = seed(client, settings, cid=cid, text="周日还要去取体检报告", enqueue=False)
    conn = connect(settings.db_path)
    try:
        m2 = store.source(conn, uid2)
    finally:
        conn.close()
    captured = digest.capture(
        settings, prepared,
        [{"kind": "user", "message_id": uid2, "content": m2["content"], "created_at": m2["created_at"]}],
        {"profile_updates": [
            {"subcategory": "plans", "topic": "取体检报告", "content": "周日去取体检报告",
             "kind": "task", "status": "active", "reason": "明确周末待办", "sources": [uid2]},
            {"ref": "P99", "topic": "不存在的旧条", "content": "非法更新",
             "kind": "task", "status": "active", "sources": [uid2]},
        ]},
    )
    # Manually enqueue the digest job as queued (bypassing batch barrier for unit test)
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        payload = {k: v for k, v in captured.items() if k != "result"}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:partial_1','digest',?,?,?, 'queued','2026-12-30T01:00:00Z','2026-12-30T01:00:00Z')",
            (row["epoch"], store.dumps(payload), json.dumps(captured["result"], ensure_ascii=False)),
        )
        # Mark the message job from uid1 as skipped so claim picks digest:partial_1
        conn.execute("UPDATE daily_user_profile_jobs SET status='skipped' WHERE kind='message'")
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        partial_job = conn.execute("SELECT status, error FROM daily_user_profile_jobs WHERE job_key='digest:partial_1'").fetchone()
        old_repair = conn.execute("SELECT status, error FROM daily_user_profile_jobs WHERE job_key='digest:old_failed'").fetchone()
        evt = conn.execute("SELECT payload FROM daily_events WHERE type='daily.user_profile.maintained' ORDER BY seq DESC LIMIT 1").fetchone()
    finally:
        conn.close()

    assert partial_job["status"] == "done"
    assert "部分写入" in partial_job["error"] and "未知资料短标签" in partial_job["error"]
    # Critical: repair_key MUST remain failed on partial failure!
    assert old_repair["status"] == "failed"
    ev_data = json.loads(evt["payload"])
    assert ev_data["outcome"] == "partial"
    assert ev_data["unresolved_repair_keys"] == ["digest:old_failed"]
    assert len(ev_data["skipped_errors"]) == 1

    # An empty digest pass WITHOUT explicit profile_repairs must NOT clear digest:old_failed
    prepared2 = digest.prepare(settings)
    assert [r["job_key"] for r in prepared2["repairs"]] == ["digest:old_failed"]
    captured2 = digest.capture(
        settings, prepared2,
        [{"kind": "user", "message_id": uid2, "content": m2["content"], "created_at": m2["created_at"]}],
        {"profile_updates": []},
    )
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        payload2 = {k: v for k, v in captured2.items() if k != "result"}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:empty_no_confirm','digest',?,?,?, 'queued','2026-12-30T02:00:00Z','2026-12-30T02:00:00Z')",
            (row["epoch"], store.dumps(payload2), json.dumps(captured2["result"], ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        still_failed = conn.execute("SELECT status FROM daily_user_profile_jobs WHERE job_key='digest:old_failed'").fetchone()
        evt2 = conn.execute("SELECT payload FROM daily_events WHERE type='daily.user_profile.maintained' ORDER BY seq DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert still_failed["status"] == "failed"
    ev2_data = json.loads(evt2["payload"])
    assert ev2_data["outcome"] == "noop"
    assert ev2_data["unresolved_repair_keys"] == ["digest:old_failed"]

    # Explicit no_change confirmation with reason DOES close digest:old_failed
    prepared3 = digest.prepare(settings)
    captured3 = digest.capture(
        settings, prepared3,
        [{"kind": "user", "message_id": uid2, "content": m2["content"], "created_at": m2["created_at"]}],
        {"profile_updates": [], "profile_repairs": [{"ref": "R1", "outcome": "no_change", "reason": "已复核原文无需新增近况"}]},
    )
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        payload3 = {k: v for k, v in captured3.items() if k != "result"}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:explicit_confirm','digest',?,?,?, 'queued','2026-12-30T03:00:00Z','2026-12-30T03:00:00Z')",
            (row["epoch"], store.dumps(payload3), json.dumps(captured3["result"], ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        old_repair3 = conn.execute("SELECT status, error FROM daily_user_profile_jobs WHERE job_key='digest:old_failed'").fetchone()
        evt3 = conn.execute("SELECT payload FROM daily_events WHERE type='daily.user_profile.maintained' ORDER BY seq DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert old_repair3["status"] == "done" and old_repair3["error"] == ""
    ev3_data = json.loads(evt3["payload"])
    assert ev3_data["resolved_repair_keys"] == ["digest:old_failed"]


def test_custom_saved_prompt_takes_precedence_over_builtin_defaults(configured):
    client, settings = configured
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_memory_prompts(key,current_body,current_revision,current_saved_at,last_request_id,last_request_digest) "
            "VALUES('user_profile_rules','CUSTOM_USER_RULES_{{user_name}}','rev_custom_1','2026-12-30T00:00:00Z','req_1','dig_1')"
        )
        row, doc = store.read(conn)
        frozen = prompts.freeze(conn, doc, row, settings, digest=False)
    finally:
        conn.close()
    assert "CUSTOM_USER_RULES_" in frozen["prompt"]
    assert frozen["prompt_versions"]["user_profile_rules"] == "rev_custom_1"
    assert frozen["prompt_versions"]["user_profile_message"].startswith("builtin-")


def test_cross_persona_and_cross_window_shared_background(configured):
    client, settings = configured
    # Persona A creates a shared user item
    uid_a, _ = seed(client, settings, text="下周三要去牙科复诊")
    assert worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"subcategory": "plans", "topic": "牙科复诊", "content": "下周三去牙科复诊",
             "next_step": "周三上午赴诊", "kind": "task", "status": "active",
             "reason": "明确下周医疗安排", "sources": ["U1"]},
        ]),
    )
    # Create second persona and a new conversation window
    p2 = client.post("/api/daily/personas", json={"label": "伙伴乙"}).json()
    c2 = client.post("/api/daily/conversations", json={"persona_id": p2["id"], "title": "新窗口"}).json()
    assert c2["id"]
    # Shared snapshot is immediately visible across personas/windows
    conn = connect(settings.db_path)
    try:
        snap = store.snapshot(conn)
    finally:
        conn.close()
    assert "牙科复诊" in snap["context"]
    assert "周三上午赴诊" in snap["context"]


# --- P1: Active entry continuity guard (audit review closeout) ---

def test_active_entry_wrong_ref_cross_topic_overwrite_is_blocked(configured):
    """Audit reproduction case: active 阳台园艺 must not be overwritten by 共学语法 via wrong ref P1."""
    client, settings = configured
    change(client, "save", {
        "topic": "阳台园艺", "content": "周末给植物换盆",
        "kind": "task", "status": "active",
    })
    seed(client, settings, text="下周开始每天一起共学语法吧")
    # Model wrongly targets P1 while keeping old topic and replacing content/next_step with a new topic
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法",
             "next_step": "周一上课", "kind": "task", "status": "active", "sources": ["U1"]},
        ]),
    )
    assert ok is False
    view = client.get(URL).json()
    assert len(view["items"]) == 1
    assert view["items"][0]["topic"] == "阳台园艺"
    assert view["items"][0]["content"] == "周末给植物换盆"

    # Even with a rubber-stamp continuity stub ("继续"), unrelated rewrite is still blocked
    seed(client, settings, text="顺便报了个语法班")
    ok2 = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "阳台园艺", "content": "报了新的语法班",
             "next_step": "周一上课", "kind": "task", "status": "active",
             "continuity": "继续", "sources": ["U1"]},
        ]),
    )
    assert ok2 is False
    assert client.get(URL).json()["items"][0]["content"] == "周末给植物换盆"


def test_active_entry_wrong_ref_skipped_while_other_valid_update_succeeds(configured):
    client, settings = configured
    change(client, "save", {
        "topic": "阳台园艺", "content": "周末给植物换盆",
        "kind": "task", "status": "active",
    })
    seed(client, settings, text="下周每天共学语法，另外周六去买花盆")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            # Bad cross-topic overwrite on P1 (no continuity basis)
            {"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法",
             "next_step": "周一上课", "kind": "task", "status": "active", "sources": ["U1"]},
            # Valid new item in the same batch
            {"subcategory": "plans", "topic": "共同学习语法", "content": "下周每天共学语法",
             "next_step": "周一上课", "kind": "task", "status": "active",
             "reason": "明确新学习计划", "sources": ["U1"]},
        ]),
    )
    assert ok is True
    view = client.get(URL).json()
    by_topic = {it["topic"]: it for it in view["items"]}
    assert by_topic["阳台园艺"]["content"] == "周末给植物换盆"
    assert by_topic["共同学习语法"]["content"] == "下周每天共学语法"
    assert "部分写入" in view["jobs"][0]["error"]


def test_same_matter_natural_evolution_rename_and_stage_transitions_allowed(configured):
    client, settings = configured
    # 1. Reasonable rename with shared topic anchor / continuity
    change(client, "save", {
        "topic": "前端优化", "content": "整理页面间距与排版",
        "kind": "project", "status": "active",
    })
    seed(client, settings, text="页面间距调好了，准备继续打包PWA")
    assert worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "前端排版与PWA打包", "content": "页面间距已调整，推进打包PWA",
             "next_step": "验证PWA安装", "kind": "project", "status": "active",
             "continuity": "同一前端优化项目进入打包阶段", "sources": ["U1"]},
        ]),
    )
    view = client.get(URL).json()
    assert view["items"][0]["topic"] == "前端排版与PWA打包"
    assert view["items"][0]["status"] == "active"

    # 2. Medicine pickup -> course continuation (continues=True)
    change(client, "save", {
        "topic": "医院拿药", "content": "今天去医院拿药",
        "kind": "task", "status": "active",
    })
    seed(client, settings, text="药拿到了，接下来连吃五天")
    med_ref = next(
        k for k, v in jobs.claim(settings)["payload"]["frozen"]["refs"].items()
        if v["topic"] == "医院拿药"
    )
    # Release claim by resetting job to queued so run_once can process it cleanly
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_user_profile_jobs SET status='queued', lease_token=NULL, lease_until=NULL WHERE status='running'")
        conn.commit()
    finally:
        conn.close()
    assert worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": med_ref, "topic": "按疗程服药", "content": "已拿到药，接下来连吃五天",
             "next_step": "按时服药五天", "kind": "project", "status": "active",
             "continues": True, "continuity": "拿药完成后接续服药疗程", "sources": ["U1"]},
        ]),
    )
    view2 = client.get(URL).json()
    by_topic = {it["topic"]: it for it in view2["items"]}
    assert by_topic["按疗程服药"]["status"] == "active"


# --- P2: Per-item repair confirmation, scope guard, and fair rotation ---

def test_repair_items_confirmed_independently_and_out_of_scope_refs_ignored(configured):
    client, settings = configured
    u1, cid = seed(client, settings, text="下周一去复查眼睛", enqueue=False)
    u2, _ = seed(client, settings, cid=cid, text="今天天气不错", enqueue=False)
    u3, _ = seed(client, settings, cid=cid, text="下周三可能要出差", enqueue=False)
    u4, _ = seed(client, settings, cid=cid, text="顺便整理下背包", enqueue=False)

    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        for idx, (jk, uid, ts) in enumerate([
            ("digest:rep_1", u1, "2026-12-29T01:00:00Z"),
            ("digest:rep_2", u2, "2026-12-29T02:00:00Z"),
            ("digest:rep_3", u3, "2026-12-29T03:00:00Z"),
        ], 1):
            ev = store.source(conn, uid)
            conn.execute(
                "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
                "VALUES(?,'digest',?,?,'failed','失败',?,?)",
                (jk, row["epoch"], store.dumps({"evidence": {uid: ev}}), ts, ts),
            )
        m4 = store.source(conn, u4)
        conn.commit()
    finally:
        conn.close()

    prepared = digest.prepare(settings)
    assert [r["job_key"] for r in prepared["repairs"]] == ["digest:rep_1", "digest:rep_2", "digest:rep_3"]

    # R1: updated with actual applied update citing u1 -> should close
    # R2: no_change with reason -> should close
    # R3: claims updated WITHOUT applying any update citing u3 -> must stay failed!
    # R99: out-of-scope ref -> must be ignored!
    captured = digest.capture(
        settings, prepared,
        [{"kind": "user", "message_id": u4, "content": m4["content"], "created_at": m4["created_at"]}],
        {
            "profile_updates": [
                {"subcategory": "plans", "topic": "眼科复查", "content": "下周一去复查眼睛",
                 "kind": "task", "status": "active", "reason": "明确下周医疗安排", "sources": [u1]},
            ],
            "profile_repairs": [
                {"ref": "R1", "outcome": "updated", "sources": [u1], "reason": "已补建眼科复查待办"},
                {"ref": "R2", "outcome": "no_change", "reason": "仅聊天气无需记录"},
                {"ref": "R3", "outcome": "updated", "reason": "声称已更新但实际未写"},
                {"ref": "R99", "outcome": "no_change", "reason": "越界引用"},
            ],
        },
    )
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        payload = {k: v for k, v in captured.items() if k != "result"}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:batch_multi','digest',?,?,?,'queued','2026-12-30T01:00:00Z','2026-12-30T01:00:00Z')",
            (row["epoch"], store.dumps(payload), json.dumps(captured["result"], ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st = {
            r["job_key"]: r["status"]
            for r in conn.execute("SELECT job_key, status FROM daily_user_profile_jobs WHERE job_key LIKE 'digest:rep_%'")
        }
        evt = json.loads(
            conn.execute("SELECT payload FROM daily_events WHERE type='daily.user_profile.maintained' ORDER BY seq DESC LIMIT 1").fetchone()["payload"]
        )
    finally:
        conn.close()

    assert st == {"digest:rep_1": "done", "digest:rep_2": "done", "digest:rep_3": "failed"}
    assert set(evt["resolved_repair_keys"]) == {"digest:rep_1", "digest:rep_2"}
    assert evt["unresolved_repair_keys"] == ["digest:rep_3"]
    assert evt["ignored_repair_refs"] == ["R99"]


def test_unresolved_repairs_rotate_fairly_so_fifth_repair_is_not_starved(configured):
    client, settings = configured
    uids = []
    cid = None
    for i in range(6):
        uid, cid = seed(client, settings, cid=cid, text=f"待补修消息{i}", enqueue=False)
        uids.append(uid)

    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        for i in range(5):
            ev = store.source(conn, uids[i])
            ts = f"2026-12-28T0{i}:00:00Z"
            conn.execute(
                "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
                "VALUES(?,'digest',?,?,'failed','失败',?,?)",
                (f"digest:fair_{i+1}", row["epoch"], store.dumps({"evidence": {uids[i]: ev}}), ts, ts),
            )
        m5 = store.source(conn, uids[5])
        conn.commit()
    finally:
        conn.close()

    # First prepare picks fair_1..fair_4
    prep1 = digest.prepare(settings)
    assert [r["job_key"] for r in prep1["repairs"]] == [f"digest:fair_{i}" for i in (1, 2, 3, 4)]
    cap1 = digest.capture(
        settings, prep1,
        [{"kind": "user", "message_id": uids[5], "content": m5["content"], "created_at": m5["created_at"]}],
        {"profile_updates": [], "profile_repairs": []},
    )
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        p1 = {k: v for k, v in cap1.items() if k != "result"}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:fair_run1','digest',?,?,?,'queued','2026-12-30T01:00:00Z','2026-12-30T01:00:00Z')",
            (row["epoch"], store.dumps(p1), json.dumps(cap1["result"], ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True

    # Next prepare must put fair_5 first because fair_1..fair_4 rotated their updated_at
    prep2 = digest.prepare(settings)
    assert prep2["repairs"][0]["job_key"] == "digest:fair_5"


# --- P1 closeout round 2: structural continuity boundary cases (#1-#10) ---

@pytest.mark.parametrize("bad_patch,label", [
    ({"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法", "kind": "task", "status": "active", "sources": ["U1"]},
     "omit_next_step_inherits_old"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法", "next_step": "周末去花市", "kind": "task", "status": "active", "sources": ["U1"]},
     "repeat_old_next_step"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "周末一起学英语", "kind": "task", "status": "active", "sources": ["U1"]},
     "shared_common_word_weekend"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "伙伴甲和用户准备看电影", "kind": "task", "status": "active", "sources": ["U1"]},
     "shared_names_only"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法", "continues": True, "kind": "task", "status": "active", "sources": ["U1"]},
     "continues_true_alone"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法", "continuity": "阳台园艺", "kind": "task", "status": "active", "sources": ["U1"]},
     "hollow_title_echo_continuity"),
    ({"ref": "P1", "topic": "阳台园艺", "content": "下周每天共学语法", "continuity": "下周每天共学语法", "kind": "task", "status": "active", "sources": ["U1"]},
     "hollow_content_echo_continuity"),
])
def test_p1_structural_continuity_blocks_cross_topic_bypasses(configured, bad_patch, label):
    client, settings = configured
    change(client, "save", {
        "topic": "阳台园艺", "content": "周末给植物换盆",
        "next_step": "周末去花市", "kind": "task", "status": "active",
    })
    seed(client, settings, text="聊到别的新安排")
    ok = worker.run_once(settings, request_model=lambda *a: response([bad_patch]))
    assert ok is False, label
    item0 = client.get(URL).json()["items"][0]
    assert item0["topic"] == "阳台园艺" and item0["content"] == "周末给植物换盆" and item0["next_step"] == "周末去花市"


def test_p1_shared_common_word_currently_does_not_bypass_continuity(configured):
    """Reproduces historical task 821 shape: return trip rewritten to reading room sharing only '目前'."""
    client, settings = configured
    change(client, "save", {
        "topic": "返程高铁安排", "content": "目前准备周日坐车返程",
        "next_step": "提前一小时到站", "kind": "task", "status": "active",
    })
    seed(client, settings, text="读书室这边进度挺顺利")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "返程高铁安排", "content": "目前读书室已经搭好了",
             "continues": True, "kind": "task", "status": "active", "sources": ["U1"]},
        ]),
    )
    assert ok is False
    item0 = client.get(URL).json()["items"][0]
    assert item0["content"] == "目前准备周日坐车返程"


def test_p1_reworded_same_project_zero_char_overlap_allowed_with_continuity(configured):
    client, settings = configured
    change(client, "save", {
        "topic": "前端优化", "content": "整理页面间距",
        "kind": "project", "status": "active",
    })
    seed(client, settings, text="现在转去完善UI组件规范了")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "完善UI组件规范", "content": "完善UI组件规范",
             "next_step": "梳理字号与间距", "kind": "project", "status": "active",
             "continuity": "原布局调整推进到统一设计规范阶段", "sources": ["U1"]},
        ]),
    )
    assert ok is True
    item0 = client.get(URL).json()["items"][0]
    assert item0["topic"] == "完善UI组件规范" and item0["content"] == "完善UI组件规范"


def test_p1_legitimate_done_and_cancelled_require_no_continuity(configured):
    client, settings = configured
    change(client, "save", {"topic": "任务甲", "content": "准备办理甲事项", "next_step": "预约窗口", "kind": "task", "status": "active"})
    change(client, "save", {"topic": "任务乙", "content": "准备办理乙事项", "next_step": "提交申请", "kind": "task", "status": "active"})
    seed(client, settings, text="甲办完了，乙不办了")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "topic": "任务甲", "content": "甲事项已办完", "kind": "task", "status": "done", "sources": ["U1"]},
            {"ref": "P2", "topic": "任务乙", "content": "乙事项已取消", "kind": "task", "status": "cancelled", "sources": ["U1"]},
        ]),
    )
    assert ok is True
    by_topic = {it["topic"]: it for it in client.get(URL).json()["items"]}
    assert by_topic["任务甲"]["status"] == "done" and by_topic["任务甲"]["next_step"] == ""
    assert by_topic["任务乙"]["status"] == "cancelled" and by_topic["任务乙"]["next_step"] == ""


# --- P2 closeout round 2: evidence separation, stale queue unblocking, batching & dedup (#11-#24) ---

def _enqueue_staged_digest(settings, batch_id, captured, *, status="queued", updated_at="2026-12-30T01:00:00Z"):
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        payload = {k: v for k, v in captured.items() if k not in ("result", "invalid_repair_keys")}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES(?,'digest',?,?,?,?,?,?)",
            (f"digest:{batch_id}", row["epoch"], store.dumps(payload),
             json.dumps(captured["result"], ensure_ascii=False), status, updated_at, updated_at),
        )
        conn.commit()
    finally:
        conn.close()


def test_p2_legacy_mixed_evidence_blocks_bulk_closure_on_shared_source(configured):
    """Reproduces prod 934/965/966 shape: 1 shared source applied must close ONLY 934, not 965/966."""
    client, settings = configured
    uids, cid = [], None
    for i in range(113):
        uid, cid = seed(client, settings, cid=cid, text=f"合成消息{i}", enqueue=False)
        uids.append(uid)
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        shared = {uids[i]: store.source(conn, uids[i]) for i in range(87)}
        ev965 = {**shared, **{uids[i]: store.source(conn, uids[i]) for i in range(87, 100)}}
        ev966 = {**shared, **{uids[i]: store.source(conn, uids[i]) for i in range(100, 113)}}
        for jk, ev, rkeys, ts in [
            ("digest:b934", shared, [], "2026-12-28T01:00:00Z"),
            ("digest:b965", ev965, ["digest:b934"], "2026-12-28T02:00:00Z"),
            ("digest:b966", ev966, ["digest:b934"], "2026-12-28T03:00:00Z"),
        ]:
            conn.execute(
                "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
                "VALUES(?,'digest',?,?,'failed','err',?,?)",
                (jk, row["epoch"], store.dumps({"evidence": ev, "repair_keys": rkeys}), ts, ts),
            )
        conn.commit()
    finally:
        conn.close()

    # Measure SQL queries and prompt deduplication in prepare()
    sql_counts = {"total": 0, "source_selects": 0}
    orig_connect = digest.connect
    def traced(path):
        c = orig_connect(path)
        def cb(stmt):
            sql_counts["total"] += 1
            if "daily_visible_inputs" in stmt:
                sql_counts["source_selects"] += 1
        c.set_trace_callback(cb)
        return c
    digest.connect = traced
    try:
        prep = digest.prepare(settings)
    finally:
        digest.connect = orig_connect
    # Batched fetch must issue O(1) source queries (far below 287)
    assert sql_counts["source_selects"] <= 3
    prompt = prep["frozen"]["prompt"]
    # Each shared message body appears ONCE in deduplicated messages section
    assert prompt.count("合成消息0") == 1
    assert prompt.count("合成消息86") == 1

    # Capture a new batch whose only applied update cites shared uids[0]
    u_new, _ = seed(client, settings, cid=cid, text="新批次消息", enqueue=False)
    conn = connect(settings.db_path)
    try:
        m_new = store.source(conn, u_new)
    finally:
        conn.close()
    captured = digest.capture(
        settings, prep,
        [{"kind": "user", "message_id": u_new, "content": m_new["content"], "created_at": m_new["created_at"]}],
        {
            "profile_updates": [
                {"subcategory": "plans", "topic": "共享来源事项", "content": "周末去复查",
                 "kind": "task", "status": "active", "reason": "明确新安排", "sources": [uids[0]]},
            ],
            "profile_repairs": [
                {"ref": "R1", "outcome": "updated", "sources": [uids[0]], "reason": "已补建shared事项"},
                {"ref": "R2", "outcome": "updated", "sources": [uids[0]], "reason": "误用shared来源试图清账"},
                {"ref": "R3", "outcome": "updated", "sources": [uids[0]], "reason": "误用shared来源试图清账"},
            ],
        },
    )
    # New batch own evidence must NOT absorb inherited repair messages!
    assert list(captured["evidence"].keys()) == [u_new]
    assert uids[0] in captured["repair_evidence"]
    _enqueue_staged_digest(settings, "b_new", captured)

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        statuses = {
            r["job_key"]: r["status"]
            for r in conn.execute("SELECT job_key, status FROM daily_user_profile_jobs WHERE job_key IN ('digest:b934','digest:b965','digest:b966')")
        }
    finally:
        conn.close()
    # ONLY b934 closes; b965 & b966 have exclusive unverified messages so they MUST remain failed!
    assert statuses == {"digest:b934": "done", "digest:b965": "failed", "digest:b966": "failed"}


def test_p2_common_fact_shared_by_clean_tasks_and_no_snowball_growth(configured):
    client, settings = configured
    u_shared, cid = seed(client, settings, text="周五去办证件", enqueue=False)
    u_b1, _ = seed(client, settings, cid=cid, text="批次一消息", enqueue=False)
    u_b2, _ = seed(client, settings, cid=cid, text="批次二消息", enqueue=False)
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        ev_s = store.source(conn, u_shared)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
            "VALUES('digest:clean_a','digest',?,?,'failed','err','2026-12-28T01:00:00Z','2026-12-28T01:00:00Z')",
            (row["epoch"], store.dumps({"evidence": {u_shared: ev_s}})),
        )
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
            "VALUES('digest:clean_b','digest',?,?,'failed','err','2026-12-28T02:00:00Z','2026-12-28T02:00:00Z')",
            (row["epoch"], store.dumps({"evidence": {u_shared: ev_s}})),
        )
        mb1 = store.source(conn, u_b1)
        mb2 = store.source(conn, u_b2)
        conn.commit()
    finally:
        conn.close()

    # Round 1: fails -> own evidence must stay strictly [u_b1] (no snowballing u_shared!)
    prep1 = digest.prepare(settings)
    cap1 = digest.capture(
        settings, prep1,
        [{"kind": "user", "message_id": u_b1, "content": mb1["content"], "created_at": mb1["created_at"]}],
        {"profile_updates": [], "profile_repairs": []},
    )
    assert list(cap1["evidence"].keys()) == [u_b1]
    assert u_shared in cap1["repair_evidence"]
    _enqueue_staged_digest(settings, "snow1", cap1, status="failed", updated_at="2026-12-28T03:00:00Z")

    # Round 2: picks up clean_a & clean_b; both cleanly close with explicit per-item sources + reason
    prep2 = digest.prepare(settings)
    cap2 = digest.capture(
        settings, prep2,
        [{"kind": "user", "message_id": u_b2, "content": mb2["content"], "created_at": mb2["created_at"]}],
        {
            "profile_updates": [
                {"subcategory": "plans", "topic": "办理证件", "content": "周五去办证件",
                 "kind": "task", "status": "active", "reason": "明确周末待办", "sources": [u_shared]},
            ],
            "profile_repairs": [
                {"ref": "R1", "outcome": "updated", "sources": [u_shared], "reason": "已补建办证件待办"},
                {"ref": "R2", "outcome": "updated", "sources": [u_shared], "reason": "同一办证件事项已写入"},
            ],
        },
    )
    assert list(cap2["evidence"].keys()) == [u_b2]
    _enqueue_staged_digest(settings, "snow2", cap2, status="queued", updated_at="2026-12-29T01:00:00Z")
    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st = {
            r["job_key"]: r["status"]
            for r in conn.execute("SELECT job_key, status FROM daily_user_profile_jobs WHERE job_key IN ('digest:clean_a','digest:clean_b','digest:snow1')")
        }
    finally:
        conn.close()
    assert st["digest:clean_a"] == "done" and st["digest:clean_b"] == "done" and st["digest:snow1"] == "failed"


def test_p2_merge_inheriting_old_sources_does_not_mark_repair_updated(configured):
    client, settings = configured
    u_old, cid = seed(client, settings, text="老的整理消息", enqueue=False)
    u_other, _ = seed(client, settings, cid=cid, text="其他消息", enqueue=False)
    change(client, "save", {"topic": "老事项一", "content": "正在推进甲", "kind": "project", "status": "active"})
    change(client, "save", {"topic": "老事项二", "content": "正在推进乙", "kind": "project", "status": "active"})
    conn = connect(settings.db_path)
    try:
        row, doc = store.read(conn)
        for e in doc["entries"].values():
            e["sources"] = [u_old]
        store.write(conn, row, doc)
        ev_old = store.source(conn, u_old)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
            "VALUES('digest:merge_rep','digest',?,?,'failed','err','2026-12-28T01:00:00Z','2026-12-28T01:00:00Z')",
            (row["epoch"], store.dumps({"evidence": {u_old: ev_old}})),
        )
        m_other = store.source(conn, u_other)
        conn.commit()
    finally:
        conn.close()

    prep = digest.prepare(settings)
    refs = prep["frozen"]["refs"]
    r1 = next(k for k, v in refs.items() if v["topic"] == "老事项一")
    r2 = next(k for k, v in refs.items() if v["topic"] == "老事项二")
    cap = digest.capture(
        settings, prep,
        [{"kind": "user", "message_id": u_other, "content": m_other["content"], "created_at": m_other["created_at"]}],
        {
            # Consolidation merge without citing sources inherits old['sources']=[u_old], must NOT count as newly applied!
            "profile_updates": [
                {"ref": r1, "merge_from": [r2], "topic": "老事项合集", "content": "合并推进甲乙",
                 "kind": "project", "status": "active"},
            ],
            "profile_repairs": [
                {"ref": "R1", "outcome": "updated", "sources": [u_old], "reason": "声称已合并更新"},
            ],
        },
    )
    _enqueue_staged_digest(settings, "merge_run", cap)
    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st = conn.execute("SELECT status FROM daily_user_profile_jobs WHERE job_key='digest:merge_rep'").fetchone()["status"]
    finally:
        conn.close()
    assert st == "failed"


def test_p2_four_stale_repairs_do_not_starve_fifth_valid_repair(configured):
    client, settings = configured
    uids, cid = [], None
    for i in range(6):
        uid, cid = seed(client, settings, cid=cid, text=f"队列消息{i}", enqueue=False)
        uids.append(uid)

    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        for i in range(5):
            ev = store.source(conn, uids[i])
            ts = f"2026-12-28T0{i}:00:00Z"
            conn.execute(
                "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
                "VALUES(?,'digest',?,?,'failed','err',?,?)",
                (f"digest:q_{i+1}", row["epoch"], store.dumps({"evidence": {uids[i]: ev}}), ts, ts),
            )
        # Invalidate first 4 sources after snapshotting them into the failed jobs
        for i in range(4):
            conn.execute("UPDATE daily_source_messages SET content=? WHERE id=?", (f"已修改{i}", uids[i]))
        m5 = store.source(conn, uids[5])
        conn.commit()
    finally:
        conn.close()

    # prepare() is read-only yet MUST skip stale 1..4 and select valid q_5!
    prep = digest.prepare(settings)
    assert [r["job_key"] for r in prep["repairs"]] == ["digest:q_5"]
    assert set(prep["invalid_repair_keys"]) == {f"digest:q_{i}" for i in (1, 2, 3, 4)}

    cap = digest.capture(
        settings, prep,
        [{"kind": "user", "message_id": uids[5], "content": m5["content"], "created_at": m5["created_at"]}],
        {"profile_updates": [], "profile_repairs": [{"ref": "R1", "outcome": "superseded", "reason": "后续进展已覆盖旧事项"}]},
    )
    conn = connect(settings.db_path)
    try:
        conv_row = conn.execute("SELECT id, persona_id FROM daily_conversations WHERE id=?", (cid,)).fetchone()
        conn.execute(
            "INSERT INTO daily_distillations("
            "id,operation_id,conversation_id,persona_id,status,retain_count,trigger_source,"
            "pending_before,remainder_messages,first_turn_seq,last_turn_seq,message_count,"
            "char_count,digest,scope_json,created_at,updated_at,finished_at"
            ") VALUES('stage_stale_cleanup','op_stale_cleanup',?,?,'succeeded',40,'manual',"
            "1,0,1,1,1,10,'dig_stale','[]','2026-12-30T01:00:00Z','2026-12-30T01:00:00Z','2026-12-30T01:00:00Z')",
            (conv_row["id"], conv_row["persona_id"]),
        )
        # stage() inside write transaction marks the 4 confirmed-stale jobs skipped
        digest.stage(conn, "stage_stale_cleanup", cap)
        conn.execute("UPDATE daily_user_profile_jobs SET status='queued' WHERE job_key='digest:stage_stale_cleanup'")
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st = {
            r["job_key"]: (r["status"], r["error"])
            for r in conn.execute("SELECT job_key, status, error FROM daily_user_profile_jobs WHERE job_key LIKE 'digest:q_%'")
        }
    finally:
        conn.close()
    for i in (1, 2, 3, 4):
        assert st[f"digest:q_{i}"] == ("skipped", "真实来源已变化")
    assert st["digest:q_5"][0] == "done"


def test_p2_legacy_repair_keys_only_payload_compatible_and_source_edited_after_prepare(configured):
    client, settings = configured
    u1, cid = seed(client, settings, text="旧格式待修消息", enqueue=False)
    u2, _ = seed(client, settings, cid=cid, text="当前批消息", enqueue=False)
    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        ev1 = store.source(conn, u1)
        ev2 = store.source(conn, u2)
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
            "VALUES('digest:leg_1','digest',?,?,'failed','err','2026-12-28T01:00:00Z','2026-12-28T01:00:00Z')",
            (row["epoch"], store.dumps({"evidence": {u1: ev1}})),
        )
        frozen = prompts.freeze(conn, {"entries": {}, "current_state": None}, row, settings, digest=True)
        # Legacy payload shape: only repair_keys (no repairs list, no repair_evidence)
        leg_payload = {"evidence": {u2: ev2}, "frozen": frozen, "repair_keys": ["digest:leg_1"]}
        leg_result = {"parsed": {"profile_updates": [], "profile_repairs": [{"ref": "R1", "outcome": "no_change", "reason": "旧任务复核无需更新"}]}, "usage": {}}
        conn.execute(
            "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,result_json,status,created_at,updated_at) "
            "VALUES('digest:leg_parent','digest',?,?,?,'queued','2026-12-29T01:00:00Z','2026-12-29T01:00:00Z')",
            (row["epoch"], store.dumps(leg_payload), json.dumps(leg_result, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()

    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT status FROM daily_user_profile_jobs WHERE job_key='digest:leg_1'").fetchone()["status"] == "done"
    finally:
        conn.close()

    # Now verify editing own source between prepare() and apply_result() skips safely
    u3, _ = seed(client, settings, cid=cid, text="将被修改的消息", enqueue=False)
    conn = connect(settings.db_path)
    try:
        m3 = store.source(conn, u3)
    finally:
        conn.close()
    prep = digest.prepare(settings)
    cap = digest.capture(
        settings, prep,
        [{"kind": "user", "message_id": u3, "content": m3["content"], "created_at": m3["created_at"]}],
        {"profile_updates": [{"subcategory": "plans", "topic": "过期来源", "content": "不应写入", "kind": "task", "status": "active", "reason": "测试", "sources": [u3]}]},
    )
    _enqueue_staged_digest(settings, "edited_after_prep", cap)
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_source_messages SET content='正文已被修改' WHERE id=?", (u3,))
        conn.commit()
    finally:
        conn.close()
    assert worker.run_once(settings) is False
    conn = connect(settings.db_path)
    try:
        st = conn.execute("SELECT status FROM daily_user_profile_jobs WHERE job_key='digest:edited_after_prep'").fetchone()["status"]
    finally:
        conn.close()
    assert st == "skipped"


# --- Final 2 edge-case closeout regressions ---

def test_p1_self_merge_from_does_not_bypass_active_continuity(configured):
    client, settings = configured
    change(client, "save", {
        "key": "a_garden", "topic": "阳台园艺", "content": "周末给植物换盆",
        "next_step": "周末去花市", "kind": "task", "status": "active",
    })
    seed(client, settings, text="下周开始每天共学语法")
    ok = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "merge_from": ["P1"], "topic": "阳台园艺",
             "content": "下周每天共学语法", "next_step": "周一上课",
             "kind": "task", "status": "active", "sources": ["U1"]},
        ]),
    )
    assert ok is False
    items = client.get(URL).json()["items"]
    assert len(items) == 1
    assert items[0]["topic"] == "阳台园艺"
    assert items[0]["content"] == "周末给植物换盆"
    assert items[0]["next_step"] == "周末去花市"

    # Clear queued retry from the rejected first job, then verify legitimate multi-item merge
    # (even with self also listed in merge_from) still succeeds and absorbs P2.
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE daily_user_profile_jobs SET status='skipped' WHERE status IN ('queued','failed')")
        conn.commit()
    finally:
        conn.close()
    change(client, "save", {
        "key": "b_pot", "topic": "花盆采购", "content": "顺便买两个陶土花盆",
        "kind": "project", "status": "active",
    })
    seed(client, settings, text="花盆和换盆合到一条跟进")
    ok_merge = worker.run_once(
        settings,
        request_model=lambda *a: response([
            {"ref": "P1", "merge_from": ["P1", "P2"], "topic": "阳台园艺与花盆采购",
             "content": "周末给植物换盆并采购两个陶土花盆", "next_step": "周末去花市",
             "kind": "task", "status": "active", "sources": ["U1"]},
        ]),
    )
    assert ok_merge is True
    merged_items = client.get(URL).json()["items"]
    assert len(merged_items) == 1
    assert merged_items[0]["topic"] == "阳台园艺与花盆采购"
    assert "陶土花盆" in merged_items[0]["content"]


def test_p2_non_string_repair_reason_rejected_across_no_change_superseded_and_shared_updated(configured):
    client, settings = configured
    u_shared, cid = seed(client, settings, text="周五去办证件", enqueue=False)
    u_a, _ = seed(client, settings, cid=cid, text="今天聊了天气", enqueue=False)
    u_b, _ = seed(client, settings, cid=cid, text="旧计划已经被覆盖", enqueue=False)
    u_cur, _ = seed(client, settings, cid=cid, text="本批新消息", enqueue=False)

    conn = connect(settings.db_path)
    try:
        row, _ = store.read(conn)
        ev_s = store.source(conn, u_shared)
        ev_a = store.source(conn, u_a)
        ev_b = store.source(conn, u_b)
        for jk, ev, ts in [
            ("digest:ns_nc", {u_a: ev_a}, "2026-12-28T01:00:00Z"),
            ("digest:ns_sup", {u_b: ev_b}, "2026-12-28T02:00:00Z"),
            ("digest:ns_sh1", {u_shared: ev_s}, "2026-12-28T03:00:00Z"),
            ("digest:ns_sh2", {u_shared: ev_s}, "2026-12-28T04:00:00Z"),
        ]:
            conn.execute(
                "INSERT INTO daily_user_profile_jobs(job_key,kind,epoch,payload,status,error,created_at,updated_at) "
                "VALUES(?,'digest',?,?,'failed','err',?,?)",
                (jk, row["epoch"], store.dumps({"evidence": ev}), ts, ts),
            )
        m_cur = store.source(conn, u_cur)
        conn.commit()
    finally:
        conn.close()

    # Pass 1: non-string reasons must NOT close any of the 4 failed digest jobs.
    prep1 = digest.prepare(settings)
    assert [r["job_key"] for r in prep1["repairs"]] == ["digest:ns_nc", "digest:ns_sup", "digest:ns_sh1", "digest:ns_sh2"]
    cap1 = digest.capture(
        settings, prep1,
        [{"kind": "user", "message_id": u_cur, "content": m_cur["content"], "created_at": m_cur["created_at"]}],
        {
            "profile_updates": [
                {"subcategory": "plans", "topic": "办理证件", "content": "周五去办证件",
                 "kind": "task", "status": "active", "reason": "明确待办", "sources": [u_shared]},
            ],
            "profile_repairs": [
                {"ref": "R1", "outcome": "no_change", "reason": True},
                {"ref": "R2", "outcome": "superseded", "reason": 1234},
                {"ref": "R3", "outcome": "updated", "sources": [u_shared], "reason": True},
                {"ref": "R4", "outcome": "updated", "sources": [u_shared], "reason": ["ok"]},
            ],
        },
    )
    _enqueue_staged_digest(settings, "ns_run1", cap1, status="queued", updated_at="2026-12-29T01:00:00Z")
    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st1 = {
            r["job_key"]: r["status"]
            for r in conn.execute("SELECT job_key, status FROM daily_user_profile_jobs WHERE job_key LIKE 'digest:ns_%' AND job_key != 'digest:ns_run1'")
        }
    finally:
        conn.close()
    assert st1 == {
        "digest:ns_nc": "failed",
        "digest:ns_sup": "failed",
        "digest:ns_sh1": "failed",
        "digest:ns_sh2": "failed",
    }

    # Pass 2: valid string reasons cleanly close all 4 jobs.
    prep2 = digest.prepare(settings)
    by_jk = {r["job_key"]: r["ref"] for r in prep2["repairs"]}
    doc_ref = next(k for k, v in prep2["frozen"]["refs"].items() if v["topic"] == "办理证件")
    cap2 = digest.capture(
        settings, prep2,
        [{"kind": "user", "message_id": u_cur, "content": m_cur["content"], "created_at": m_cur["created_at"]}],
        {
            "profile_updates": [
                {"ref": doc_ref, "subcategory": "plans", "topic": "办理证件", "content": "周五下午去办证件",
                 "kind": "task", "status": "active", "continuity": "补充办证件时间窗口", "sources": [u_shared]},
            ],
            "profile_repairs": [
                {"ref": by_jk["digest:ns_nc"], "outcome": "no_change", "reason": "仅闲聊天气无需新增"},
                {"ref": by_jk["digest:ns_sup"], "outcome": "superseded", "reason": "已被后续进展覆盖"},
                {"ref": by_jk["digest:ns_sh1"], "outcome": "updated", "sources": [u_shared], "reason": "已更新办证件时间"},
                {"ref": by_jk["digest:ns_sh2"], "outcome": "updated", "sources": [u_shared], "reason": "同一办证件事项已写入"},
            ],
        },
    )
    _enqueue_staged_digest(settings, "ns_run2", cap2, status="queued", updated_at="2026-12-29T02:00:00Z")
    assert worker.run_once(settings) is True
    conn = connect(settings.db_path)
    try:
        st2 = {
            r["job_key"]: r["status"]
            for r in conn.execute("SELECT job_key, status FROM daily_user_profile_jobs WHERE job_key IN ('digest:ns_nc','digest:ns_sup','digest:ns_sh1','digest:ns_sh2')")
        }
    finally:
        conn.close()
    assert st2 == {
        "digest:ns_nc": "done",
        "digest:ns_sup": "done",
        "digest:ns_sh1": "done",
        "digest:ns_sh2": "done",
    }
