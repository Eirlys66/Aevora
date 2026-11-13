"""主题摘要（第二步）：新候选综合 + 候选到期释放。

这一步只解决一个问题：**一个候选主题攒够了材料，要不要给它建第一份摘要。**
已有摘要的 7 天更新、覆盖检查、对话主动更新、摘要召回，全都不在这里。

六条设计约束（对着代码读也要能看懂为什么这样写）：

1. **一个产物一个文件。** 摘要正文路径含独立 ``revision_id``，不是
   ``revisions/000001.md``。``_atomic_write`` 先落盘、DB 后提交；若所有尝试共用
   一个路径，一个已经失去租约的旧任务临死前写一次，就能覆盖掉新任务刚发布的
   正文，而数据库回滚救不了磁盘。
2. **先存产物、再发布。** 模型返回且校验通过就先落库（``artifact_ready``），
   发布失败可恢复，恢复**不重新调模型**、不消耗调用额度。
3. **冻结输入。** run 里存 ``input_snapshot``：材料版本、判定身份、段落集合与
   配置。后续换版/补判/改判，都不能让"这次到底送了什么"变成一次回忆。
4. **轮次隔离靠成员表。** 不看"本轮有没有 disposition"这种推断——那会把上一轮
   释放过的旧判定自动带回新一轮。
5. **引用 ≠ 已评估。** CREATE 允许只引用部分输入；被引用的写 sources，其余写
   ``considered``，没送进模型的什么都不写。
6. **到期与失败分开。** 失败不等于"不值得建主题"：失败/容量/存储故障导致没有
   有效判断时，候选进 ``blocked``，到期扫描不释放它。

本步仍**不参与召回**：不新增任何召回查询，摘要只在面板里看。
"""

from __future__ import annotations

from ..clock import iso_utc

from . import token_count

from ..model_profiles import character_capacity

import hashlib
import json
import logging
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import new_id
from . import daily_recall_index as recall_index
from ..model_profiles import get_chat_profile
from . import daily_materials, daily_memories, worker_heartbeat

log = logging.getLogger(__name__)

DIGEST_ROLE = "topic_digest"
PROMPT_VERSION = "topic-digest-v1"
# CREATE / DECLINE 之外必须有第三个状态才能表达"还没判断成功"。
ARTIFACT_KINDS = {"CREATE", "DECLINE"}
ATTRIBUTION_KINDS = {"assign", "propose"}
# 一条处理记录算不算"这个目标这一轮已经结束"。
TERMINAL_OUTCOMES = (
    "absorbed", "synthesized", "considered", "no_change", "released_expired", "rejected",
)
# 这些 run 状态占着"同一候选只能有一个活跃尝试"的部分唯一索引。
ACTIVE_RUN_STATES = ("running", "artifact_ready")
# 人工接受逾期产物时，除了上面两个状态，还要认 ``expired_pending``：那个状态
# 本身就是"期限判过了、只差人点头"。**只多认这一个状态**，别的照样拒绝。
MANUAL_ACCEPT_STATES = ACTIVE_RUN_STATES + ("expired_pending",)

# 输出预留：摘要正文上限 + JSON 结构开销。输入容量按"模型能收多少"算，
# 不能把输出空间也吃光——8000 字正文的模型，输入配额里必须先扣掉它。
DIGEST_OUTPUT_OVERHEAD_CHARS = 1_000


def _now(value: str | None) -> str:
    return value or utcnow_iso()


def _address(settings: Settings) -> str | None:
    """材料里怎么称呼对方：沿用 T1 的同一口径，未配置就不用称呼。

    与 ``daily_distillation.user_address`` 保持一致：默认值「所有者」等于没配，
    写成"所有者提到"比"你"更糟，所以这里返回 None（提示词里不出现称呼）。
    """
    name = str(getattr(settings, "owner_display_name", "") or "").strip()
    if not name or name == "所有者":
        return None
    return name[:20]


def _iso_after(base: str, seconds: float) -> str:
    moment = datetime.fromisoformat(base.replace("Z", "+00:00"))
    return iso_utc(moment + timedelta(seconds=seconds))


# ─────────────────────────────────────────────────────────────
# 模型配置
# ─────────────────────────────────────────────────────────────
def digest_settings_state(settings: Settings) -> dict[str, Any]:
    """综合模型配置情况。未配置不是错误，是"暂停"——材料与判定照常。"""
    try:
        profile = get_chat_profile(settings, DIGEST_ROLE)
    except InvalidRequest as exc:
        return {"configured": False, "reason": str(exc.message), "role": DIGEST_ROLE}
    return {"configured": True, "role": DIGEST_ROLE, "model": profile.get("model", ""),
            "max_input_tokens": profile.get("max_input_tokens")}


def request_digest_model(profile: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    """综合用的最小 HTTP 调用：只要一段文本回来。

    与判定同构（不带工具调用、不做 DSML 解析）：摘要不需要工具，把聊天那条的
    工具分支带进来，只会让"模型返回了工具调用"变成一种要额外判断的故障。
    """
    base = str(profile["base_url"]).rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    payload = json.dumps(
        {"model": profile["model"], "messages": messages, "stream": False},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    request = urllib.request.Request(endpoint, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = json.loads(response.read().decode("utf-8"))
            try:
                token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
            except OSError:
                pass  # 校准存储失败不丢弃已经收到的模型响应。
    except urllib.error.HTTPError as exc:
        raise ServiceUnavailable(f"摘要模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceUnavailable("无法连接摘要模型或请求超时") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ServiceUnavailable("摘要模型返回了无效响应") from None
    try:
        return str(data["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError) as exc:
        raise ServiceUnavailable("摘要模型响应里没有可读文本") from None


# ─────────────────────────────────────────────────────────────
# 读取：候选 / 本轮成员 / 待处理
# ─────────────────────────────────────────────────────────────
def _topic(conn, topic_id: str) -> Any:
    return conn.execute("SELECT * FROM daily_topics WHERE id=?", (topic_id,)).fetchone()


def _candidate_topics(conn, persona_id: str | None) -> list[dict[str, Any]]:
    sql = (
        "SELECT * FROM daily_topics WHERE status='candidate'"
        " AND synthesis_blocked_at IS NULL"
    )
    params: tuple[Any, ...] = ()
    if persona_id is not None:
        sql += " AND persona_id=?"
        params = (persona_id,)
    sql += " ORDER BY round_started_at, id"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _round_members(
    conn, persona_id: str, topic_id: str, round_no: int,
) -> list[dict[str, Any]]:
    """本轮成员中仍值得送综合的材料。

    五道筛选缺一不可（对应"只取仍有效的当前 T1 版本、当前判定、本轮成员、
    被认可的候选归属，且本目标本轮还没处理完"）：

    * 是这一轮的成员（``round_materials``）——不看"有没有 disposition"来推断；
    * T1 记忆仍 ``active``、仍指向这个 revision、revision 仍 ``current``；
    * 存在 ``is_current=1`` 且指向本主题的判定；
    * 判定是 ``assign`` / ``propose``（defer / no_need / reject 一律不进）；
    * 本目标本轮还没有终态处理记录。
    """
    rows = conn.execute(
        "SELECT rm.material_id, rm.judgement_id AS member_judgement_id, rm.added_at,"
        " p.memory_id, p.revision_id, p.paragraph_count,"
        " j.id AS judgement_id, j.judgement, j.paragraph_refs,"
        " m.title AS memory_title"
        " FROM daily_topic_round_materials rm"
        " JOIN daily_material_pool p ON p.id = rm.material_id"
        " JOIN daily_memories m ON m.id = p.memory_id AND m.persona_id = p.persona_id"
        " JOIN daily_memory_revisions r ON r.id = p.revision_id AND r.memory_id = p.memory_id"
        " JOIN daily_material_judgements j ON j.material_id = rm.material_id"
        "      AND j.topic_id = rm.topic_id AND j.is_current = 1"
        " WHERE rm.persona_id=? AND rm.topic_id=? AND rm.round_no=?"
        "   AND m.status='active' AND m.current_revision_id = p.revision_id"
        "   AND r.state='current'"
        "   AND j.judgement IN ('assign','propose')"
        "   AND NOT EXISTS ("
        "     SELECT 1 FROM daily_material_dispositions d"
        "     WHERE d.material_id = rm.material_id AND d.topic_id = rm.topic_id"
        "       AND d.topic_round_no = rm.round_no"
        "       AND d.outcome IN (" + ",".join("?" for _ in TERMINAL_OUTCOMES) + ")"
        "   )"
        " ORDER BY rm.added_at, rm.material_id",
        (persona_id, topic_id, round_no, *TERMINAL_OUTCOMES),
    ).fetchall()
    return [
        {
            "material_id": str(row["material_id"]),
            "memory_id": str(row["memory_id"]),
            "revision_id": str(row["revision_id"]),
            "judgement_id": str(row["judgement_id"]),
            "judgement": str(row["judgement"]),
            "judgement_paragraphs": sorted(int(ref) for ref in json.loads(row["paragraph_refs"])),
            "paragraph_count": int(row["paragraph_count"]),
            "memory_title": str(row["memory_title"]),
            "added_at": str(row["added_at"]),
        }
        for row in rows
    ]


def _round_member_count(conn, persona_id: str, topic_id: str, round_no: int) -> int:
    """本轮成员总数（含已处理完的）：面板显示"这一轮攒了几份"用它。"""
    return int(conn.execute(
        "SELECT COUNT(*) FROM daily_topic_round_materials "
        "WHERE persona_id=? AND topic_id=? AND round_no=?",
        (persona_id, topic_id, round_no),
    ).fetchone()[0])


def _threshold_met(members: list[dict[str, Any]], settings: Settings) -> bool:
    """数量达标只是"有资格去问"，不是转正。"""
    if not members:
        return False
    total_paragraphs = sum(len(member["judgement_paragraphs"]) for member in members)
    if total_paragraphs < settings.topic_digest_min_paragraphs:
        return False
    if len(members) >= settings.topic_digest_min_materials:
        return True
    widest = max(len(member["judgement_paragraphs"]) for member in members)
    return widest >= settings.topic_digest_min_paragraphs


def _config_snapshot(settings: Settings, profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_role": DIGEST_ROLE,
        "model_name": str(profile.get("model") or ""),
        "prompt_version": PROMPT_VERSION,
        "body_limit": int(settings.topic_digest_body_chars),
    }


def _input_snapshot(
    members: list[dict[str, Any]], config: dict[str, Any],
) -> dict[str, Any]:
    """冻结输入：送的是哪几份、哪一版、哪次判定、哪几段，以及用什么配置。

    只放真正要送的东西，不放正文（正文体积大，且 revision 已经能定位到它）。
    """
    return {
        "config": config,
        "materials": [
            {
                "material_id": member["material_id"],
                "memory_id": member["memory_id"],
                "revision_id": member["revision_id"],
                "judgement_id": member["judgement_id"],
                "judgement": member["judgement"],
                "paragraphs": member["judgement_paragraphs"],
                "memory_title": member["memory_title"],
            }
            for member in members
        ],
    }


def _digest_of(snapshot: dict[str, Any]) -> str:
    """输入指纹：只算材料（版本 + 判定身份 + 段落集合 + 标题）。

    刻意**不算配置**：换个模型名不该让同一批材料变成"新输入"从而再问一遍。
    配置快照仍然存在 ``input_snapshot.config`` 里，用于事后回答"那次用的什么"。
    """
    payload = json.dumps(snapshot.get("materials") or [], ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ─────────────────────────────────────────────────────────────
# 组装与解析
# ─────────────────────────────────────────────────────────────
_DIGEST_SYSTEM = (
    "你在给一个长期主题写第一份摘要。给你这个主题下已经确认归属的若干份记忆材料，"
    "每份材料带 material_id，正文按段落编号。\n"
    "规则：\n"
    "1. 只依据给定材料里的内容，**不得引入材料之外的任何事实**；材料没说的不要补。\n"
    "2. 更正优先：材料里后出现的更正覆盖先前的说法；写清「原先是什么、后来改成什么」，"
    "不要把两个版本含混成一句。\n"
    "3. 分清已做 / 只是建议或计划 / 仅讨论过；不要把这些写成同一件事。\n"
    "4. 摘要写成对这个主题的长期说明，不要按材料逐篇复述，不要写成待办清单。\n"
    "5. 必须给出引用：哪些材料的哪些段落支撑了摘要。引用只能是「本次判定归入本主题」"
    "的段落编号；材料没引用到的部分不要假装用过。\n"
    "6. 如果材料还不足以形成一份值得留下的摘要，就 DECLINE，并给一句具体原因"
    "（是重复、太碎、还是缺少关键信息）。不要为了有产出而硬写。\n"
    "7. 只输出一个 JSON 对象，不要输出解释、代码块围栏或多余文字。\n"
    '格式：{"decision":"CREATE","title":"...","body":"...",'
    '"cited":[{"material_id":"...","paragraphs":[1,2]}],"reason":"..."}\n'
    '或：{"decision":"DECLINE","reason":"..."}'
)


def _assemble(
    topic: dict[str, Any], members: list[dict[str, Any]],
    paragraphs_by_material: dict[str, list[str]], address: str | None,
) -> list[dict[str, Any]]:
    lines = [f"主题：{topic['name']}"]
    if address:
        lines.append(f"材料里出现的对方称为「{address}」。")
    lines.append("")
    lines.append("材料：")
    for member in members:
        paragraphs = paragraphs_by_material[member["material_id"]]
        lines.append(f"<<<材料 {member['material_id']}｜{member['memory_title']}>>>")
        for index, text in enumerate(paragraphs, start=1):
            if index in set(member["judgement_paragraphs"]):
                lines.append(f"[{index}] {text}")
        lines.append("<<<材料结束>>>")
        lines.append("")
    lines.append("只输出 JSON。")
    return [
        {"role": "system", "content": _DIGEST_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _assembled_chars(messages: list[dict[str, Any]]) -> int:
    """按最终消息核算：系统提示词与正文全部计入（与判定同一口径）。"""
    return sum(len(str(message.get("content") or "")) for message in messages)


def _json_object(text: str) -> dict[str, Any]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("摘要模型没有返回 JSON 对象")
    parsed = json.loads(text[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("摘要结果不是 JSON 对象")
    return parsed


def _parse_output(
    text: str, members: list[dict[str, Any]], body_limit: int,
) -> dict[str, Any]:
    """校验模型输出。不通过 = 这次失败，**不是 DECLINE**。

    把"模型写不出来"记成"模型认为不值得写"，会让一次抖动变成一条永久的
    负面结论——候选到期后就会被当成"已拒绝"释放掉。
    """
    parsed = _json_object(text)
    decision = str(parsed.get("decision") or "").strip().upper()
    if decision not in ARTIFACT_KINDS:
        raise ValueError("decision 只能是 CREATE 或 DECLINE")
    reason = str(parsed.get("reason") or "").strip()
    if not reason:
        raise ValueError("没有给出理由")
    if decision == "DECLINE":
        return {"decision": "DECLINE", "reason": reason[:500]}

    title = str(parsed.get("title") or "").strip()
    body = str(parsed.get("body") or "").strip()
    if not title:
        raise ValueError("CREATE 缺少标题")
    if len(title) > 120:
        raise ValueError("标题超过 120 字")
    if not body:
        raise ValueError("CREATE 缺少正文")
    if len(body) > body_limit:
        # 不截断冒充完整结果：超限就是不可用，让人看见配置或材料的问题。
        raise ValueError(f"正文 {len(body)} 字超过上限 {body_limit} 字")

    by_id = {member["material_id"]: member for member in members}
    cited_raw = parsed.get("cited")
    if not isinstance(cited_raw, list) or not cited_raw:
        raise ValueError("CREATE 没有给出引用")
    cited: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in cited_raw:
        if not isinstance(item, dict):
            raise ValueError("引用项不是对象")
        material_id = str(item.get("material_id") or "").strip()
        if material_id not in by_id:
            raise ValueError(f"引用了本次没有送出的材料：{material_id}")
        if material_id in seen:
            raise ValueError(f"同一份材料被引用两次：{material_id}")
        seen.add(material_id)
        refs_raw = item.get("paragraphs")
        if not isinstance(refs_raw, list) or not refs_raw:
            raise ValueError(f"材料 {material_id} 没有给出段落")
        allowed = set(by_id[material_id]["judgement_paragraphs"])
        refs: list[int] = []
        for ref in refs_raw:
            if not isinstance(ref, int) or isinstance(ref, bool):
                raise ValueError("段落编号必须是整数")
            if ref not in allowed:
                # 引用必须落在"本主题判定到的段落"里，否则就是把别处的内容
                # 记成这份材料对主题的依据。
                raise ValueError(f"材料 {material_id} 的段落 {ref} 不在本主题判定范围内")
            refs.append(ref)
        cited.append({"material_id": material_id, "paragraphs": sorted(set(refs))})
    return {"decision": "CREATE", "title": title, "body": body,
            "reason": reason[:500], "cited": cited}


# ─────────────────────────────────────────────────────────────
# 产物落盘
# ─────────────────────────────────────────────────────────────
def _digest_path(persona_id: str, topic_id: str, revision_id: str) -> str:
    # 路径里带 revision_id：一个产物一个文件，谁写的谁负责，永不覆盖。
    return f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"


def _write_digest_file(settings: Settings, relative_path: str, body: str) -> str:
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    daily_memories._atomic_write(
        daily_memories._memory_root(settings), relative_path, body, sha,
    )
    return sha


def _read_digest_file(settings: Settings, relative_path: str, expected_sha: str) -> str:
    row = {"relative_path": relative_path, "sha256": expected_sha}
    return daily_memories._read_revision_file(settings, row)


# ─────────────────────────────────────────────────────────────
# 领取：建一次 run
# ─────────────────────────────────────────────────────────────
def _last_runs(conn, topic: dict[str, Any], round_no: int, digest: str) -> dict[str, Any]:
    """同一冻结输入之前跑过什么：失败的次数、最后一次失败时间、是否已 DECLINE。

    ``synthesis_resumed_at`` 之后的调用才算：人工解除受阻是"重新开始"，
    不该被解除之前的旧失败次数立刻again 判成用尽。
    """
    rows = conn.execute(
        "SELECT status, finished_at, started_at FROM daily_topic_synthesis_runs "
        "WHERE topic_id=? AND round_no=? AND input_digest=? AND started_at>? "
        "ORDER BY attempt_no DESC",
        (str(topic["id"]), round_no, digest, str(topic.get("synthesis_resumed_at") or "")),
    ).fetchall()
    # 只数 failed：aborted 里有"输入变了""容量装不下""到期后返回"这类主动放弃，
    # 它们不是模型调用失败，算进 3 次上限会把配置问题记成模型不稳。
    failures = sum(1 for row in rows if str(row["status"]) == "failed")
    declined = any(str(row["status"]) == "declined" for row in rows)
    last_finished = next(
        (str(row["finished_at"] or row["started_at"]) for row in rows), None
    )
    return {"attempts": len(rows), "failures": failures, "declined": declined,
            "last_finished_at": last_finished}


def _next_attempt_no(conn, topic_id: str, round_no: int) -> int:
    value = conn.execute(
        "SELECT COALESCE(MAX(attempt_no),0) FROM daily_topic_synthesis_runs "
        "WHERE topic_id=? AND round_no=?",
        (topic_id, round_no),
    ).fetchone()[0]
    return int(value) + 1


def _blocked(conn, topic: dict[str, Any], reason: str, now: str) -> None:
    conn.execute(
        "UPDATE daily_topics SET synthesis_blocked_at=?, synthesis_blocked_reason=?, "
        "updated_at=? WHERE id=?",
        (now, reason[:300], now, str(topic["id"])),
    )
    daily_materials._event(
        conn, persona_id=str(topic["persona_id"]), event_type="daily.topic.blocked",
        payload={"topic_id": str(topic["id"]), "round_no": int(topic["current_round_no"]),
                 "reason": reason[:300]},
    )


def claim_candidate(
    settings: Settings, *, persona_id: str | None = None, topic_id: str | None = None,
    now: str | None = None,
) -> dict[str, Any] | None:
    """领一个候选，建一次 run（冻结输入）。返回 run 或 None。

    领取条件里 ``round_expires_at > now`` 是硬要求：**到期前没开始的任务，
    到期后不许偷偷启动**。已经 blocked 的候选也不会被自动领取——它需要显式
    恢复，否则"重试 3 次"会变成"每个 tick 都重试一次"，永远耗不完。
    """
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        topics = _candidate_topics(conn, persona_id)
        if topic_id is not None:
            topics = [row for row in topics if row["id"] == topic_id]
        if not topics:
            return None
        profile = get_chat_profile(settings, DIGEST_ROLE)
        config = _config_snapshot(settings, profile)
        for topic in topics:
            if str(topic["round_expires_at"]) <= stamp:
                continue
            members = _round_members(conn, str(topic["persona_id"]), str(topic["id"]),
                                     int(topic["current_round_no"]))
            if not _threshold_met(members, settings):
                continue
            snapshot = _input_snapshot(members, config)
            digest = _digest_of(snapshot)
            history = _last_runs(conn, topic, int(topic["current_round_no"]), digest)
            if history["declined"]:
                # 同一份有效输入已经被判过 DECLINE：不因为时间到了就再问一遍。
                continue
            if history["failures"] >= settings.topic_digest_attempts:
                with tx(conn):
                    _blocked(conn, topic, "调用次数已用尽", stamp)
                continue
            if history["last_finished_at"] is not None:
                # 间隔重试：不在每个 tick 连续消耗同一个输入。
                interval = max(float(settings.topic_digest_interval_seconds), 5.0)
                next_retry = _iso_after(history["last_finished_at"],
                                       interval * max(history["failures"], 1))
                if next_retry > stamp:
                    continue
            token = new_id("digesttoken")
            run_id = new_id("digestrun")
            attempt_no = _next_attempt_no(conn, str(topic["id"]), int(topic["current_round_no"]))
            try:
                with tx(conn):
                    conn.execute(
                        "INSERT INTO daily_topic_synthesis_runs "
                        "(id,persona_id,topic_id,round_no,attempt_no,trigger,input_digest,"
                        "input_snapshot,material_count,model_role,model_name,prompt_version,"
                        "status,token,lease_until,started_at) "
                        "VALUES (?,?,?,?,?,'threshold',?,?,?,?,?,?,'running',?,?,?)",
                        (run_id, str(topic["persona_id"]), str(topic["id"]),
                         int(topic["current_round_no"]), attempt_no, digest,
                         json.dumps(snapshot, ensure_ascii=False),
                         len(members), DIGEST_ROLE, config["model_name"],
                         PROMPT_VERSION, token,
                         _iso_after(stamp, settings.topic_digest_lease_seconds), stamp),
                    )
            except sqlite3.IntegrityError as exc:
                # 部分唯一索引冲突 = 已经有人在跑（或产物待发布）；并发保护，
                # 不是错误。真正的约束错误（比如字段类型）不该被这里吞掉。
                log.warning("候选 %s 领取失败：%s", topic["id"], exc)
                continue
            return {
                "run_id": run_id, "token": token, "topic": topic,
                "members": members, "snapshot": snapshot, "digest": digest,
                "config": config, "attempt_no": attempt_no,
            }
        return None
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 调用、存产物
# ─────────────────────────────────────────────────────────────
def run_synthesis(
    settings: Settings, *, persona_id: str | None = None, topic_id: str | None = None,
    request_model: Callable[[dict[str, Any], list[dict[str, Any]]], str] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """领一个候选 → 调模型 → 存产物 → 发布。返回可读摘要。

    ``now`` 只在"这一刻要写一条带时间的东西"时各自取值（``_now(now)``），
    不折算成一个 stamp 用到底：每个阶段过没过期限，要看**那个阶段**的时间。
    """
    state = digest_settings_state(settings)
    if not state["configured"]:
        log.warning("主题综合暂停：%s", state["reason"])
        return {"status": "paused", "reason": state["reason"]}

    claimed = claim_candidate(settings, persona_id=persona_id, topic_id=topic_id, now=now)
    if claimed is None:
        return {"status": "idle"}

    # 往下的每一处都重新取时间，**不再把 stamp 往下传**：模型调用可能跑几十秒
    # 到几分钟，拿"开始那一刻"去判到期，等于假装这段时间没有过去。
    topic = claimed["topic"]
    members = claimed["members"]
    profile = get_chat_profile(settings, DIGEST_ROLE)
    capacity = character_capacity(profile) - (
        int(settings.topic_digest_body_chars) + DIGEST_OUTPUT_OVERHEAD_CHARS
    )
    if capacity <= 0:
        _finish_run(settings, claimed, status="aborted",
                    reason="capacity_misconfigured", now=now)
        _mark_blocked(settings, topic, "输入容量不足以容纳摘要输出", _now(now))
        return {"status": "blocked", "reason": "capacity_misconfigured"}

    paragraphs_by_material: dict[str, list[str]] = {}
    try:
        for member in members:
            paragraphs, _title = daily_materials._load_paragraphs(
                settings, str(topic["persona_id"]), member["revision_id"],
            )
            paragraphs_by_material[member["material_id"]] = paragraphs
    except (Conflict, NotFound, ServiceUnavailable) as exc:
        # 送之前材料就不可读了：不是模型的问题，不记失败、不 release。
        _finish_run(settings, claimed, status="aborted",
                    reason=f"material_unreadable:{exc}", now=now)
        _mark_blocked(settings, topic, f"材料不可读：{exc}", _now(now))
        return {"status": "aborted", "reason": "material_unreadable"}

    messages = _assemble(topic, members, paragraphs_by_material, _address(settings))
    input_chars = _assembled_chars(messages)
    if input_chars > capacity:
        # 装不下就不送。**不做"只送一部分成员"**：那会让主题带着半份材料转正，
        # 剩下的材料再也不会被处理（active 之后不再进候选综合）。
        _finish_run(settings, claimed, status="aborted", reason="capacity_blocked",
                    input_chars=input_chars, now=now)
        _mark_blocked(settings, topic, f"输入 {input_chars} 字超过容量 {capacity} 字",
                      _now(now))
        return {"status": "blocked", "reason": "capacity_blocked"}

    request = request_model or request_digest_model
    try:
        content = request(profile, messages)
        artifact = _parse_output(content, members, int(settings.topic_digest_body_chars))
    except Exception as exc:  # noqa: BLE001 — 网络、超时、结构错、注入故障都在内
        outcome = _finish_run(
            settings, claimed, status="failed", reason=f"模型或输出不可用：{exc}"[:300],
            input_chars=input_chars, now=now,
        )
        if outcome == "lost":
            return {"status": "lost", "reason": "lease_lost"}
        _maybe_block_after_failures(settings, topic, now)
        return {"status": "failed", "reason": str(exc)}

    saved = save_artifact(settings, claimed, artifact, input_chars=input_chars, now=now)
    if saved.get("status") != "saved":
        return saved
    return publish_artifact(settings, str(claimed["run_id"]),
                            token=str(claimed["token"]), now=now)


def save_artifact(
    settings: Settings, claimed: dict[str, Any], artifact: dict[str, Any],
    *, input_chars: int, now: str | None = None,
) -> dict[str, Any]:
    """把校验通过的产物**先稳稳落库**；文件留到发布那一步再写。

    原来的顺序是"先写文件、后记账"：文件那一步一失败（磁盘满、权限、目录被挪
    走），库里什么都没留下——run 还停在 ``running``、正文不存在，既恢复不了，
    也说不清模型到底调成功没有。现在倒过来：

    1. 这一步只写数据库：decision、正文、sha、路径、字数全在 run 行里；
    2. 落盘交给 ``_materialize_artifact``，在发布之前做、幂等、失败可以重来；
    3. 恢复时正文从库里读，**不再调模型**。

    库里的这份是权威副本，磁盘那份是它可重建的产物。
    """
    stamp = _now(now)
    run_id = str(claimed["run_id"])
    token = str(claimed["token"])
    topic = claimed["topic"]
    persona_id = str(topic["persona_id"])
    decision = str(artifact["decision"])
    body = str(artifact.get("body") or "")
    revision_id = new_id("digestrev")
    relative_path = _digest_path(persona_id, str(topic["id"]), revision_id) if body else ""
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            updated = conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='artifact_ready', "
                "artifact_decision=?, artifact_json=?, artifact_body=?, "
                "artifact_revision_id=?, artifact_path=?, artifact_sha256=?, "
                "artifact_chars=?, input_chars=? "
                "WHERE id=? AND status='running' AND token=?",
                (decision, json.dumps(artifact, ensure_ascii=False), body or None,
                 revision_id if body else None, relative_path or None, sha or None,
                 len(body), input_chars, run_id, token),
            ).rowcount
            if updated == 0:
                # 租约已被回收或被接管：这份产物不是"当前任务"的产物，不留。
                return {"status": "lost", "reason": "lease_lost"}
            daily_materials._event(
                conn, persona_id=persona_id, event_type="daily.topic.artifact_saved",
                payload={"topic_id": str(topic["id"]), "run_id": run_id,
                         "decision": decision, "chars": len(body)},
            )
        return {"status": "saved", "run_id": run_id, "revision_id": revision_id}
    finally:
        conn.close()


def _materialize_artifact(settings: Settings, run) -> str:
    """把库里那份产物写到它自己的文件（幂等）。**不调模型。**

    文件写失败、进程重启、租约被回收再捡起来，都从这里重新落盘：正文已经在
    ``artifact_body`` 里，磁盘只是副本。写之前先算一遍 sha，发现库里那份和
    记录对不上就停下——**不拿一份来路不明的正文去发布**。
    """
    body = run["artifact_body"]
    relative_path = str(run["artifact_path"] or "")
    expected = str(run["artifact_sha256"] or "")
    if not body or not relative_path or not expected:
        raise _Abort("artifact_missing")
    if hashlib.sha256(str(body).encode("utf-8")).hexdigest() != expected:
        raise _Abort("artifact_sha_mismatch")
    try:
        on_disk = _read_digest_file(settings, relative_path, expected)
    except (ServiceUnavailable, Conflict):
        on_disk = None
    if on_disk == body:
        return str(body)
    try:
        written = _write_digest_file(settings, relative_path, str(body))
    except OSError as exc:
        # 存储故障：产物还在库里，run 留在 artifact_ready，下一次能重来。
        raise _Abort(f"artifact_write_failed:{exc}", status="storage_retry") from exc
    if written != expected:
        raise _Abort("artifact_sha_mismatch")
    return str(body)


def _discard_own_file(settings: Settings, relative_path: str, sha: str) -> None:
    """删自己写的那份、且没有任何 revision 行引用它的文件。

    只允许缩到"本任务自己的路径"：不按目录清空、不按通配删除。
    """
    if not relative_path:
        return
    conn = connect(settings.db_path)
    try:
        referenced = conn.execute(
            "SELECT 1 FROM daily_topic_digest_revisions WHERE relative_path=?",
            (relative_path,),
        ).fetchone()
    finally:
        conn.close()
    if referenced is not None:
        return
    try:
        path = daily_memories._resolve_memory_path(
            daily_memories._memory_root(settings), relative_path,
        )
        if path.exists():
            path.unlink()
    except OSError:
        log.warning("清理未引用摘要文件失败：%s", relative_path)


# ─────────────────────────────────────────────────────────────
# 发布
# ─────────────────────────────────────────────────────────────
class _Abort(Exception):
    """发布条件不成立：整笔回滚，run 记原因。

    * ``reason`` 进 ``error``，是"为什么没发出去"；
    * ``status`` 是回滚后 run 落到哪个终态（``aborted`` 或 ``expired_pending``）；
    * ``block`` 是留给候选的受阻说明（到期那种要人能看见的）；
    * ``record=False`` 表示**处理权已经不在自己手上**：只清自己的文件，
      一个字都不许写回去，否则就成了"被回收的任务改别人的状态"。
    """

    def __init__(
        self, reason: str, *, status: str = "aborted",
        block: str | None = None, record: bool = True,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.block = block
        self.record = record


def _active_states(allow_expired: bool) -> tuple[str, ...]:
    return MANUAL_ACCEPT_STATES if allow_expired else ACTIVE_RUN_STATES


def _active_states_sql(allow_expired: bool) -> str:
    """拼进 ``status IN (...)`` 的常量片段（只来自本模块的两个元组）。"""
    return ",".join(f"'{state}'" for state in _active_states(allow_expired))


def publish_artifact(
    settings: Settings, run_id: str, *, token: str | None = None,
    now: str | None = None, allow_expired: bool = False,
) -> dict[str, Any]:
    """把已保存的产物发布出去（幂等，可在失败后重试，**不再调用模型**）。

    这里只做两件"便宜"的事：看一眼状态（已发布就别重复）、把正文从库里补写
    到磁盘。**真正的核验在发布事务里面**（``_publish_create`` /
    ``_publish_decline``）——核验完再开事务，中间那一小下就足够改判或到期。

    ``allow_expired`` 只有一个用途：**人工接受逾期产物**。它只做两件事——认
    ``expired_pending`` 这个状态、跳过期限那一条核验；处理权（token 与状态）、
    轮次（仍是本轮候选）、冻结输入（材料版本/判定/段落没变）、幂等（已发布就
    不再发）一条都不放过。所谓"豁免期限"，不是"豁免判断"。
    """
    conn = connect(settings.db_path)
    try:
        run = conn.execute(
            "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,)
        ).fetchone()
    finally:
        conn.close()
    if run is None:
        raise NotFound("综合任务不存在")
    if str(run["kind"]) != "create":
        # 增量更新的产物由 `daily_topic_synthesis.publish_update` 提交：它核的是
        # 基准版本与更新轮，不是候选的 14 天期限。走错门只会被 `_publish_create`
        # 判成 already_published，然后一条原本好的任务被作废——所以在这里挡住。
        return {"status": "not_publishable", "run_id": run_id,
                "state": str(run["status"]), "reason": "update_run"}
    status = str(run["status"])
    if status == "published":
        return {"status": "already_published", "run_id": run_id}
    if status == "declined":
        return {"status": "already_declined", "run_id": run_id}
    if status not in _active_states(allow_expired):
        return {"status": "not_publishable", "run_id": run_id, "state": status}
    if run["artifact_decision"] is None:
        return {"status": "no_artifact", "run_id": run_id}
    if token is not None and str(run["token"]) != token:
        # 手里不是这次尝试的凭据：交给接管者，自己不碰。
        return {"status": "lost", "reason": "lease_lost"}

    if str(run["artifact_decision"]) == "DECLINE":
        return _publish_decline(settings, run_id, now=now, allow_expired=allow_expired)

    try:
        body = _materialize_artifact(settings, run)
    except _Abort as exc:
        return _settle_abort(settings, run_id, exc, _now(now))
    return _publish_create(
        settings, run_id, body=body, now=now, allow_expired=allow_expired,
    )


def _load_active_run(conn, run_id: str, *, allow_expired: bool = False) -> Any:
    """事务内重新读 run：状态可以被别人推到终态，读一次不够。"""
    run = conn.execute(
        "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,)
    ).fetchone()
    if run is None:
        raise NotFound("综合任务不存在")
    if str(run["status"]) not in _active_states(allow_expired):
        raise _Abort("run_not_active", record=False)
    if run["artifact_decision"] is None:
        raise _Abort("artifact_missing")
    return run


def _verify_publishable_round(
    conn, run, stamp: str, *, allow_expired: bool = False,
) -> dict[str, Any]:
    """期限与轮次：**在事务内、写入之前**判。

    期限用的是 ``stamp``（进事务那一刻取的），不是调用方开始时的时刻：
    模型跑了几分钟、到期时间就在这几分钟里过去了，用开始时刻判等于没判。

    ``allow_expired`` 跳过的是**这一条期限判断**，不是整个核验：轮次没变、
    主题仍是候选、材料没换版这些照样要过。
    """
    topic_row = _topic(conn, str(run["topic_id"]))
    if topic_row is None:
        raise _Abort("topic_missing")
    topic = dict(topic_row)
    if not allow_expired and str(topic["round_expires_at"]) <= stamp:
        # 到期后返回：拒绝发布，但保留产物与原因，不当"材料不足"释放。
        raise _Abort("到期后才返回，拒绝发布", status="expired_pending",
                     block="到期后返回，产物待处理")
    if str(topic["status"]) != "candidate" or int(topic["current_round_no"]) != int(
        run["round_no"]
    ):
        raise _Abort("round_changed")
    return topic


def _verify_frozen_input(conn, run, topic: dict[str, Any]) -> list[dict[str, Any]]:
    """最终输入核验：成员、版本、判定身份、段落集合。

    任何一项变了都不能沿用旧结论发布——那份结论可能是针对一份已经不存在的
    材料做出的。这一步和写入必须是同一个事务，否则"核验通过、写下去"之间
    只要有人改判，就会把基于旧判定的结论写成新的依据。
    """
    members = _round_members(conn, str(run["persona_id"]), str(topic["id"]),
                             int(run["round_no"]))
    try:
        config = json.loads(run["input_snapshot"])["config"]
    except (TypeError, ValueError, KeyError) as exc:
        raise _Abort("input_snapshot_unreadable") from exc
    if _digest_of(_input_snapshot(members, config)) != str(run["input_digest"]):
        raise _Abort("input_changed")
    return members


def _settle_abort(
    settings: Settings, run_id: str, exc: _Abort, now: str,
) -> dict[str, Any]:
    """发布事务回滚之后的收尾：**另起一笔**写，不跟被回滚的那笔混。

    ``record=False``（处理权已经不在自己手上）时一个字都不写：回滚已经保证
    没人被这半笔影响，再去改 run 状态就是越权改写别人的任务。
    """
    conn = connect(settings.db_path)
    try:
        run = conn.execute(
            "SELECT * FROM daily_topic_synthesis_runs WHERE id=?", (run_id,)
        ).fetchone()
    finally:
        conn.close()

    if run is not None and exc.record:
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                if exc.status == "expired_pending":
                    conn.execute(
                        "UPDATE daily_topic_synthesis_runs SET status='expired_pending', "
                        "error=?, finished_at=? WHERE id=? AND token=? "
                        "AND status IN ('running','artifact_ready')",
                        (exc.reason[:300], now, run_id, str(run["token"])),
                    )
                    topic = _topic(conn, str(run["topic_id"]))
                    if topic is not None and exc.block:
                        _blocked(conn, dict(topic), exc.block, now)
                elif exc.status == "storage_retry":
                    # 存储故障：产物还在库里，run 留在 artifact_ready 等下一次。
                    # 不写 finished_at、不占失败次数——它不是模型失败。
                    conn.execute(
                        "UPDATE daily_topic_synthesis_runs SET error=? WHERE id=? "
                        "AND token=? AND status IN ('running','artifact_ready')",
                        (exc.reason[:300], run_id, str(run["token"])),
                    )
                else:
                    conn.execute(
                        "UPDATE daily_topic_synthesis_runs SET status='aborted', error=?, "
                        "finished_at=? WHERE id=? AND token=? "
                        "AND status IN ('running','artifact_ready')",
                        (exc.reason[:300], now, run_id, str(run["token"])),
                    )
        finally:
            conn.close()

    if run is not None and exc.status != "expired_pending":
        # 没发出去的那份正文只是一个未被引用的文件，留着只会混淆"到底发布了什么"。
        # 到期保留：产物还有用，人要能看见它。
        _discard_own_file(settings, str(run["artifact_path"] or ""), "")

    if not exc.record:
        return {"status": "lost", "run_id": run_id, "reason": exc.reason}
    if exc.status == "storage_retry":
        return {"status": "storage_failed", "run_id": run_id, "reason": exc.reason}
    if exc.status == "expired_pending":
        return {"status": "expired_pending", "run_id": run_id, "reason": exc.reason}
    return {"status": "aborted", "run_id": run_id, "reason": exc.reason}


def _publish_decline(
    settings: Settings, run_id: str, *, now: str | None = None,
    allow_expired: bool = False,
) -> dict[str, Any]:
    """DECLINE：不释放材料、不改状态，只记次数与理由。

    核验与记账在**同一个事务**里：核验完到写下去之间不留空档。否则"刚核验完
    就到期"仍会被记成一次有效拒绝，而拒绝是要影响这些材料后续怎么被处理的。

    材料继续等下一轮扫描：**没有新增材料或显式重评，不会重复调用模型**
    （靠 input_digest 去重，不靠冷却时间）。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            stamp = _now(now)
            run = _load_active_run(conn, run_id, allow_expired=allow_expired)
            topic = _verify_publishable_round(
                conn, run, stamp, allow_expired=allow_expired,
            )
            _verify_frozen_input(conn, run, topic)
            # 人工接受是把"当时为什么没发出去"这件事了结掉：error 留着会让一条
            # 已经发布的记录继续写着"到期后拒绝发布"。
            clear_error = ", error=NULL" if allow_expired else ""
            updated = conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='declined', finished_at=?"
                + clear_error + " WHERE id=? AND status IN ("
                + _active_states_sql(allow_expired) + ") AND token=?",
                (stamp, run_id, str(run["token"])),
            ).rowcount
            if updated == 0:
                raise _Abort("lease_lost", record=False)
            promoted = conn.execute(
                "UPDATE daily_topics SET decline_count=decline_count+1, last_declined_at=?, "
                "updated_at=? WHERE id=? AND status='candidate' AND current_round_no=?",
                (stamp, stamp, str(topic["id"]), int(run["round_no"])),
            ).rowcount
            if promoted == 0:
                raise _Abort("round_changed")
            reason = str(json.loads(run["artifact_json"] or "{}").get("reason") or "")
            daily_materials._event(
                conn, persona_id=str(run["persona_id"]),
                event_type="daily.topic.synthesis.declined",
                payload={"topic_id": str(topic["id"]), "round_no": int(run["round_no"]),
                         "run_id": run_id, "reason": reason[:300]},
            )
        return {"status": "declined", "run_id": run_id}
    except _Abort as exc:
        return _settle_abort(settings, run_id, exc, _now(now))
    finally:
        conn.close()


def _publish_create(
    settings: Settings, run_id: str, *, body: str, now: str | None = None,
    allow_expired: bool = False,
) -> dict[str, Any]:
    """建摘要 v1、记来源与处理结果、把候选转正——**同一次提交**。

    摘要创建成功与 candidate→active 必须一致提交：任何一步不成立就整笔回滚，
    不留"有摘要但还是候选"或"正式主题却没有摘要"的中间态。

    三样核验都在这个事务里做，且都在写入之前：处理权（run 还在活跃状态）、
    期限与轮次、冻结输入是否还原得出来。核验和写入分在两个事务里，中间的
    空档就足够让"改判""到期""换版"发生，而写下去的东西还当自己是有效的。
    """
    persona_id = ""
    topic_id = ""
    revision_id = ""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            stamp = _now(now)
            run = _load_active_run(conn, run_id, allow_expired=allow_expired)
            topic = _verify_publishable_round(
                conn, run, stamp, allow_expired=allow_expired,
            )
            members = _verify_frozen_input(conn, run, topic)
            artifact = json.loads(run["artifact_json"] or "{}")

            persona_id = str(run["persona_id"])
            topic_id = str(topic["id"])
            round_no = int(run["round_no"])
            revision_id = str(run["artifact_revision_id"])
            relative_path = str(run["artifact_path"] or "")
            sha = str(run["artifact_sha256"] or "")
            by_id = {member["material_id"]: member for member in members}
            cited_by_material = {
                str(item["material_id"]): sorted(set(int(ref) for ref in item["paragraphs"]))
                for item in artifact["cited"]
            }
            for material_id in cited_by_material:
                if material_id not in by_id:
                    raise _Abort("input_changed")

            clear_error = ", error=NULL" if allow_expired else ""
            if conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='published', finished_at=?"
                + clear_error + " WHERE id=? AND status IN ("
                + _active_states_sql(allow_expired) + ") AND token=?",
                (stamp, run_id, str(run["token"])),
            ).rowcount == 0:
                raise _Abort("lease_lost", record=False)

            digest = conn.execute(
                "SELECT * FROM daily_topic_digests WHERE topic_id=?", (topic_id,)
            ).fetchone()
            if digest is None:
                digest_id = new_id("digest")
                conn.execute(
                    "INSERT INTO daily_topic_digests "
                    "(id,persona_id,topic_id,current_revision_id,status,created_at,updated_at) "
                    "VALUES (?,?,?,NULL,'ok',?,?)",
                    (digest_id, persona_id, topic_id, stamp, stamp),
                )
                digest = conn.execute(
                    "SELECT * FROM daily_topic_digests WHERE id=?", (digest_id,)
                ).fetchone()
            if digest["current_revision_id"] is not None:
                # 已经有摘要了：候选不该再建第二份（只能说明状态被别人先推了）。
                raise _Abort("already_published")

            conn.execute(
                "INSERT INTO daily_topic_digest_revisions "
                "(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,"
                "body_chars,state,model_role,prompt_version,created_at) "
                "VALUES (?,?,?,?,1,?,?,?,?,'current',?,?,?)",
                (revision_id, str(digest["id"]), persona_id, topic_id,
                 str(artifact["title"])[:120], relative_path, sha, len(body),
                 DIGEST_ROLE, PROMPT_VERSION, stamp),
            )
            conn.execute(
                "UPDATE daily_topic_digests SET current_revision_id=?, updated_at=? WHERE id=?",
                (revision_id, stamp, str(digest["id"])),
            )
            # 摘要首版发布：召回索引任务同事务登记（docs/26 §五）。
            recall_index.enqueue_for_digest(
                conn, settings, persona_id=persona_id, topic_id=topic_id,
                digest_id=str(digest["id"]), revision_id=revision_id, body_sha256=sha,
            )

            # 被引用的材料：写来源（段落快照）+ synthesized。
            for material_id, paragraphs in cited_by_material.items():
                member = by_id[material_id]
                disposition_id = _write_disposition(
                    conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
                    member=member, outcome="synthesized", revision_id=revision_id, now=stamp,
                )
                conn.execute(
                    "INSERT INTO daily_topic_digest_sources "
                    "(id,revision_id,persona_id,topic_id,material_id,material_revision_id,"
                    "judgement_id,disposition_id,cited_paragraphs,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (new_id("digestsrc"), revision_id, persona_id, topic_id, material_id,
                     member["revision_id"], member["judgement_id"], disposition_id,
                     json.dumps(paragraphs), stamp),
                )
            # 送进模型但没被引用的材料：**已评估、未采用**。不写来源，也不假装
            # 它进了摘要；下次不再重问同一份输入。
            for member in members:
                if member["material_id"] in cited_by_material:
                    continue
                _write_disposition(
                    conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
                    member=member, outcome="considered", revision_id=None, now=stamp,
                )

            if conn.execute(
                "UPDATE daily_topics SET status='active', promoted_at=?, "
                "synthesis_blocked_at=NULL, synthesis_blocked_reason=NULL, updated_at=? "
                "WHERE id=? AND status='candidate' AND current_round_no=?",
                (stamp, stamp, topic_id, round_no),
            ).rowcount == 0:
                raise _Abort("round_changed")

            # 这一轮以"建成了摘要"结束：账本记下终点，材料与产物按 round_no 仍可回看。
            daily_materials.close_round_row(
                conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
                started_at=str(topic["round_started_at"]),
                expires_at=str(topic["round_expires_at"]),
                reason="published", detail=f"revision {revision_id}", now=stamp,
            )

            conn.execute(
                "UPDATE daily_topic_synthesis_runs SET result_digest_revision_id=? "
                "WHERE id=?",
                (revision_id, run_id),
            )
            daily_materials._event(
                conn, persona_id=persona_id, event_type="daily.topic.digest.created",
                payload={"topic_id": topic_id, "round_no": round_no,
                         "revision_id": revision_id, "sources": len(cited_by_material),
                         "considered": len(members) - len(cited_by_material)},
            )
        return {"status": "published", "run_id": run_id,
                "topic_id": topic_id, "revision_id": revision_id,
                "sources": len(cited_by_material),
                "considered": len(members) - len(cited_by_material)}
    except _Abort as exc:
        return _settle_abort(settings, run_id, exc, _now(now))
    finally:
        conn.close()


def _write_disposition(
    conn, *, persona_id: str, topic_id: str, round_no: int, member: dict[str, Any],
    outcome: str, revision_id: str | None, now: str,
) -> str:
    """写一条处理结果。段落集合取**当时的判定快照**，不存引用。

    后续补判会把判定行的 ``paragraph_refs`` 合并变长；若只存 judgement_id 再
    回读，这条"当时处理了哪几段"就会跟着变，新段落会被误当成已处理过。
    """
    attempt_no = int(conn.execute(
        "SELECT COALESCE(MAX(attempt_no),0)+1 FROM daily_material_dispositions "
        "WHERE material_id=? AND topic_id=? AND topic_round_no=?",
        (member["material_id"], topic_id, round_no),
    ).fetchone()[0])
    disposition_id = new_id("disposition")
    conn.execute(
        "INSERT INTO daily_material_dispositions "
        "(id,persona_id,material_id,topic_id,topic_round_no,judgement_id,"
        "judgement_paragraphs,attempt_no,is_current,outcome,digest_revision_id,"
        "reason,closed_at) "
        "VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?)",
        (disposition_id, persona_id, member["material_id"], topic_id, round_no,
         member["judgement_id"], json.dumps(member["judgement_paragraphs"]),
         attempt_no, outcome, revision_id, "", now),
    )
    return disposition_id


# ─────────────────────────────────────────────────────────────
# 失败与租约
# ─────────────────────────────────────────────────────────────
def _finish_run(
    settings: Settings, claimed: dict[str, Any], *, status: str, reason: str,
    input_chars: int | None = None, now: str | None = None,
) -> str:
    """收尾一次 run。**必须带 token**：失去处理权的任务不能改别人的状态。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            stamp = _now(now)
            params: list[Any] = [status, reason[:300], stamp, str(claimed["run_id"]),
                                 str(claimed["token"])]
            sql = (
                "UPDATE daily_topic_synthesis_runs SET status=?, error=?, finished_at=? "
                "WHERE id=? AND token=? AND status IN ('running','artifact_ready')"
            )
            if input_chars is not None:
                sql = (
                    "UPDATE daily_topic_synthesis_runs SET status=?, error=?, finished_at=?, "
                    "input_chars=? WHERE id=? AND token=? "
                    "AND status IN ('running','artifact_ready')"
                )
                params = [status, reason[:300], stamp, input_chars,
                          str(claimed["run_id"]), str(claimed["token"])]
            updated = conn.execute(sql, params).rowcount
            if updated == 0:
                return "lost"
            daily_materials._event(
                conn, persona_id=str(claimed["topic"]["persona_id"]),
                event_type="daily.topic.synthesis.failed",
                payload={"topic_id": str(claimed["topic"]["id"]),
                         "run_id": str(claimed["run_id"]), "status": status,
                         "reason": reason[:300]},
            )
        return "finished"
    finally:
        conn.close()


def _mark_blocked(settings: Settings, topic: dict[str, Any], reason: str, now: str) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _blocked(conn, topic, reason, now)
    finally:
        conn.close()


def _maybe_block_after_failures(
    settings: Settings, topic: dict[str, Any], now: str | None = None,
) -> None:
    """同一冻结输入失败到上限就停下，别在每个 tick 重试。

    置 blocked 之后到期扫描**不释放**它：失败是"还没判断成功"，不是
    "这个主题不值得存在"。恢复要人显式按一下（``resume_blocked``）。

    计数口径必须和 ``_last_runs`` 完全一致，否则会自相矛盾：
    * 只数 ``failed``，不数 ``aborted``（容量装不下、材料不可读、输入变了、
      到期后返回，都是主动放弃，不是模型不稳）；
    * 只数 ``synthesis_resumed_at`` 之后的（人工恢复等于重新开始，恢复前的
      旧失败不能立刻把它再按回 blocked）。
    """
    conn = connect(settings.db_path)
    try:
        fresh = conn.execute(
            "SELECT * FROM daily_topics WHERE id=?", (str(topic["id"]),),
        ).fetchone()
        if fresh is None:
            return
        round_no = int(fresh["current_round_no"])
        row = conn.execute(
            "SELECT input_digest FROM daily_topic_synthesis_runs "
            "WHERE topic_id=? AND round_no=? ORDER BY attempt_no DESC LIMIT 1",
            (str(topic["id"]), round_no),
        ).fetchone()
        if row is None:
            return
        failures = int(conn.execute(
            "SELECT COUNT(*) FROM daily_topic_synthesis_runs "
            "WHERE topic_id=? AND round_no=? AND input_digest=? AND status='failed' "
            "AND started_at>?",
            (str(topic["id"]), round_no, str(row["input_digest"]),
             str(fresh["synthesis_resumed_at"] or "")),
        ).fetchone()[0])
        if failures >= settings.topic_digest_attempts:
            with tx(conn):
                _blocked(conn, dict(fresh), f"同一输入已失败 {failures} 次", _now(now))
    finally:
        conn.close()


def reclaim_expired_leases(settings: Settings, *, now: str | None = None) -> dict[str, int]:
    """回收超时的租约。

    不回收会怎样：``uq_daily_topic_synthesis_active`` 这个部分唯一索引会一直被
    一行死掉的 ``running`` 占着，该候选既不能再综合、也无法被正常处理。
    有产物（``artifact_json`` 已写）的转 ``artifact_ready`` 保留、可恢复；
    没有的记 ``failed``，计入"同一输入的失败次数"。

    **``kind='update'`` 的任务不在这里判失败**（v108）：更新任务的"租约过期"只说明
    执行者不在了，它已经落库的覆盖结论还是好的，下一趟由 ``daily_topic_coverage``
    接手接着跑（只补没写的那几份）。把这种任务记成 ``failed``，等于把已经花掉的
    模型调用和证据一起抹掉，还会让"同一份输入已失败 N 次"被凭空加上一次。
    它也不会永远赖着：接手方按 ``coverage_attempts`` 计数，到上限自己收成 failed。
    """
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            kept = conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='artifact_ready', "
                "error='lease_expired', finished_at=? "
                "WHERE status='running' AND lease_until<=? AND artifact_json IS NOT NULL",
                (stamp, stamp),
            ).rowcount
            dropped = conn.execute(
                "UPDATE daily_topic_synthesis_runs SET status='failed', "
                "error='lease_expired', finished_at=? "
                "WHERE status='running' AND lease_until<=? AND artifact_json IS NULL "
                "AND kind='create'",
                (stamp, stamp),
            ).rowcount
        return {"kept": kept, "dropped": dropped}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 到期
# ─────────────────────────────────────────────────────────────
def _unregistered_pending(conn, persona_id: str, topic_id: str, round_no: int) -> int:
    """多少份材料在等这个主题，却**没登记进本轮**。

    v105 之前建立的候选没有 ``daily_topic_round_materials`` 行：按
    ``_round_members`` 看是"本轮 0 份材料"，直接归档会把一堆还在等的材料
    当成"没攒够"扔掉。这里只数不改——数出来就说明该走
    ``backfill_round_members`` 显式纳入，而不是按零材料释放。

    口径和 ``_round_members`` 的前四道筛选一致（T1 仍有效、当前判定指向本
    主题、assign/propose），第五道换成"没有任何终态处理记录"：释放过、综合
    过的材料即使没登记，也不许借这条口子回流。
    """
    return int(conn.execute(
        "SELECT COUNT(*) FROM daily_material_pool p"
        " JOIN daily_memories m ON m.id = p.memory_id AND m.persona_id = p.persona_id"
        " JOIN daily_memory_revisions r ON r.id = p.revision_id AND r.memory_id = p.memory_id"
        " JOIN daily_material_judgements j ON j.material_id = p.id"
        "      AND j.topic_id = ? AND j.is_current = 1"
        " WHERE p.persona_id = ? AND m.status = 'active'"
        "   AND m.current_revision_id = p.revision_id AND r.state = 'current'"
        "   AND j.judgement IN ('assign','propose')"
        "   AND NOT EXISTS (SELECT 1 FROM daily_topic_round_materials rm"
        "       WHERE rm.topic_id = ? AND rm.material_id = p.id)"
        "   AND NOT EXISTS (SELECT 1 FROM daily_material_dispositions d"
        "       WHERE d.material_id = p.id AND d.topic_id = ?"
        "         AND d.outcome IN ("
        + ",".join("?" for _ in TERMINAL_OUTCOMES) + "))",
        (topic_id, persona_id, topic_id, topic_id, *TERMINAL_OUTCOMES),
    ).fetchone()[0])


def backfill_round_members(
    settings: Settings, *, persona_id: str | None = None, topic_id: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """把「在等这个主题、但没登记进本轮」的现存材料补记进**当前轮**。

    为什么需要它：轮次成员只在材料**第一次被归入主题**时写
    （``daily_materials._record_round_member``），v105 之前建立的候选一份成员
    行都没有——不补的话 ``_round_members`` 恒为空，阈值永远不达标，候选到期
    就按"0 份材料"归档，而材料其实一直在等。

    补的时候守两条，防止它变成变相的历史改写：
    * 只碰 ``candidate`` 主题的**当前轮**，不动 active / archived；
    * 只补没有终态处理记录的材料（释放过、综合过的不会回来，轮次不回流）。

    这是给存量候选的一次性显式动作，不做自动迁移：哪些旧材料"真的算这一轮"
    是产品决定，不是代码能替人拍的。
    """
    stamp = _now(now)
    conn = connect(settings.db_path)
    added_by_topic: dict[str, int] = {}
    try:
        sql = "SELECT * FROM daily_topics WHERE status='candidate'"
        params: list[Any] = []
        if persona_id is not None:
            sql += " AND persona_id=?"
            params.append(persona_id)
        if topic_id is not None:
            sql += " AND id=?"
            params.append(topic_id)
        rows = [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
        for topic in rows:
            tid = str(topic["id"])
            pid = str(topic["persona_id"])
            round_no = int(topic["current_round_no"])
            with tx(conn):
                # 先选出「该补谁」，再逐行发号插入：主键是 Python 侧生成的随机 id，
                # 写进 INSERT ... SELECT 的参数里只会求值一次，多行共用同一个 id
                # 就会被 UNIQUE 撞掉、再由 OR IGNORE 静默吞掉——一次只补进一行，
                # 剩下的一直在等，直到下一次人工再点一遍。**两条语句必须在同一个
                # 事务里**：选和插之间若有人登记或释放，补进来的就是过期名单。
                pending = conn.execute(
                    "SELECT p.id AS material_id, j.id AS judgement_id "
                    "FROM daily_material_pool p"
                    " JOIN daily_memories m ON m.id = p.memory_id AND m.persona_id = p.persona_id"
                    " JOIN daily_memory_revisions r ON r.id = p.revision_id AND r.memory_id = p.memory_id"
                    " JOIN daily_material_judgements j ON j.material_id = p.id"
                    "      AND j.topic_id = ? AND j.is_current = 1"
                    " WHERE p.persona_id = ? AND m.status = 'active'"
                    "   AND m.current_revision_id = p.revision_id AND r.state = 'current'"
                    "   AND j.judgement IN ('assign','propose')"
                    "   AND NOT EXISTS (SELECT 1 FROM daily_topic_round_materials rm"
                    "       WHERE rm.topic_id = ? AND rm.material_id = p.id)"
                    "   AND NOT EXISTS (SELECT 1 FROM daily_material_dispositions d"
                    "       WHERE d.material_id = p.id AND d.topic_id = ?"
                    "         AND d.outcome IN ("
                    + ",".join("?" for _ in TERMINAL_OUTCOMES) + "))"
                    " ORDER BY p.id",
                    (tid, pid, tid, tid, *TERMINAL_OUTCOMES),
                ).fetchall()
                added = 0
                for row in pending:
                    added += int(conn.execute(
                        "INSERT OR IGNORE INTO daily_topic_round_materials "
                        "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (new_id("roundmat"), pid, tid, round_no,
                         str(row["material_id"]), str(row["judgement_id"]), stamp),
                    ).rowcount)
                added_by_topic[tid] = added
        return {"added": added_by_topic, "checked": len(rows), "now": stamp}
    finally:
        conn.close()


def expire_candidates(
    settings: Settings, *, persona_id: str | None = None, now: str | None = None,
) -> dict[str, Any]:
    """到期扫描：结束这一轮积累，释放该目标的待处理关联。

    只在两种情况下释放：
    * 本轮成员不足阈值（材料本来就不够）；
    * 同一份有效输入已经被大模型 DECLINE（问过了，答的是"暂不建"）。

    其余情况一律 **blocked 不释放**：模型/容量/存储故障还没取得有效判断，
    那不叫"不值得建立主题"；有活跃租约的任务不打断；有到期后返回的产物
    留在 ``expired_pending`` 等处理。**到期永远不写 reject。**

    还有一条：本轮成员是 0、但有材料在等（成员行没登记的历史候选）也**不释放**
    ——按"0 份材料"归档等于把没数过的材料当不存在，那是 M-105 的坑，得先显式
    纳入（``backfill_round_members``）再谈到期。
    """
    stamp = _now(now)
    released: list[str] = []
    blocked: list[str] = []
    skipped: list[str] = []
    conn = connect(settings.db_path)
    try:
        sql = (
            "SELECT * FROM daily_topics WHERE status='candidate' AND round_expires_at<=?"
        )
        params: list[Any] = [stamp]
        if persona_id is not None:
            sql += " AND persona_id=?"
            params.append(persona_id)
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        for topic in rows:
            topic_id = str(topic["id"])
            round_no = int(topic["current_round_no"])
            active = conn.execute(
                "SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? "
                "AND status IN ('running','artifact_ready') AND lease_until>? LIMIT 1",
                (topic_id, stamp),
            ).fetchone()
            if active is not None:
                # 有有效租约：不释放、不打断。它要么发布成功（转 active），
                # 要么自己发现过期而放弃，之后由下一轮扫描处理。
                skipped.append(topic_id)
                continue
            members = _round_members(conn, str(topic["persona_id"]), topic_id, round_no)
            if not _threshold_met(members, settings):
                waiting = _unregistered_pending(
                    conn, str(topic["persona_id"]), topic_id, round_no,
                )
                if waiting:
                    # 还有没数进去的材料在等：这不是"攒不够"，是账没记上。
                    # 归档会把它们连着主题一起埋掉——拦下来，等人显式纳入。
                    reason = f"{waiting} 份材料未登记进本轮，需显式纳入后再处理"
                    already = (topic.get("synthesis_blocked_at")
                               and str(topic.get("synthesis_blocked_reason") or "") == reason)
                    if not already:
                        with tx(conn):
                            _blocked(conn, topic, reason, stamp)
                    blocked.append(topic_id)
                    continue
                _release(settings, conn, topic, "insufficient_materials", stamp)
                released.append(topic_id)
                continue
            config = _config_snapshot(settings, {"model": ""})
            digest = _digest_of(_input_snapshot(members, config))
            declined = conn.execute(
                "SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? AND round_no=? "
                "AND input_digest=? AND status='declined' LIMIT 1",
                (topic_id, round_no, digest),
            ).fetchone()
            if declined is not None:
                _release(settings, conn, topic, "declined", stamp)
                released.append(topic_id)
                continue
            pending = conn.execute(
                "SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? AND round_no=? "
                "AND status='expired_pending' LIMIT 1", (topic_id, round_no),
            ).fetchone()
            reason = "到期后返回的产物待处理" if pending is not None else "尚未取得有效判断"
            already = (topic.get("synthesis_blocked_at")
                       and str(topic.get("synthesis_blocked_reason") or "") == reason)
            if not already:
                with tx(conn):
                    _blocked(conn, topic, reason, stamp)
            blocked.append(topic_id)
        return {"released": released, "blocked": blocked, "skipped": skipped,
                "checked": len(rows)}
    finally:
        conn.close()


def _release(
    settings: Settings, conn, topic: dict[str, Any], reason: str, now: str,
) -> None:
    """结束本轮：归档 + 给每份仍有待处理的材料写 released_expired。"""
    topic_id = str(topic["id"])
    persona_id = str(topic["persona_id"])
    round_no = int(topic["current_round_no"])
    members = _round_members(conn, persona_id, topic_id, round_no)
    with tx(conn):
        updated = conn.execute(
            "UPDATE daily_topics SET status='archived', updated_at=? "
            "WHERE id=? AND status='candidate' AND current_round_no=? "
            "AND round_expires_at<=?",
            (now, topic_id, round_no, now),
        ).rowcount
        if updated == 0:
            return
        # 结束原因写进账本：到期释放与"问过了、答的是不建"是两件不同的事，
        # 只留在事件里，之后按轮次回看就分不出来。
        daily_materials.close_round_row(
            conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
            started_at=str(topic["round_started_at"]),
            expires_at=str(topic["round_expires_at"]),
            reason="declined" if reason == "declined" else "released_expired",
            detail=reason, now=now,
        )
        for member in members:
            _write_disposition(
                conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
                member=member, outcome="released_expired", revision_id=None, now=now,
            )
        daily_materials._event(
            conn, persona_id=persona_id, event_type="daily.topic.round.closed",
            payload={"topic_id": topic_id, "round_no": round_no, "reason": reason,
                     "released_materials": len(members),
                     "decline_count": int(topic.get("decline_count") or 0)},
        )


def resume_blocked(settings: Settings, topic_id: str, *, now: str | None = None) -> dict[str, Any]:
    """解除受阻（内部恢复入口；本步不做界面）。

    **它不是过期候选的恢复入口**：清掉标记之后，
    claim_candidate 仍会因为 round_expires_at <= now 直接跳过，
    下一 tick 的到期扫描又会把 blocked 写回来。到期/已释放的候选
    要走 daily_topic_recovery.reopen_round（人工开新一轮）。

    恢复**不消耗**模型调用额度：它只是清掉 blocked 标记，下一次扫描会按正常的
    次数与间隔重试。存储/发布失败的产物恢复走 ``publish_artifact``，同样不调模型。
    """
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            updated = conn.execute(
                "UPDATE daily_topics SET synthesis_blocked_at=NULL, "
                "synthesis_blocked_reason=NULL, synthesis_resumed_at=?, updated_at=? WHERE id=?",
                (stamp, stamp, topic_id),
            ).rowcount
        return {"status": "resumed" if updated else "not_found", "topic_id": topic_id}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 一轮扫描
# ─────────────────────────────────────────────────────────────
def run_digest_round(
    settings: Settings, *, persona_id: str | None = None, limit: int | None = None,
    request_model: Callable[[dict[str, Any], list[dict[str, Any]]], str] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """一次 tick：先回收租约，再到期，再恢复产物、综合。顺序固定。

    先到期后综合：不这样的话，一个已经过期的候选还能在同一 tick 里被领走，
    下一个 tick 又要为它走一遍"到期后返回、拒绝发布"的流程。

    时间参数**原样下传**，不在开头折算成固定 stamp：一次 tick 里模型可能跑
    几分钟，每个阶段（回收、到期、发布）各自取当下时刻，到期判定才作数。
    """
    state = digest_settings_state(settings)
    summary: dict[str, Any] = {"status": "ok", "reclaimed": 0, "expired": 0,
                               "blocked": 0, "skipped_lease": 0, "recovered": 0,
                               "published": 0, "declined": 0, "failed": 0, "runs": 0}
    if not state["configured"]:
        summary.update(status="paused", reason=state["reason"])
        return summary

    reclaimed = reclaim_expired_leases(settings, now=now)
    summary["reclaimed"] = reclaimed["kept"] + reclaimed["dropped"]

    expired = expire_candidates(settings, persona_id=persona_id, now=now)
    summary["expired"] = len(expired["released"])
    summary["blocked"] = len(expired["blocked"])
    summary["skipped_lease"] = len(expired["skipped"])

    # 产物恢复：模型已经返回过、正文在库里，发布不用再调模型。只捡租约已到
    # 期的，不去跟一个正在收尾的尝试抢。
    for run_id in _recoverable_runs(settings, persona_id=persona_id, now=now):
        outcome = publish_artifact(settings, run_id, now=now)
        if str(outcome.get("status")) == "published":
            summary["recovered"] += 1
        else:
            summary["failed"] += 1

    budget = limit or 10
    while summary["runs"] < budget:
        outcome = run_synthesis(
            settings, persona_id=persona_id, request_model=request_model, now=now,
        )
        if outcome.get("status") in {"idle", "paused"}:
            break
        summary["runs"] += 1
        status = str(outcome.get("status"))
        if status == "published":
            summary["published"] += 1
            break  # 一次只发布一份，给下一次 tick 留余地
        if status == "declined":
            summary["declined"] += 1
            continue
        if status in {"failed", "aborted", "blocked", "expired_pending",
                      "storage_failed", "lost"}:
            summary["failed"] += 1
            continue
        break
    return summary


def _recoverable_runs(
    settings: Settings, *, persona_id: str | None = None, now: str | None = None,
) -> list[str]:
    """能走"零模型调用"恢复的 run：artifact_ready 且租约已到期。"""
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        sql = (
            "SELECT id FROM daily_topic_synthesis_runs WHERE status='artifact_ready' "
            "AND artifact_decision IS NOT NULL AND lease_until<=?"
        )
        params: list[Any] = [stamp]
        if persona_id is not None:
            sql += " AND persona_id=?"
            params.append(persona_id)
        sql += " ORDER BY started_at LIMIT 5"
        return [str(row["id"]) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


class DigestLoop:
    """周期跑综合与到期。与判定循环分开：两个都是网络调用，塞一起会互相拖。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.topic_digest_interval_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, Any] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="topic-digest", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_summary = run_digest_round(self.settings)
            except Exception:  # noqa: BLE001 — 线程不能死，下一轮继续
                log.exception("主题综合一轮失败")


# ─────────────────────────────────────────────────────────────
# 只读查询（面板）
# ─────────────────────────────────────────────────────────────
def topics_overview(settings: Settings, persona_id: str, *, now: str | None = None) -> dict[str, Any]:
    """只读：候选（等待天数、本轮材料数、受阻原因）与已转正主题（摘要标题）。"""
    stamp = _now(now)
    conn = connect(settings.db_path)
    try:
        candidates = []
        for row in conn.execute(
            "SELECT * FROM daily_topics WHERE persona_id=? AND status='candidate' "
            "ORDER BY round_started_at DESC", (persona_id,),
        ).fetchall():
            topic = dict(row)
            round_no = int(topic["current_round_no"])
            members = _round_members(conn, persona_id, str(topic["id"]), round_no)
            candidates.append({
                "id": str(topic["id"]),
                "name": str(topic["name"]),
                "round_no": round_no,
                "round_started_at": str(topic["round_started_at"]),
                "round_expires_at": str(topic["round_expires_at"]),
                "pending_materials": len(members),
                "total_materials": _round_member_count(conn, persona_id, str(topic["id"]), round_no),
                "decline_count": int(topic["decline_count"]),
                "last_declined_at": topic["last_declined_at"],
                "blocked_reason": topic["synthesis_blocked_reason"],
                "blocked_at": topic["synthesis_blocked_at"],
                "days_pending": _days_between(str(topic["round_started_at"]), stamp),
                "last_run": _last_run_view(conn, str(topic["id"])),
                "threshold": {"min_materials": settings.topic_digest_min_materials,
                              "min_paragraphs": settings.topic_digest_min_paragraphs},
            })
        active = []
        for row in conn.execute(
            "SELECT t.id,t.name,t.promoted_at,d.id AS digest_id,d.current_revision_id,"
            " r.title AS digest_title,r.body_chars,r.created_at AS revision_created_at"
            " FROM daily_topics t"
            " LEFT JOIN daily_topic_digests d ON d.topic_id=t.id"
            " LEFT JOIN daily_topic_digest_revisions r ON r.id=d.current_revision_id"
            " WHERE t.persona_id=? AND t.status='active'"
            " ORDER BY t.promoted_at DESC", (persona_id,),
        ).fetchall():
            active.append({
                "id": str(row["id"]), "name": str(row["name"]),
                "promoted_at": row["promoted_at"],
                "digest_id": row["digest_id"],
                "current_revision_id": row["current_revision_id"],
                "digest_title": row["digest_title"],
                "digest_chars": int(row["body_chars"] or 0),
                "digest_created_at": row["revision_created_at"],
            })
        return {"persona_id": persona_id, "candidates": candidates, "active": active,
                "digest": digest_settings_state(settings),
                "digest_enabled_setting": bool(settings.topic_digest_enabled),
                # 配置项与进程是两件事：这里给的是"最近有没有进程写心跳"，
                # 页面据此才敢说循环到底在不在跑。
                "worker": worker_heartbeat.read(settings),
                "candidate_ttl_days": int(settings.material_candidate_ttl_days)}
    finally:
        conn.close()


def _days_between(start: str, now: str) -> float:
    try:
        left = datetime.fromisoformat(start.replace("Z", "+00:00"))
        right = datetime.fromisoformat(now.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return round(max((right - left).total_seconds(), 0.0) / 86400, 1)


def _last_run_view(conn, topic_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT status,reason,error,started_at,finished_at FROM daily_topic_synthesis_runs "
        "WHERE topic_id=? ORDER BY started_at DESC LIMIT 1", (topic_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def read_digest(settings: Settings, persona_id: str, topic_id: str) -> dict[str, Any]:
    """只读：当前摘要正文 + 来源清单（材料、T1 revision、引用段号）。

    来源从 ``digest_sources`` 读**冻结的快照**，不回读判定行：判定行会被补判
    合并，回读会让"这一版摘要依据了什么"随时间变化。
    """
    conn = connect(settings.db_path)
    try:
        topic = conn.execute(
            "SELECT id,name,status,promoted_at FROM daily_topics WHERE id=? AND persona_id=?",
            (topic_id, persona_id),
        ).fetchone()
        if topic is None:
            raise NotFound("主题不存在或不属于该人格")
        digest = conn.execute(
            "SELECT * FROM daily_topic_digests WHERE topic_id=?", (topic_id,)
        ).fetchone()
        if digest is None or digest["current_revision_id"] is None:
            return {"topic": dict(topic), "digest": None, "revision": None,
                    "body": None, "sources": []}
        revision = conn.execute(
            "SELECT * FROM daily_topic_digest_revisions WHERE id=?",
            (str(digest["current_revision_id"]),),
        ).fetchone()
        if revision is None:
            raise ServiceUnavailable("摘要头指向的版本不存在；已保留现场")
        sources = []
        for row in conn.execute(
            "SELECT s.material_id,s.material_revision_id,s.judgement_id,"
            " s.cited_paragraphs,p.memory_id,m.title AS memory_title,p.paragraph_count,"
            " (SELECT dd.conversation_id FROM daily_distillations dd"
            "   WHERE dd.t1_memory_id = p.memory_id LIMIT 1) AS conversation_id"
            " FROM daily_topic_digest_sources s"
            " JOIN daily_material_pool p ON p.id=s.material_id"
            " JOIN daily_memories m ON m.id=p.memory_id"
            " WHERE s.revision_id=? ORDER BY s.created_at, s.material_id",
            (str(revision["id"]),),
        ).fetchall():
            sources.append({
                "material_id": str(row["material_id"]),
                "memory_id": str(row["memory_id"]),
                "memory_title": str(row["memory_title"]),
                "material_revision_id": str(row["material_revision_id"]),
                "judgement_id": str(row["judgement_id"]),
                "cited_paragraphs": [int(ref) for ref in json.loads(row["cited_paragraphs"])],
                "paragraph_count": int(row["paragraph_count"]),
                # 可空：人工创建/修订的 T1 没有蒸馏记录，但 sources 仍能经
                # daily_memory_sources 追到 T0。
                "conversation_id": row["conversation_id"],
            })
    finally:
        conn.close()
    try:
        body = _read_digest_file(settings, str(revision["relative_path"]),
                                 str(revision["sha256"]))
    except (ServiceUnavailable, Conflict) as exc:
        raise ServiceUnavailable("摘要正文文件缺失或校验失败；已保留现场") from exc
    return {"topic": dict(topic), "digest": dict(digest), "revision": dict(revision),
            "body": body, "sources": sources}


# ─────────────────────────────────────────────────────────────
# 主动查询：主题摘要只读视图（docs/26 §十）
# ─────────────────────────────────────────────────────────────
# 追溯链：摘要 revision → 直接/沿革来源（材料 + T1 revision + 引用段号）
# → read_memory_sources → T0 原文。这里只负责链的前两环；来源行读的是
# digest_sources 的冻结快照，与 read_digest 同一立场。


def _digest_head(conn, persona_id: str, topic_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT t.id AS topic_id,t.name AS topic_name,t.status AS topic_status,"
        " d.id AS digest_id,d.current_revision_id,d.status AS digest_status"
        " FROM daily_topics t LEFT JOIN daily_topic_digests d ON d.topic_id=t.id"
        " WHERE t.id=? AND t.persona_id=?",
        (topic_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("主题不存在或不属于该人格")
    return dict(row)


def _digest_source_groups(conn, revision_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """一版摘要的来源明细，直接引用与沿革继承分开返回。"""
    direct: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT s.material_id,s.material_revision_id,s.judgement_id,s.cited_paragraphs,"
        " s.carried_from_revision_id,p.memory_id,m.title AS memory_title,p.paragraph_count"
        " FROM daily_topic_digest_sources s"
        " JOIN daily_material_pool p ON p.id=s.material_id"
        " JOIN daily_memories m ON m.id=p.memory_id"
        " WHERE s.revision_id=? ORDER BY s.created_at, s.material_id",
        (revision_id,),
    ).fetchall():
        item = {
            "material_id": str(row["material_id"]),
            "memory_id": str(row["memory_id"]),
            "memory_title": str(row["memory_title"]),
            "memory_revision_id": str(row["material_revision_id"]),
            "judgement_id": str(row["judgement_id"]),
            "cited_paragraphs": [int(ref) for ref in json.loads(row["cited_paragraphs"])],
            "paragraph_count": int(row["paragraph_count"]),
        }
        if row["carried_from_revision_id"]:
            carried.append(item)
        else:
            direct.append(item)
    return direct, carried


def _digest_revision_row(conn, topic_id: str, revision_id: str):
    row = conn.execute(
        "SELECT * FROM daily_topic_digest_revisions WHERE id=? AND topic_id=?",
        (revision_id, topic_id),
    ).fetchone()
    if row is None:
        raise NotFound("摘要版本不存在或不属于该主题")
    return row


def list_digest_summaries(
    settings: Settings, persona_id: str, *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    """主动查询目录：有摘要的主题与其当前版本信息，不含正文。"""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT t.id AS topic_id,t.name AS topic_name,t.status AS topic_status,"
            " d.id AS digest_id,d.current_revision_id,d.updated_at AS digest_updated_at,"
            " r.revision_no,r.title AS revision_title"
            " FROM daily_topics t"
            " JOIN daily_topic_digests d ON d.topic_id=t.id"
            " LEFT JOIN daily_topic_digest_revisions r ON r.id=d.current_revision_id"
            " WHERE t.persona_id=? ORDER BY t.created_at, t.id LIMIT ? OFFSET ?",
            (persona_id, limit, offset),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) FROM daily_topics t"
            " JOIN daily_topic_digests d ON d.topic_id=t.id WHERE t.persona_id=?",
            (persona_id,),
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "items": [
            {
                "topic_id": str(row["topic_id"]),
                "topic_name": str(row["topic_name"]),
                "topic_status": str(row["topic_status"]),
                "digest_id": str(row["digest_id"]),
                "revision_id": (str(row["current_revision_id"])
                                if row["current_revision_id"] else None),
                "revision_no": (int(row["revision_no"]) if row["revision_no"] is not None else None),
                "title": (str(row["revision_title"]) if row["revision_title"] else None),
                "updated_at": str(row["digest_updated_at"]),
            }
            for row in rows
        ],
        "total": int(total), "offset": offset, "limit": limit,
    }


def list_digest_revisions(settings: Settings, persona_id: str, topic_id: str) -> dict[str, Any]:
    """主动查询：一个主题摘要的版本列表（current/superseded），不含正文。"""
    conn = connect(settings.db_path)
    try:
        _digest_head(conn, persona_id, topic_id)
        rows = conn.execute(
            "SELECT id,revision_no,title,state,created_at FROM daily_topic_digest_revisions"
            " WHERE topic_id=? AND state IN ('current','superseded')"
            " ORDER BY revision_no DESC",
            (topic_id,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "topic_id": topic_id,
        "revisions": [
            {"id": str(row["id"]), "revision_no": int(row["revision_no"]),
             "title": str(row["title"]), "state": str(row["state"]),
             "created_at": str(row["created_at"])}
            for row in rows
        ],
    }


def read_digest_revision(
    settings: Settings, persona_id: str, topic_id: str, revision_id: str | None = None,
    *, offset_chars: int = 0, limit_chars: int = 8000,
) -> dict[str, Any]:
    """主动查询：当前或指定历史版摘要正文 + 来源索引（直接/沿革分组）。"""
    conn = connect(settings.db_path)
    try:
        head = _digest_head(conn, persona_id, topic_id)
        target_id = revision_id or head["current_revision_id"]
        if not target_id:
            return {"topic_id": topic_id, "topic_name": head["topic_name"],
                    "digest_id": head["digest_id"], "revision_id": None,
                    "revision_no": None, "revision_state": None, "title": None,
                    "body": None, "offset_chars": offset_chars, "body_truncated": False,
                    "sources": {"direct": [], "carried": []}}
        revision = _digest_revision_row(conn, topic_id, str(target_id))
        direct, carried = _digest_source_groups(conn, str(revision["id"]))
    finally:
        conn.close()
    try:
        body = _read_digest_file(settings, str(revision["relative_path"]),
                                 str(revision["sha256"]))
    except (ServiceUnavailable, Conflict) as exc:
        raise ServiceUnavailable("摘要正文文件缺失或校验失败；已保留现场") from exc
    shown = body[offset_chars:offset_chars + limit_chars]
    return {
        "topic_id": topic_id, "topic_name": head["topic_name"],
        "digest_id": head["digest_id"],
        "revision_id": str(revision["id"]), "revision_no": int(revision["revision_no"]),
        "revision_state": str(revision["state"]), "title": str(revision["title"]),
        "body": shown, "offset_chars": offset_chars,
        "body_truncated": offset_chars + limit_chars < len(body),
        "sources": {"direct": direct, "carried": carried},
    }


def read_digest_source_groups(
    settings: Settings, persona_id: str, topic_id: str, revision_id: str,
) -> dict[str, Any]:
    """主动查询：指定摘要版本的来源明细（直接引用与沿革继承分开）。

    每条含材料 id、对应 T1 记忆与 revision、引用段号——配合
    ``read_memory_sources`` 可一路追到 T0 原文。
    """
    conn = connect(settings.db_path)
    try:
        head = _digest_head(conn, persona_id, topic_id)
        revision = _digest_revision_row(conn, topic_id, revision_id)
        direct, carried = _digest_source_groups(conn, str(revision["id"]))
    finally:
        conn.close()
    return {
        "topic_id": topic_id, "topic_name": head["topic_name"],
        "digest_id": head["digest_id"],
        "revision_id": str(revision["id"]), "revision_no": int(revision["revision_no"]),
        "revision_state": str(revision["state"]),
        "direct": direct, "carried": carried,
    }
