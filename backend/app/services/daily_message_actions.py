"""Message identity, visibility and transactional changes on the existing turn."""
import hashlib
import json
from contextlib import closing

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest
from . import daily_assets, daily_user_profile_store


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def fingerprint(m):
    return digest([m["id"], m["role"], m["content"], [a["asset_id"] for a in m.get("assets", [])]])


def target(conn, cid, ref):
    from .daily_message_history import _HISTORY, with_assets
    row = conn.execute(_HISTORY + "SELECT * FROM history WHERE id=? AND role=?",
                       (cid, cid, ref["id"], ref["role"])).fetchone()
    if row:
        message, = with_assets(conn, [dict(row)])
        if fingerprint(message) == ref["fingerprint"]:
            return message
    raise Conflict("原消息已不可用，请刷新会话")


def quote(conn, cid, turn_id, limit):
    row = conn.execute("SELECT target_id AS id,role,fingerprint FROM daily_message_quotes WHERE turn_id=?",
                       (turn_id,)).fetchone()
    if not row:
        return None
    try:
        m = target(conn, cid, row)
    except Conflict:
        return {"unavailable": True}
    return {**dict(row), "preview": m["content"][:limit] or "［附件］", "truncated": len(m["content"]) > limit}


def latest(conn, cid):
    return conn.execute("SELECT * FROM daily_turns WHERE conversation_id=? ORDER BY seq DESC,rowid DESC LIMIT 1",
                        (cid,)).fetchone()


def version(conn, turn, *, saving=False):
    rows = conn.execute("SELECT content FROM daily_source_messages WHERE turn_id=? UNION ALL "
                        "SELECT content FROM daily_messages WHERE turn_id=?", (turn["id"], turn["id"]))
    assets = [a["asset_id"] for a in daily_assets.assets_for_turn(conn, turn["id"])]
    return digest([turn["id"], turn["attempt_count"] - int(saving), turn["topic_ids"], assets, *[r[0] for r in rows]])


def _is_invitation(conn, turn):
    return bool(turn and conn.execute(
        "SELECT 1 FROM daily_source_messages WHERE turn_id=? AND origin IN ('reading_invitation','reading_invitation_wake')",
        (turn["id"],),
    ).fetchone())


def blocked(conn, turn, *, deleting=False, saving=False):
    cid, tid = turn["conversation_id"], turn["id"]
    if conn.execute("SELECT 1 FROM daily_conversations WHERE id=? AND archived_at IS NOT NULL", (cid,)).fetchone():
        return "会话已归档"
    if not saving and conn.execute("SELECT 1 FROM daily_turns WHERE conversation_id=? AND status='pending'", (cid,)).fetchone():
        return "会话正在生成，请稍后再试"
    rows = conn.execute("SELECT * FROM daily_tool_approvals WHERE turn_id=? AND status IN ('pending','approved') "
                        "AND resumed_attempt_id IS NULL", (tid,)).fetchall()
    if rows:
        from .daily_approval_resume import eligibility_bulk
        if any(v["category"] in ("approvable", "resumable") for v in eligibility_bulk(conn, rows).values()):
            return "还有工具等待确认或续跑"
    if conn.execute("SELECT 1 FROM daily_distillations WHERE conversation_id=? AND first_turn_seq<=? "
                    "AND last_turn_seq>=? AND status IN ('running','staged')", (cid, turn["seq"], turn["seq"])).fetchone():
        return "本轮正在整理，请稍后再试"
    if deleting:
        if conn.execute("SELECT 1 FROM daily_user_profile_jobs WHERE job_key=? AND status='running'",
                        ("message:" + turn["user_message_id"],)).fetchone():
            return "近况正在整理本轮，请稍后再试"
        return None
    if turn["assistant_message_id"] and conn.execute(
            "SELECT 1 FROM daily_visible_assets WHERE assistant_message_id=? LIMIT 1",
            (turn["assistant_message_id"],)).fetchone():
        return "回复带有图片，不能单独替换原文"
    if turn["turn_kind"] != "user" or conn.execute(
            "SELECT 1 FROM daily_hidden_messages WHERE turn_id=?", (tid,)).fetchone():
        return "仅支持未删除的主动对话"
    uid, aid = turn["user_message_id"], turn["assistant_message_id"]
    if conn.execute("SELECT 1 FROM daily_distillations WHERE conversation_id=? AND last_turn_seq>=? "
                    "AND status='succeeded' UNION ALL SELECT 1 FROM daily_self_awareness_chat_sources "
                    "WHERE source_user_message_id=? UNION ALL SELECT 1 FROM daily_atomic_memory_sources "
                    "WHERE source_user_message_id=? OR source_assistant_message_id=? UNION ALL "
                    "SELECT 1 FROM daily_emotion_card_sources WHERE source_user_message_id=? OR source_assistant_message_id=?",
                    (cid, turn["seq"], uid, uid, aid, uid, aid)).fetchone():
        return "本轮已参与记忆整理，无法直接替换"


def tool_block(conn, turn):
    tid = turn["id"]
    if conn.execute("SELECT 1 FROM daily_turn_context_items WHERE turn_id=? AND kind='tool_call_batch' "
                    "UNION ALL SELECT 1 FROM daily_tool_executions WHERE turn_id=?", (tid, tid)).fetchone():
        return "已有工具操作，请核实结果后另发消息"


def profile_block(conn, turn):
    job = conn.execute("SELECT job_key,status FROM daily_user_profile_jobs WHERE job_key=?",
                       ("message:" + turn["user_message_id"],)).fetchone()
    if not job or job["status"] in ("queued", "failed", "skipped"):
        return None
    if job["status"] == "done":
        # Completion alone does not imply that anything was adopted.
        event = conn.execute("SELECT json_extract(payload,'$.changed') FROM daily_events "
                             "WHERE conversation_id=? AND type='daily.user_profile.maintained' "
                             "AND json_valid(payload) AND json_extract(payload,'$.job_key')=? ORDER BY seq DESC LIMIT 1",
                             (turn["conversation_id"], job["job_key"])).fetchone()
        if event and event[0] == 0:
            return None
        return "这条提问已参与近况整理，无法编辑"
    return "近况正在整理这条提问，请稍后再试"


def decorate(conn, cid, messages):
    if not messages:
        return
    last = latest(conn, cid)
    reason = blocked(conn, last)
    token = None if _is_invitation(conn, last) else version(conn, last)
    ids = list({m["turn_id"] for m in messages})
    turns = {r["id"]: r for r in conn.execute(
        "SELECT t.*,s.state AS stream_state,q.target_id,x.request_id FROM daily_turns t LEFT JOIN daily_turn_attempts a "
        "ON a.turn_id=t.id AND a.attempt_no=t.attempt_count LEFT JOIN daily_chat_streams s ON s.attempt_id=a.id "
        "LEFT JOIN daily_message_actions x ON x.attempt_id=a.id "
        "LEFT JOIN daily_message_quotes q ON q.turn_id=t.id WHERE t.id IN (" + ",".join("?" * len(ids)) + ")", ids)}
    for m in messages:
        t = turns[m["turn_id"]]
        m["fingerprint"] = fingerprint(m)
        if m["role"] == "user":
            m["topic_ids"] = json.loads(t["topic_ids"] or "[]")
            if m["topic_ids"] and t["id"] == last["id"]:
                m["topic_labels"] = {r["id"]:r["name"] for r in conn.execute(
                    "SELECT id,name FROM daily_topics WHERE persona_id=(SELECT persona_id FROM daily_conversations WHERE id=?) "
                    "AND id IN (SELECT value FROM json_each(?))", (cid, t["topic_ids"]))}
            if t["target_id"]:
                m["quote"] = quote(conn, cid, t["id"], 80)
            if t["status"] == "failed" and not t["assistant_message_id"]:
                m["unfinished"] = ("server_interrupted" if t["error_code"] == "server_interrupted" else
                                   "interrupted" if t["stream_state"] == "interrupted" else t["error_code"] or "failed")
                m["presentation_attempts"] = [a for a in m.get("presentation_attempts", [])
                                              if a["attempt_no"] == t["attempt_count"]]
        if m["role"] == "assistant" and t["error_code"] and t["status"] == "completed":
            m["replacement_failed"] = True
        if token and t["id"] == last["id"] and t["turn_kind"] == "user":
            m["turn_version"] = token
            if t["request_id"] and t["error_code"]:
                m["failed_operation"] = t["request_id"]
            m["blocked"] = reason
            if m["role"] == "user":
                m["retry_blocked"] = reason or tool_block(conn, t)
                m["blocked"] = m["retry_blocked"] or profile_block(conn, t)


def fail_turn(conn, tid, error, now):
    """A failed replacement keeps the last official reply and its successful attempt."""
    conn.execute(
        "UPDATE daily_turns SET status=CASE WHEN assistant_message_id IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM daily_message_actions x JOIN daily_turn_attempts a ON a.id=x.attempt_id "
        "WHERE a.turn_id=daily_turns.id AND a.attempt_no=daily_turns.attempt_count) "
        "THEN 'completed' ELSE 'failed' END,error_code=?,updated_at=? WHERE id=? AND status='pending'",
        (error, now, tid),
    )


def clear_display(conn, tid, except_id=""):
    args = (tid, except_id)
    conn.execute("DELETE FROM daily_chat_display_segments WHERE turn_id=? AND attempt_id<>?", args)
    conn.execute("DELETE FROM daily_chat_stream_events WHERE attempt_id IN "
                 "(SELECT attempt_id FROM daily_chat_streams WHERE turn_id=? AND attempt_id<>?)", args)
    conn.execute("UPDATE daily_chat_streams SET retained=0,snapshot_json='[]' WHERE turn_id=? AND attempt_id<>?", args)


def update_title(conn, turn, old, new):
    if old and turn["seq"] == 1:
        conn.execute("UPDATE daily_conversations SET title=? WHERE id=? AND title=?",
                     (new[:60] or "新对话", turn["conversation_id"], old[:60]))


def delete(settings, cid, ref):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        if conn.execute("SELECT 1 FROM daily_hidden_messages h JOIN daily_turns t ON t.id=h.turn_id "
                        "WHERE t.conversation_id=? AND h.message_id=? AND h.role=? AND h.fingerprint=?",
                        (cid, ref["id"], ref["role"], ref["fingerprint"])).fetchone():
            return {"deleted": True}
        m = target(conn, cid, ref)
        tid = m["turn_id"]
        turn = conn.execute("SELECT * FROM daily_turns WHERE id=?", (tid,)).fetchone()
        reason = blocked(conn, turn, deleting=True)
        if reason:
            raise Conflict(reason)
        conn.execute("INSERT INTO daily_hidden_messages VALUES(?,?,?,?,?)",
                     (m["id"], tid, m["role"], ref["fingerprint"], utcnow_iso()))
        if m["role"] == "user":
            update_title(conn, turn, m["content"], "")
        clear_display(conn, tid)
        conn.execute("UPDATE daily_conversations SET updated_at=? WHERE id=?", (utcnow_iso(), cid))
        return {"deleted": True}


def check_action(run, turn, *, saving=False):
    conn, op = run.conn, run.operation
    if not turn or turn["id"] != op["turn_id"] or version(conn, turn, saving=saving) != op["turn_version"]:
        raise Conflict("最后一轮已变化，请刷新后再试")
    if _is_invitation(conn, turn):
        raise Conflict("请在邀请簿处理共读邀请，不能按普通消息重发")
    reason = blocked(conn, turn, saving=saving)
    if saving and (turn["status"] != "pending" or not conn.execute(
            "SELECT 1 FROM daily_turn_attempts WHERE turn_id=? AND id=? AND status='running' AND attempt_no=?",
            (turn["id"], run.attempt_id, turn["attempt_count"])).fetchone()):
        raise Conflict("本次尝试已失效")
    if op["action"] == "edit_resend":
        reason = reason or tool_block(conn, turn) or profile_block(conn, turn)
    elif op["action"] == "retry":
        if turn["assistant_message_id"]:
            raise Conflict("本轮已有回答")
        if not saving:
            reason = reason or tool_block(conn, turn)
    elif not turn["assistant_message_id"]:
        raise Conflict("没有可重新生成的回答")
    if reason:
        raise Conflict(reason)


def begin(run):
    conn, cid, op = run.conn, run.conversation_id, run.operation
    identity = digest([op, run.request_digest, run.topic_ids])
    prior = conn.execute("SELECT x.digest,a.turn_id,a.attempt_no,t.attempt_count FROM daily_message_actions x "
                         "JOIN daily_turn_attempts a ON a.id=x.attempt_id JOIN daily_turns t ON t.id=a.turn_id "
                         "WHERE x.conversation_id=? AND x.request_id=?", (cid, run.idempotency_key)).fetchone()
    if prior:
        if prior["digest"] != identity or prior["attempt_count"] != prior["attempt_no"]:
            raise Conflict("该请求已处理，请刷新会话")
        return prior["turn_id"]
    if run.prior:
        raise Conflict("请求标识已用于普通发送")
    run.prior = latest(conn, cid)
    check_action(run, run.prior)
    original = conn.execute("SELECT content FROM daily_visible_inputs WHERE turn_id=?", (op["turn_id"],)).fetchone()
    asset_ids = [a["asset_id"] for a in daily_assets.assets_for_turn(conn, op["turn_id"]) if a["source_message_id"]]
    topics = json.loads(run.prior["topic_ids"] or "[]")
    if op["action"] != "edit_resend" and (original[0] != run.content or asset_ids != run.asset_ids or topics != run.topic_ids):
        raise Conflict("原提问、附件或主题已变化")
    if not set(run.asset_ids) <= set(asset_ids) or not set(run.topic_ids) <= set(topics):
        raise InvalidRequest("编辑时仅可保留或移除原附件和主题")
    run.operation_digest = identity


def save(run):
    conn, cid = run.conn, run.conversation_id
    turn = latest(conn, cid)
    check_action(run, turn, saving=True)
    if run.writer and (run.writer.stop.is_set() or (run.writer.paused and run.operation["action"] != "retry")):
        raise Conflict("本次生成已中断")
    if not run.reply.strip():
        raise Conflict("没有可保存的回复")
    if run.operation["action"] == "edit_resend":
        old = conn.execute("SELECT content FROM daily_source_messages WHERE id=?", (run.user_id,)).fetchone()[0]
        update_title(conn, turn, old, run.content)
        conn.execute("UPDATE daily_source_messages SET content=? WHERE id=?", (run.content, run.user_id))
        conn.execute("DELETE FROM daily_message_assets WHERE source_message_id=?", (run.user_id,))
        daily_assets.bind_message_assets(conn, turn_id=run.turn_id, source_message_id=run.user_id,
            assistant_message_id=None, asset_ids=run.asset_ids, purpose="user_attachment",
            persona_id=run.persona_id, conversation_id=cid)
        ref = conn.execute("SELECT target_id AS id,role,fingerprint FROM daily_message_quotes WHERE turn_id=?",
                           (run.turn_id,)).fetchone()
        if ref:
            run.request_digest = digest([run.request_digest, dict(ref)])
        conn.execute("UPDATE daily_turns SET topic_ids=?,request_digest=? WHERE id=?",
                     (json.dumps(run.topic_ids), run.request_digest, run.turn_id))
        conn.execute("DELETE FROM daily_user_profile_jobs WHERE kind='message' AND source_id=? "
                     "AND status IN ('queued','failed','skipped','done')", (run.user_id,))
        daily_user_profile_store.enqueue_message(conn, run.user_id)
    clear_display(conn, run.turn_id, run.attempt_id)
    aid = turn["assistant_message_id"]
    if aid:
        conn.execute("UPDATE daily_messages SET content=?,model_role=?,model_name=? WHERE id=?", (run.reply, getattr(run, "chat_role", "assistant_primary"), run.profile["model"], aid))
        conn.execute("UPDATE starcore_notifications SET read_at=NULL,updated_at=? WHERE message_id=? AND category='reply'",
                     (utcnow_iso(), aid))
