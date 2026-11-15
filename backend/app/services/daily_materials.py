"""主题材料池（第一步）：登记、段落编号、小模型判定、只读查询。

这一步只解决一个问题：**一份 T1 的哪些段落，该归到哪个主题。**
没有摘要、没有综合、没有到期释放、没有处理结果表。判定出来的归属会一直
挂在池里等人看，这是刻意的——判定错了，后面综合写得再好也是错的。

三条设计约束（对着代码读也要能看懂为什么这样写）：

1. **登记与 T1 发布解耦。** 蒸馏发布成功之后调用 ``register_material``，
   失败只记日志与事件，绝不回滚已经可见的 T1，也不让这次蒸馏失败。
   补漏扫描 ``backfill_pending`` 负责兜住"发布后进程退出"和"人工改版"。
2. **判定只认当前版本。** 队列与领取的第一步就核版本：被替代的旧材料不占待判
   名额、不记模型失败，只留档。送判时记下 revision，落库前在同一事务里再复核
   一次 ``daily_memories.current_revision_id`` 仍是它。期间换版 → 结果作废，
   材料标成被替代，一个字节都不写进判定表。
3. **不编造结论。** 模型只判了一部分段落时，接受已判部分并把差集记进
   ``unresolved_refs``；补判只送差集；补判额度用完就 ``stalled`` 停下等人工，
   不把剩下的段落写成 ``no_need``。宁可留着，也不要假完成。
4. **发出去之前先按组装结果核容量，改状态之前先核处理权。** 容量按最终
   messages 算（提示词、主题清单、正文全在内），超了就按整段分批，不截断正文；
   处理权在成功与失败两条路上都要核——失去处理权的执行者，无论成功还是失败
   都不能改写接管方的状态。
"""

from __future__ import annotations

from . import memory_prompts

from ..clock import iso_utc

from . import token_count

from ..model_profiles import character_capacity

import json
import logging
import re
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
from ..model_profiles import get_chat_profile
from . import daily_memories

log = logging.getLogger(__name__)

# 判定模型角色：与蒸馏分开配置，未配置时整条判定停住，绝不回落到别的模型。
JUDGE_ROLE = "material_judge"

# 一次判定的输出上限（段落数×材料数）之外再加一道闸：模型返回超过这么多条
# 直接判为不可信，不逐条硬塞。正常一份材料不会超过十几条。
MAX_ITEMS_PER_MATERIAL = 24

# 相关主题检索一次最多给模型看多少个主题名。
MAX_TOPIC_HINTS = 12

# 主题清单里附带的摘要节选：正文不超过 400 字就整段给，超了只给开头与结尾
# 各 200 字。目的是让判定模型核对"这个主题实际在讲什么"——光有名字时，
# "租房搬家"和"搬家后养猫"这种撞名会让段落稳定地塞错地方。
TOPIC_EXCERPT_HEAD = 200
TOPIC_EXCERPT_TAIL = 200
TOPIC_EXCERPT_FULL_LIMIT = TOPIC_EXCERPT_HEAD + TOPIC_EXCERPT_TAIL

# 「这份材料还对应记忆的有效当前版本」是**同一个判据**，待判查询、领取、失败
# 记账三处必须完全一致。各写一份的话，迟早出现"查得到却领不到"或"领取成功却
# 读不出正文"——同一件事在不同地方给出不同答案，比直接报错更难查。
#
# 判据不看 ``superseded_by_revision_id`` 那个标记：标记是补漏扫描写的，扫描
# 之前有窗口期。这里直接比对 ``daily_memories.current_revision_id``，谁先看到
# 都一样算数。
_CURRENT_MATERIAL_JOIN = (
    "JOIN daily_memories m ON m.id=p.memory_id AND m.persona_id=p.persona_id "
    "JOIN daily_memory_revisions r ON r.id=m.current_revision_id AND r.memory_id=m.id"
)
_CURRENT_MATERIAL_WHERE = (
    "m.status='active' AND m.current_revision_id=p.revision_id AND r.state='current'"
)
# 条件 UPDATE 里不能 JOIN，用 EXISTS 表达同一条件（表名写全，不依赖别名，
# 因为 SQLite 3.37 的 UPDATE 不支持给目标表起别名）。
_MATERIAL_STILL_CURRENT_SQL = (
    "EXISTS (SELECT 1 FROM daily_memories m "
    "JOIN daily_memory_revisions r ON r.id=m.current_revision_id AND r.memory_id=m.id "
    "WHERE m.id=daily_material_pool.memory_id "
    "AND m.persona_id=daily_material_pool.persona_id "
    "AND m.status='active' "
    "AND m.current_revision_id=daily_material_pool.revision_id "
    "AND r.state='current')"
)

# 回报给模型的输出预留。判定的答复是一小段 JSON（至多 MAX_ITEMS_PER_MATERIAL
# 条，正常不到 2k 字），比聊天短得多，所以不照抄聊天侧的 4000；但也不能按 0
# 预留——模型容量是"输入+输出"的总账，把整份容量都给输入，等于假定模型不需要
# 空间作答。撞到这个预留的概率很低，真撞上还有容量闸在发送前拦一次。
JUDGE_OUTPUT_RESERVE_CHARS = 2_000

_VALID_JUDGEMENTS = {"assign", "propose", "defer", "no_need", "reject"}


# ─────────────────────────────────────────────────────────────
# 段落编号：纯函数，稳定优先
# ─────────────────────────────────────────────────────────────
def split_paragraphs(body: str) -> list[str]:
    """按空行切段，连续空行不产生空段，段内的单换行保留。

    这是全系统 ``paragraph_refs`` 语义的唯一来源：段号 1 是第一段。改这个函数
    等于让所有历史判定失效，所以它必须是纯函数、可重复——同一份正文读两次
    得到的段数必须一样。列表项之间的空行会把一个列表切成多段，这个取舍接受：
    判定看的是"哪几段在讲同一件事"，列表被切开反而更容易选准。
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    paragraphs: list[str] = []
    buffer: list[str] = []
    for line in text.split("\n"):
        if line.strip():
            buffer.append(line.strip())
        elif buffer:
            paragraphs.append("\n".join(buffer))
            buffer = []
    if buffer:
        paragraphs.append("\n".join(buffer))
    return paragraphs


def _load_paragraphs(settings: Settings, persona_id: str, revision_id: str) -> tuple[list[str], str]:
    """读正文并切成段落，返回 (段落列表, 标题)。

    正文文件开头是 ``# 标题``（``_markdown`` 生成），它不是"材料内容"的一段。
    不剔掉的话，每份材料的段 1 都是标题，判定时会稳定地被判成 no_need 或者
    硬塞给某个主题——两种都是噪音。这里按"首段去掉 # 等于标题"判断，
    比字符串全等更稳（标题里带 # 或空格都不影响）。
    """
    data = daily_memories.read_revision_body(settings, persona_id, revision_id)
    paragraphs = split_paragraphs(data["body"])
    title = str(data.get("title") or "").strip()
    if title and paragraphs and paragraphs[0].lstrip("#").strip() == title:
        paragraphs = paragraphs[1:]
    return paragraphs, title


def normalize_topic_name(name: str) -> str:
    """主题名归一化：去掉空白与首尾标点，折叠大小写。

    用途只有一个——判"这是不是同一个主题"。不做同义词归并（"做饭"与"下厨"
    仍然算两个），那是后面人工合并的事。
    """
    text = re.sub(r"\s+", "", str(name or "")).strip().lower()
    return text.strip("·・-—_，,。.、：:；;（）()[]【】\"'“”‘’")


# ─────────────────────────────────────────────────────────────
# 事件
# ─────────────────────────────────────────────────────────────
def _event(
    conn: sqlite3.Connection, *, persona_id: str, event_type: str,
    payload: dict[str, Any], memory_id: str | None = None,
    memory_revision_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO daily_memory_events "
        "(persona_id,memory_id,memory_revision_id,type,payload,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (persona_id, memory_id, memory_revision_id, event_type,
         json.dumps(payload, ensure_ascii=False), utcnow_iso()),
    )
    from .notifications import topic_event
    topic_event(conn, persona_id, event_type, payload)


# ─────────────────────────────────────────────────────────────
# 登记与补漏
# ─────────────────────────────────────────────────────────────
def _revision_row(conn: sqlite3.Connection, persona_id: str, revision_id: str):
    return conn.execute(
        "SELECT r.id,r.memory_id,r.state,r.sha256,r.relative_path,"
        "m.status AS memory_status,m.current_revision_id,m.title "
        "FROM daily_memory_revisions r "
        "JOIN daily_memories m ON m.id=r.memory_id AND m.persona_id=r.persona_id "
        "WHERE r.id=? AND r.persona_id=?",
        (revision_id, persona_id),
    ).fetchone()


def register_material(
    settings: Settings,
    *,
    persona_id: str,
    revision_id: str,
    source_batch_id: str | None = None,
) -> dict[str, Any] | None:
    """把一份 T1 的某个 revision 登记进池。幂等：已登记则原样返回。

    返回 ``None`` 表示这份版本已经不该进池（被替代/记忆不活跃/正文读不出）。
    调用方（蒸馏发布）**不得**因为这里返回 None 或抛错而回滚 T1——登记是
    事后补记，不是发布的一部分。
    """
    conn = connect(settings.db_path)
    try:
        row = _revision_row(conn, persona_id, revision_id)
        if row is None:
            return None
        if str(row["memory_status"]) != "active":
            return None
        if str(row["state"]) != "current" or str(row["current_revision_id"] or "") != revision_id:
            return None
        existing = conn.execute(
            "SELECT * FROM daily_material_pool WHERE persona_id=? AND revision_id=?",
            (persona_id, revision_id),
        ).fetchone()
        if existing is not None:
            return dict(existing)
    finally:
        conn.close()

    # 正文要读文件：放事务外，读失败就不登记（补漏下次再来），不落半条。
    try:
        paragraphs, _title = _load_paragraphs(settings, persona_id, revision_id)
    except (Conflict, NotFound, ServiceUnavailable) as exc:
        log.warning("材料登记跳过（正文不可读）revision=%s：%s", revision_id, exc)
        return None

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_material_pool WHERE persona_id=? AND revision_id=?",
                (persona_id, revision_id),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            material_id = new_id("material")
            stamp = utcnow_iso()
            conn.execute(
                "INSERT INTO daily_material_pool "
                "(id,persona_id,memory_id,revision_id,body_sha256,paragraph_count,state,"
                "unresolved_refs,source_batch_id,registered_at,updated_at) "
                "VALUES (?,?,?,?,?,?,'pending',?,?,?,?)",
                (material_id, persona_id, str(row["memory_id"]), revision_id,
                 str(row["sha256"]), len(paragraphs),
                 json.dumps(list(range(1, len(paragraphs) + 1))),
                 source_batch_id, stamp, stamp),
            )
            _event(
                conn, persona_id=persona_id, event_type="daily.material.registered",
                payload={"revision_id": revision_id, "paragraph_count": len(paragraphs),
                         "source_batch_id": source_batch_id},
                memory_id=str(row["memory_id"]), memory_revision_id=revision_id,
            )
            created = conn.execute(
                "SELECT * FROM daily_material_pool WHERE id=?", (material_id,)
            ).fetchone()
            return dict(created)
    finally:
        conn.close()


def backfill_pending(settings: Settings, *, limit: int = 50) -> dict[str, int]:
    """补漏：把"已发布但池里没有"的当前版本补登记。

    这一层专门覆盖两种必然发生的情况：发布事务之后、登记之前进程退出；
    以及人工修订产生了新版本（新 revision 同样要进池）。可重放：跑多少次
    都只会补出缺的那些。
    """
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT m.persona_id, r.id AS revision_id "
            "FROM daily_memories m "
            "JOIN daily_memory_revisions r ON r.id=m.current_revision_id "
            "WHERE m.status='active' AND r.state='current' "
            "AND NOT EXISTS (SELECT 1 FROM daily_material_pool p "
            "                WHERE p.persona_id=m.persona_id AND p.revision_id=r.id) "
            "ORDER BY r.created_at LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    added = 0
    for row in rows:
        for attempt in range(2):
            try:
                if register_material(
                    settings, persona_id=str(row["persona_id"]),
                    revision_id=str(row["revision_id"]),
                ) is not None:
                    added += 1
                break
            except sqlite3.OperationalError as exc:  # 库忙：重试一次，仍失败就留给下一轮
                if attempt == 1:
                    log.warning("补漏登记失败 revision=%s：%s", row["revision_id"], exc)
    return {"scanned": len(rows), "added": added}


def mark_superseded(settings: Settings) -> int:
    """把已被新版本替代的材料标出来（不删、不影响历史判定）。

    只写 ``superseded_by_revision_id`` 这个标记，**不动 state、不动 judge_token**：

    * 判断"还能不能判"不靠这个标记——它由定时扫描写，扫描之前总有窗口期，
      真正算数的是 ``daily_memories.current_revision_id``（见 ``_next_materials``）；
    * 正在被某个执行者处理的材料不能在这里改状态，否则它会看到一个不是自己
      造成的状态变化，提交时的版本校验也就无从执行——那条校验要保留。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            rows = conn.execute(
                "SELECT p.id,p.memory_id,p.revision_id,m.current_revision_id "
                "FROM daily_material_pool p "
                "JOIN daily_memories m ON m.id=p.memory_id AND m.persona_id=p.persona_id "
                "WHERE p.superseded_by_revision_id IS NULL "
                "AND m.current_revision_id IS NOT NULL AND m.current_revision_id<>p.revision_id"
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE daily_material_pool SET superseded_by_revision_id=?, updated_at=? "
                    "WHERE id=?",
                    (str(row["current_revision_id"]), utcnow_iso(), str(row["id"])),
                )
            return len(rows)
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 相关主题检索（字面，不做向量）
# ─────────────────────────────────────────────────────────────
def _bigrams(text: str) -> set[str]:
    cleaned = re.sub(r"[\s\W_]+", "", text or "")
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)} if len(cleaned) > 1 else set()


def relevant_topics(
    conn: sqlite3.Connection, persona_id: str, paragraphs: list[str],
    *, limit: int = MAX_TOPIC_HINTS, now: str | None = None,
) -> list[dict[str, Any]]:
    """挑出可能相关的已有主题，给判定模型当参考清单。

    只用字面重合度（主题名与段落文本的二元组命中数）。这不是"够用就行"的
    将就——判定模型同时看到全部主题时反而更容易把所有段落往最眼熟的名字上靠。
    第一版要的是稳定的候选集，不是最优排序；向量检索留到后面。

    **过期候选不进清单**（``round_expires_at <= now``）。这不是排序上的降权，
    是把它从视野里拿掉：候选一旦过期，``claim_candidate`` 就再也不会领它
    （那里的 ``round_expires_at > now`` 是硬条件），``expire_candidates`` 也不会
    释放一个已经达标的本轮——它只能等人工 ``reopen_round``。把这样一个名字递给
    判定模型，模型会继续把新段落 propose 给它，材料就沉进一个既建不出摘要、也
    退不出来的池子：越相关漏得越多。

    ``active`` 不受这条限制。正式主题没有"到期"这回事，``round_expires_at`` 只是
    它当初候选轮的等待线，转正之后不会被改写——所以一个 active 主题的这个字段
    通常是**过去**的时间（转正后过一阵就到点了）。用 ``status='active' OR …``
    而不是直接拿时间过滤，就是为了别把正式主题一起扫掉。
    """
    stamp = now or utcnow_iso()
    rows = conn.execute(
        "SELECT t.id,t.name,t.normalized_name,t.status,"
        " r.relative_path AS digest_path,r.sha256 AS digest_sha256 "
        "FROM daily_topics t "
        "LEFT JOIN daily_topic_digests d ON d.topic_id=t.id AND d.persona_id=t.persona_id "
        "LEFT JOIN daily_topic_digest_revisions r ON r.id=d.current_revision_id "
        "WHERE t.persona_id=? AND t.status IN ('candidate','active') "
        "AND (t.status='active' OR t.round_expires_at>?) "
        "ORDER BY t.updated_at DESC LIMIT 200",
        (persona_id, stamp),
    ).fetchall()
    if not rows:
        return []
    text_grams: set[str] = set()
    for paragraph in paragraphs:
        text_grams |= _bigrams(paragraph)
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        name_grams = _bigrams(str(row["name"])) or _bigrams(str(row["normalized_name"]))
        hits = len(name_grams & text_grams)
        scored.append((hits, {
            "id": str(row["id"]), "name": str(row["name"]),
            "status": str(row["status"]),
            # 摘要正文在文件里，不在这里读：本函数只做查询，读文件与降级逻辑
            # 放在 _attach_topic_excerpts，失败时清单退回"只有名字"。
            "digest_path": str(row["digest_path"] or ""),
            "digest_sha256": str(row["digest_sha256"] or ""),
        }))
    scored.sort(key=lambda item: (-item[0], item[1]["name"]))
    related = [item[1] for item in scored[:limit]]
    # 有字面命中且名额没满时，再补几条最近的主题，避免"名字对不上但确实是同一件事"
    # 的时候模型完全看不到它。
    if len(related) < limit:
        seen = {item["id"] for item in related}
        for _, candidate in scored:
            if len(related) >= limit:
                break
            if candidate["id"] not in seen:
                related.append(candidate)
                seen.add(candidate["id"])
    return related


def _topic_excerpt(body: str) -> str:
    """主题摘要的首尾节选：不超过 400 字整段给，超了开头结尾各 200 字。

    切字符不切词：中文没有词边界，按词切会在节选末尾留下半个词。中间的
    省略号是"这里跳过了内容"的唯一信号——模型看懂了才不会把节选当全文。
    """
    text = str(body or "").strip()
    if not text:
        return ""
    if len(text) <= TOPIC_EXCERPT_FULL_LIMIT:
        return text
    head = text[:TOPIC_EXCERPT_HEAD].rstrip()
    tail = text[-TOPIC_EXCERPT_TAIL:].lstrip()
    return f"{head}\n……\n{tail}"


def _attach_topic_excerpts(
    settings: Settings, topics: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """给清单里的主题补摘要节选。**读不到就留空，绝不让判定失败**。

    摘要是判定的辅助信息，不是判定输入：正文文件缺失、人工改过导致 sha 校验
    不过、路径越界，都不该让一整批材料判不成。退回"只有名字"是能接受的退让，
    静默跳过才是问题——所以每一次读失败都留一行 warning，别让故障无声。
    """
    for topic in topics:
        topic["excerpt"] = ""
        path = str(topic.get("digest_path") or "")
        if not path:
            continue  # 候选主题还没有摘要，本来就没有正文可给
        try:
            body = daily_memories._read_revision_file(
                settings,
                {"relative_path": path,
                 "sha256": str(topic.get("digest_sha256") or "")},
            )
        except Exception as exc:  # noqa: BLE001 — 辅助信息，任何异常都只降级
            log.warning("主题 %s 的摘要正文读不出来，清单只给名字：%s",
                        topic.get("id"), exc)
            continue
        topic["excerpt"] = _topic_excerpt(body)
    return topics


# ─────────────────────────────────────────────────────────────
# 领取（并发保护）
# ─────────────────────────────────────────────────────────────
def _lease_cutoff(settings: Settings) -> str:
    moment = datetime.now(timezone.utc) - timedelta(seconds=settings.material_judge_lease_seconds)
    return iso_utc(moment)


def claim_material(settings: Settings, material_id: str, token: str) -> dict[str, Any] | None:
    """条件更新领取一份材料。命中的那个人独占这次判定。

    三种可领取：从未判过（pending）、上一个执行者已经超时（judging 过期）、
    判过但还有没判到的段落（judged + unresolved 非空且补判额度未用完）。
    条件写在 UPDATE 的 WHERE 里而不是先查后改——先查后改在并发下会两个人
    同时"查到可以领"。

    第四道条件：**材料必须仍对应有效的当前版本**。这条不能等到读正文时才拦——
    读正文是领取之后的事，那时它已经占了执行者一次机会；而且被替代的旧材料
    只要还能被领，就会一直占着队列位置，每轮都被重新量一遍正文、重新失败一次。
    """
    max_attempts = 1 + settings.material_judge_topup_rounds
    conn = connect(settings.db_path)
    try:
        stamp = utcnow_iso()
        with tx(conn):
            hit = conn.execute(
                "UPDATE daily_material_pool "
                "SET state='judging', judge_token=?, judging_since=?, updated_at=? "
                "WHERE id=? AND ("
                "  state='pending'"
                "  OR (state='judging' AND judging_since IS NOT NULL AND judging_since<=?)"
                "  OR (state='judged' AND unresolved_refs<>'[]' AND judge_attempts<?)"
                ") AND " + _MATERIAL_STILL_CURRENT_SQL,
                (token, stamp, stamp, material_id, _lease_cutoff(settings), max_attempts),
            ).rowcount
            if not hit:
                return None
            row = conn.execute(
                "SELECT * FROM daily_material_pool WHERE id=?", (material_id,)
            ).fetchone()
            return dict(row) if row is not None else None
    finally:
        conn.close()


def _next_materials(settings: Settings, persona_id: str, limit: int) -> list[dict[str, Any]]:
    """待判队列：还没判完、**且仍对应有效当前版本**的材料。

    "仍对应有效当前版本"必须写进查询本身。只在读正文时拦（``read_revision_body``
    会对过期 revision 抛 Conflict）意味着：被替代的旧材料每轮都会被选进来、占掉
    一个批内名额、读正文失败再记一笔失败，然后打回 pending 等下一轮——它在队列
    里永不消失，还把"模型老失败"的假象写进 ``judge_failures``。
    """
    max_attempts = 1 + settings.material_judge_topup_rounds
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT p.* FROM daily_material_pool p "
            f"{_CURRENT_MATERIAL_JOIN} "
            "WHERE p.persona_id=? AND " + _CURRENT_MATERIAL_WHERE + " AND ("
            "  p.state='pending'"
            "  OR (p.state='judging' AND p.judging_since IS NOT NULL AND p.judging_since<=?)"
            "  OR (p.state='judged' AND p.unresolved_refs<>'[]' AND p.judge_attempts<?)"
            ") ORDER BY p.registered_at, p.id LIMIT ?",
            (persona_id, _lease_cutoff(settings), max_attempts, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 模型调用（独立通道：不走聊天的工具解析）
# ─────────────────────────────────────────────────────────────
def request_judge_model(profile: dict[str, Any], messages: list[dict[str, Any]]) -> str:
    """判定用的最小 HTTP 调用：只要一段文本回来。

    不复用聊天那条 ``_request_model``：那条带工具调用与 DSML 解析，判定永远
    不需要工具，把那些分支带进来只会让"模型返回了工具调用"变成一种需要
    判断的故障。这里只认 HTTP 结果，非 200 一律抛错。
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
        with urllib.request.urlopen(request, timeout=90) as response:
            data = json.loads(response.read().decode("utf-8"))
            try:
                token_count.calibrate(messages, None, (data.get("usage") or {}).get("prompt_tokens"))
            except OSError:
                pass  # 校准存储失败不丢弃已经收到的模型响应。
    except urllib.error.HTTPError as exc:
        raise ServiceUnavailable(f"判定模型返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ServiceUnavailable("无法连接判定模型或请求超时") from None
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ServiceUnavailable("判定模型返回了无效响应") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ServiceUnavailable("判定模型响应缺少正文") from None
    if not isinstance(content, str) or not content.strip():
        raise ServiceUnavailable("判定模型返回空正文")
    return content.strip()


def _json_object(text: str) -> dict[str, Any]:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("判定模型没有返回 JSON 对象")
    parsed = json.loads(text[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("判定结果不是 JSON 对象")
    return parsed


# ─────────────────────────────────────────────────────────────
# 提示词
# ─────────────────────────────────────────────────────────────
_JUDGE_SYSTEM = memory_prompts.builtin('material_judge').render()


def _build_user_payload(
    material: dict[str, Any], paragraphs: list[str], targets: list[int],
    topics: list[dict[str, Any]],
) -> str:
    lines = [f"材料段落总数：{len(paragraphs)}"]
    if topics:
        lines.append("已有主题清单（id | 名称 | 状态 + 摘要节选）：")
        lines.append(
            "节选用来核对这个主题实际在讲什么，不是全文：长文只留开头与结尾各"
            f"{TOPIC_EXCERPT_HEAD}字，中间用「……」表示省略；"
            "写「暂无摘要」的是候选主题，还没建档。"
        )
        for topic in topics:
            status = "正式" if topic.get("status") == "active" else "候选"
            lines.append(f"- {topic['id']} | {topic['name']} | {status}")
            excerpt = str(topic.get("excerpt") or "").strip()
            if excerpt:
                for line in excerpt.splitlines():
                    if line.strip():
                        lines.append(f"    {line.rstrip()}")
            else:
                lines.append("    暂无摘要")
    else:
        lines.append("已有主题清单：空")
    lines.append("待判定段落：")
    for index in targets:
        if 1 <= index <= len(paragraphs):
            lines.append(f"[{index}] {paragraphs[index - 1]}")
    return "\n".join(lines)


def _assemble(
    material: dict[str, Any], paragraphs: list[str], targets: list[int],
    topics: list[dict[str, Any]],
    *, system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """组装这一次要发出去的全部消息。量的就是它，发的也是它。

    核算与发送**共用这一个函数**，不另写一份"估算"：估算与实际组装一旦是两份
    代码，就会再次出现"按正文估、按全量发"的偏差。
    """
    return [
        {"role": "system", "content": _JUDGE_SYSTEM if system_prompt is None else system_prompt},
        {"role": "user", "content": _build_user_payload(material, paragraphs, targets, topics)},
    ]


def _assembled_chars(messages: list[dict[str, Any]]) -> int:
    """按最终消息核算字符量：系统提示词、主题清单、段落编号与正文全部计入。"""
    return sum(len(str(message.get("content") or "")) for message in messages)


def _input_capacity(profile: dict[str, Any]) -> int:
    """模型输入容量减去输出预留。``get_chat_profile`` 一定给值（未配置用默认）。"""
    return max(1, character_capacity(profile) - JUDGE_OUTPUT_RESERVE_CHARS)


def _fit_targets(
    material: dict[str, Any], paragraphs: list[str], targets: list[int],
    topics: list[dict[str, Any]], *, capacity: int, system_prompt: str | None = None,
) -> tuple[list[int], list[int], int]:
    """把送判段落裁到"组装后确实装得下"，并分出**装不下的**那几段。

    裁的是**段落条数**，不是段落内容：每一段原样整段送出，没轮上的留在
    ``unresolved_refs`` 里等下一轮。所以这不是"截断正文冒充完整输入"——
    送出去的部分是完整的，没送的部分在池里明明白白标着未判。

    返回 ``(要送的段落, 单独送也装不下的段落, 组装后的字符数)``。

    为什么要单独分出"装不下的"：早先的写法从头往下砍，砍到空就整份报"装不下"。
    结果是第一段特别长、后面几段很短时，一段坏的全部陪葬——明明能判的段落也
    跟着停在 ``pending``。现在跳过装不下的那一段继续试下一段，只有**单独送都
    超上限**的才进 blocked；它不阻塞别人，自己也不冒充已判。
    """
    sent: list[int] = []
    blocked: list[int] = []
    smallest_blocked = 0
    for ref in targets:
        chars = _assembled_chars(_assemble(material, paragraphs, sent + [ref], topics, system_prompt=system_prompt))
        if chars <= capacity:
            sent.append(ref)
            continue
        if not sent:
            # 这一段自己一个都装不下：记下来，接着试下一段（别让它拖住后面的）。
            blocked.append(ref)
            smallest_blocked = chars if not smallest_blocked else min(smallest_blocked, chars)
            continue
        # 攒满了：剩下的留给下一批，不是装不下。
        break
    if sent:
        return sent, blocked, _assembled_chars(_assemble(material, paragraphs, sent, topics, system_prompt=system_prompt))
    # 一段都没送出去：报**最小**那一段的组装长度。取最小是最弱的声明——
    # 连最短的这段都超了，其余只会更长，不会出现"其实有一份没超"的误导。
    return [], blocked, smallest_blocked


# ─────────────────────────────────────────────────────────────
# 落库校验
# ─────────────────────────────────────────────────────────────
class _Rejected(Exception):
    """模型输出不合格。带上人话理由，写进事件的 error 字段。"""


def _coerce_int_list(value: Any) -> list[int]:
    if not isinstance(value, list):
        raise _Rejected("段落编号必须是数组")
    result: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise _Rejected("段落编号必须是整数")
        result.append(item)
    return result


def _require_topic(
    topic_id: str, topics_by_id: dict[str, dict[str, Any]],
    is_foreign: Callable[[str], bool] | None,
) -> dict[str, Any]:
    """取一个本轮清单里存在的主题。不在清单里要说清是"不存在"还是"别人的"。

    模型偶尔会跨人格抄 id（同一批样例里出现过）。两种情况都拒收，但理由必须
    分开——"主题不存在"让人去查模型，"属于其他人格"说明材料来源或模型串了，
    是另一种事故，混成一句话就查不出来了。``is_foreign`` 只在已经要拒收时才
    被调用一次，正常路径不查库。
    """
    topic = topics_by_id.get(topic_id)
    if topic is not None:
        return topic
    if is_foreign is not None and is_foreign(topic_id):
        raise _Rejected(f"主题 {topic_id} 属于其他人格，不能跨人格归属")
    raise _Rejected(f"主题不存在：{topic_id}")


def _check_target_contract(
    judgement: str, *, topic_id: str | None, topic_name: str,
    topics_by_id: dict[str, dict[str, Any]],
    topics_by_name: dict[str, str] | None = None,
    is_foreign: Callable[[str], bool] | None = None,
) -> tuple[str, str | None, str, str | None]:
    """归属契约：**落库的 judgement 必须与目标的真实状态一致**。

    约定：``assign`` = 归入已有正式主题；``propose`` = 归入候选或提出新候选。
    后面综合要按 judgement 分流——``assign`` 进已有摘要的覆盖检查，``propose``
    先走 CREATE/DECLINE。两种语义混在同一列，"该不该先建主题"就得逐行猜。

    模型经常把标签写错（真实数据里 19 条 assign 有 15 条指向候选主题），所以
    这里不是"错就整份拒收"，而是**按目标状态把标签归正**：
    * 指向正式主题 → ``assign``；指向候选主题 → ``propose``；
    * 只给名字且名字是新的 → ``propose``（新候选）。
    目标本身不合法的（id 不存在、assign 既没 id 又没名字、propose 没名字）才拒收。
    归正要留痕：返回 ``coerced_from``，落库时写进事件，改判据时可追。

    返回 ``(judgement, topic_id, topic_name, coerced_from)``。

    ``defer`` 有**两种**，不能合并成一种：

    * **带目标**的 defer = "这几段先不判给这个主题"，目标本身是明确的，必须留下。
      剥掉目标会让"对 A 暂缓"变成"不知道归哪"，等于替模型改了一个它已经说清的
      判断，而 `settled` 要按目标分别算待处理，剥了就没法算。
    * **无目标**的 defer = "还没看出该归哪"，``topic_id`` 为空。

    两种之外的（id 不存在、跨人格、只给名字但名字不在本轮清单里）一律**拒收**，
    不静默降级成无目标：静默降级会把"模型给了个错目标"伪装成"模型没给目标"，
    后者是正常情况，前者是要人看的事故。只给名字时按名字在本轮清单里找，找不到
    也不建主题——暂缓不该创建候选，那是 ``propose`` 的事。
    """
    if judgement == "defer":
        if topic_id:
            _require_topic(topic_id, topics_by_id, is_foreign)
            return "defer", topic_id, "", None
        if topic_name:
            resolved = (topics_by_name or {}).get(normalize_topic_name(topic_name))
            if resolved is None:
                raise _Rejected(
                    f"defer 的主题名「{topic_name}」不在本轮清单里；"
                    "要新建主题请用 propose，只是暂缓请留空目标"
                )
            return "defer", resolved, "", None
        return "defer", None, "", None
    if judgement == "assign":
        if not topic_id:
            raise _Rejected("assign 必须给出主题 id；候选主题与新主题请用 propose")
        topic = _require_topic(topic_id, topics_by_id, is_foreign)
        if str(topic.get("status")) == "active":
            # 名字不入库：同一个主题只留一个标识，免得后面按名字再对一次。
            return "assign", topic_id, "", None
        # 指向候选：目标清楚，标签不对。改成 propose 并补上名字（建候选要用）。
        return "propose", topic_id, str(topic.get("name") or ""), "assign"
    if judgement == "propose":
        if topic_id:
            topic = _require_topic(topic_id, topics_by_id, is_foreign)
            if str(topic.get("status")) == "active":
                # 指向正式主题：已经是正式主题了，标签改成 assign。
                return "assign", topic_id, "", "propose"
            return "propose", topic_id, topic_name or str(topic.get("name") or ""), None
        if not topic_name:
            raise _Rejected("propose 必须给出主题名")
        return "propose", None, topic_name, None
    # reject 只用于人工/后续流程，同样要求指向一个已存在的主题 id。
    if not topic_id:
        raise _Rejected("reject 必须给出主题 id")
    _require_topic(topic_id, topics_by_id, is_foreign)
    return "reject", topic_id, "", None


def validate_items(
    items: Any, *, paragraph_count: int, allowed_refs: set[int],
    topics_by_id: dict[str, dict[str, Any]],
    topics_by_name: dict[str, str] | None = None,
    is_foreign: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """校验模型输出。任何一条不合格 → 整份拒收（不写半截判定）。

    拒收而不是"跳过坏的留下好的"：判定是一份材料的一次整体结论，留下半截会让
    `unresolved_refs` 与判定行互相矛盾，后面补判时无法判断到底谁对。
    """
    if not isinstance(items, list) or not items:
        raise _Rejected("items 必须是非空数组")
    if len(items) > MAX_ITEMS_PER_MATERIAL:
        raise _Rejected(f"判定条目过多（{len(items)}），不可信")

    no_need_refs: set[int] = set()
    assigned_refs: set[int] = set()
    cleaned: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            raise _Rejected("判定条目必须是对象")
        judgement = str(raw.get("judgement") or "").strip()
        if judgement not in _VALID_JUDGEMENTS:
            raise _Rejected(f"未知的判定类型：{judgement}")
        refs = _coerce_int_list(raw.get("paragraphs"))
        if not refs:
            raise _Rejected("判定条目没有段落")
        unique_refs = sorted(set(refs))
        for ref in unique_refs:
            if ref < 1 or ref > paragraph_count:
                raise _Rejected(f"段落编号越界：{ref}（共 {paragraph_count} 段）")
            if ref not in allowed_refs:
                raise _Rejected(f"段落 {ref} 不在本次送判范围内")
        topic_id = str(raw.get("topic_id") or "").strip() or None
        topic_name = str(raw.get("topic_name") or "").strip()
        coerced_from: str | None = None
        if judgement == "no_need":
            topic_id, topic_name = None, ""
            no_need_refs |= set(unique_refs)
        else:
            judgement, topic_id, topic_name, coerced_from = _check_target_contract(
                judgement, topic_id=topic_id, topic_name=topic_name,
                topics_by_id=topics_by_id, topics_by_name=topics_by_name,
                is_foreign=is_foreign,
            )
            assigned_refs |= set(unique_refs)
        cleaned.append({
            "paragraphs": unique_refs,
            "judgement": judgement,
            "topic_id": topic_id,
            "topic_name": topic_name,
            "coerced_from": coerced_from,
            "reason": str(raw.get("reason") or "").strip()[:300],
        })
    # 同一段既"无需保留"又"归某主题"是自相矛盾，拒收让人看见。
    overlap = no_need_refs & assigned_refs
    if overlap:
        raise _Rejected(f"段落 {sorted(overlap)} 同时被判为无需整理和归属主题")
    return cleaned


# ─────────────────────────────────────────────────────────────
# 主题：同名复用 / 新建候选
# ─────────────────────────────────────────────────────────────
def _ensure_topic(
    conn: sqlite3.Connection, persona_id: str, *, topic_id: str | None,
    topic_name: str, judgement: str, settings: Settings,
    material_id: str | None = None,
) -> str | None:
    """返回要挂的 topic_id。assign 用已有 id；propose 按名字复用或新建候选。"""
    if topic_id:
        return topic_id
    if judgement != "propose":
        # 只有 propose 能凭名字建候选。assign 必须给已有 id（给名字说明模型
        # 没按格式走），defer/no_need 本来就不该建主题。
        return None
    normalized = normalize_topic_name(topic_name)
    if not normalized:
        return None
    row = conn.execute(
        "SELECT id,status,current_round_no,round_started_at,round_expires_at "
        "FROM daily_topics WHERE persona_id=? AND normalized_name=?",
        (persona_id, normalized),
    ).fetchone()
    stamp = utcnow_iso()
    # 期限可配置：原先这里写死 14 天，改配置也改不动，等于让"默认 14 天"变成
    # "永远 14 天"。TTL 只在**本轮起算**与**开新轮**时用到，后续新增材料不碰它。
    ttl = timedelta(days=int(settings.material_candidate_ttl_days))
    if row is not None:
        if str(row["status"]) == "archived":
            # 归档主题又出现新材料：开新一轮，但保留旧轮的时间与历史（写事件）。
            #
            # 前提是"这份材料确实没在这一轮之前被处理过"。少了这一条，同一份
            # 材料被补判重读时会每读一次开一轮——轮次就成了"判过几次"的计数器，
            # 到期起算也跟着乱。历史材料要重新参与必须显式纳入（见
            # ``include_material_in_round``），不靠重读自动回流。
            already = 0
            if material_id is not None:
                already = int(conn.execute(
                    "SELECT COUNT(*) FROM daily_material_dispositions "
                    "WHERE material_id=? AND topic_id=?",
                    (material_id, str(row["id"])),
                ).fetchone()[0])
            if already:
                return str(row["id"])
            expires = ((datetime.now(timezone.utc) + ttl).replace(microsecond=0)
                       .isoformat().replace("+00:00", "Z"))
            # 先把旧轮的账关掉再推进轮次：只改 current_round_no 会把"上一轮什么时候
            # 结束、为什么结束"一起抹掉，之后再也说不清第 1 轮是怎么收的。
            close_round_row(
                conn, persona_id=persona_id, topic_id=str(row["id"]),
                round_no=int(row["current_round_no"]),
                started_at=str(row["round_started_at"]),
                expires_at=str(row["round_expires_at"]),
                reason="new_material_after_archive", detail="归档后又见新材料", now=stamp,
            )
            conn.execute(
                "UPDATE daily_topics SET status='candidate', current_round_no=current_round_no+1, "
                "round_started_at=?, round_expires_at=?, synthesis_blocked_at=NULL, "
                "synthesis_blocked_reason=NULL, updated_at=? WHERE id=?",
                (stamp, expires, stamp, str(row["id"])),
            )
            ensure_round_row(
                conn, persona_id=persona_id, topic_id=str(row["id"]),
                round_no=int(row["current_round_no"]) + 1,
                started_at=stamp, expires_at=expires,
            )
            _event(
                conn, persona_id=persona_id, event_type="daily.topic.round.reopened",
                payload={"topic_id": str(row["id"]), "previous_round": int(row["current_round_no"]),
                         "reason": "new_material_after_archive"},
            )
        return str(row["id"])
    topic_id_new = new_id("topic")
    expires = ((datetime.now(timezone.utc) + ttl).replace(microsecond=0)
               .isoformat().replace("+00:00", "Z"))
    conn.execute(
        "INSERT INTO daily_topics "
        "(id,persona_id,name,normalized_name,status,origin,current_round_no,"
        "round_started_at,round_expires_at,created_at,updated_at) "
        "VALUES (?,?,?,?,'candidate','model',1,?,?,?,?)",
        # 判定提出的新主题一律先当候选；只有摘要建成才 active。第一步没有摘要，
        # 所以这里只可能是 candidate。
        (topic_id_new, persona_id, topic_name.strip()[:60], normalized,
         stamp, expires, stamp, stamp),
    )
    ensure_round_row(
        conn, persona_id=persona_id, topic_id=topic_id_new, round_no=1,
        started_at=stamp, expires_at=expires,
    )
    _event(
        conn, persona_id=persona_id, event_type="daily.topic.created",
        payload={"topic_id": topic_id_new, "name": topic_name.strip()[:60],
                 "origin": "model", "round_no": 1},
    )
    return topic_id_new


# ─────────────────────────────────────────────────────────────
# 判定落库
# ─────────────────────────────────────────────────────────────
def _apply_result(
    settings: Settings, material: dict[str, Any], token: str, items: list[dict[str, Any]],
    *, sent: list[int], blocked: list[int] | None = None,
) -> dict[str, Any]:
    """把一次判定写进库。整笔一个事务，任何一步不成立就全放弃。

    ``sent`` 是**这一批实际送出去的段落**，``blocked`` 是这一批因为"单独送都
    超上限"被跳过的段落。它们决定三件不同的事，混起来就会出现"正常分批被当成
    漏判"：

    * ``sent`` 里没被判到 → 模型漏判，才消耗补判额度；
    * 不在 ``sent`` 里的 → 这一轮压根没送（容量/批预算），下一轮照常继续；
    * ``blocked`` 里的 → 记进 ``blocked_refs``，等人调容量，不冒充已判。
    """
    persona_id = str(material["persona_id"])
    material_id = str(material["id"])
    revision_id = str(material["revision_id"])
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            # ① 这次活还是不是我的（可能已被超时重领）
            held = conn.execute(
                "SELECT 1 FROM daily_material_pool WHERE id=? AND state='judging' AND judge_token=?",
                (material_id, token),
            ).fetchone()
            if held is None:
                raise Conflict("判定结果未被采用：这份材料已被其他执行者接手")
            # ② 版本还有效吗（判定期间可能被人工改版）
            live = conn.execute(
                "SELECT m.current_revision_id,m.status,r.state AS revision_state "
                "FROM daily_memories m JOIN daily_memory_revisions r "
                "ON r.id=m.current_revision_id AND r.memory_id=m.id "
                "WHERE m.id=? AND m.persona_id=?",
                (str(material["memory_id"]), persona_id),
            ).fetchone()
            if (
                live is None or str(live["status"]) != "active"
                or str(live["current_revision_id"] or "") != revision_id
                or str(live["revision_state"]) != "current"
            ):
                conn.execute(
                    "UPDATE daily_material_pool SET state='judged', judge_token=NULL, "
                    "judging_since=NULL, last_error='superseded', superseded_by_revision_id=?, "
                    "updated_at=? WHERE id=?",
                    (None if live is None else str(live["current_revision_id"]), utcnow_iso(), material_id),
                )
                _event(
                    conn, persona_id=persona_id, event_type="daily.material.result_dropped",
                    payload={"material_id": material_id, "revision_id": revision_id,
                             "reason": "revision_replaced"},
                    memory_id=str(material["memory_id"]), memory_revision_id=revision_id,
                )
                return {"status": "dropped", "reason": "revision_replaced"}

            stamp = utcnow_iso()
            touched_topics: list[str] = []
            coerced: list[dict[str, Any]] = []
            for item in items:
                topic_id = _ensure_topic(
                    conn, persona_id, topic_id=item["topic_id"],
                    topic_name=item["topic_name"], judgement=item["judgement"], settings=settings,
                    material_id=material_id,
                )
                judgement = item["judgement"]
                if item.get("coerced_from"):
                    coerced.append({"topic_id": topic_id, "from": item["coerced_from"],
                                    "to": judgement, "paragraphs": item["paragraphs"],
                                    "stage": "validate"})
                if judgement == "propose" and topic_id is not None:
                    # 名字撞上一个已经转正的正式主题：这段本来就属于正式主题，
                    # 只是模型没在清单里看到它（清单只给前 12 条）。收料时改写
                    # 成 assign，免得"propose + 正式主题"这种混用进库。
                    row = conn.execute(
                        "SELECT status FROM daily_topics WHERE id=?", (topic_id,)
                    ).fetchone()
                    if row is not None and str(row["status"]) == "active":
                        coerced.append({"topic_id": topic_id, "from": "propose", "to": "assign",
                                        "paragraphs": item["paragraphs"], "stage": "resolve"})
                        judgement = "assign"
                if topic_id is not None and topic_id not in touched_topics:
                    touched_topics.append(topic_id)
                _upsert_judgement(
                    conn, persona_id=persona_id, material_id=material_id, topic_id=topic_id,
                    judgement=judgement, paragraphs=item["paragraphs"],
                    reason=item["reason"], memory_id=str(material["memory_id"]),
                    revision_id=revision_id, stamp=stamp, settings=settings,
                )

            # ③ 重算未判段落：送判范围内还没被任何当前判定覆盖的
            resolved: set[int] = set()
            for row in conn.execute(
                "SELECT paragraph_refs FROM daily_material_judgements "
                "WHERE material_id=? AND is_current=1", (material_id,)
            ).fetchall():
                resolved |= set(json.loads(row["paragraph_refs"]))
            all_refs = set(range(1, int(material["paragraph_count"]) + 1))
            sent_set = {int(ref) for ref in sent if 1 <= int(ref) <= int(material["paragraph_count"])}
            missed = sorted(sent_set - resolved)
            unsent = sorted(all_refs - resolved - sent_set)
            unresolved = sorted(all_refs - resolved)
            # 补判额度只被"送出却没判到"消耗。容量/预算切出来的分批不是漏判——
            # 它们每一批都判得干干净净，只是还没轮到；拿它扣额度会让一份需要
            # 四批的材料在第三批就 stalled，把正常分批记成模型失手。
            attempts = int(material["judge_attempts"]) + (1 if missed else 0)
            exhausted = bool(missed) and attempts > settings.material_judge_topup_rounds
            state = "stalled" if exhausted else "judged"
            # 容量阻塞的标记跟着 unresolved 走：判掉了就清，还欠着就继续挂着。
            still_blocked = sorted(
                ({int(ref) for ref in json.loads(material["blocked_refs"] or "[]")}
                 | {int(ref) for ref in (blocked or [])}) & set(unresolved)
            )
            conn.execute(
                "UPDATE daily_material_pool SET state=?, judge_token=NULL, judging_since=NULL, "
                "judge_attempts=?, judge_failures=0, unresolved_refs=?, blocked_refs=?, "
                "judged_at=?, last_error=?, updated_at=? WHERE id=?",
                (state, attempts, json.dumps(unresolved), json.dumps(still_blocked),
                 stamp, "unresolved_paragraphs" if unresolved else None, stamp, material_id),
            )
            _event(
                conn, persona_id=persona_id, event_type="daily.material.judged",
                payload={"material_id": material_id, "revision_id": revision_id,
                         "items": len(items), "topics": touched_topics,
                         "sent": sorted(sent_set), "missed": missed, "unsent": unsent,
                         "blocked": still_blocked,
                         "unresolved": unresolved, "attempt": attempts, "state": state,
                         "coerced": coerced},
                memory_id=str(material["memory_id"]), memory_revision_id=revision_id,
            )
            if state == "stalled":
                _event(
                    conn, persona_id=persona_id, event_type="daily.material.stalled",
                    payload={"material_id": material_id, "unresolved": unresolved,
                             "missed": missed, "reason": "topup_exhausted"},
                    memory_id=str(material["memory_id"]), memory_revision_id=revision_id,
                )
            return {"status": state, "unresolved": unresolved, "missed": missed,
                    "unsent": unsent, "blocked": still_blocked,
                    "attempt": attempts, "topics": touched_topics}
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 轮次账本
# ─────────────────────────────────────────────────────────────
# 为什么放在这里而不是摘要服务里：``_ensure_topic`` 归档后又见新材料时也要记一笔，
# 而 ``daily_materials`` 是被摘要服务 import 的底层模块，反过来 import 会成环。
#
# 账本只记"这一轮什么时候开、什么时候关、为什么关、多少人"，材料与产物证据不在
# 这里复制：它们本来就在 ``daily_topic_round_materials`` /
# ``daily_topic_synthesis_runs`` / ``daily_topic_digest_revisions`` 里，按
# ``round_no`` 关联得到。只留轮号等于把"那一轮到底发生了什么"删掉一半。
def ensure_round_row(
    conn: sqlite3.Connection, *, persona_id: str, topic_id: str, round_no: int,
    started_at: str, expires_at: str, op_id: str | None = None,
    kind: str = "candidate",
) -> str:
    """一轮的账本行，没有就补一行（旧库/旧轮）。幂等。

    ``kind`` 默认 ``candidate``：这里的大部分调用仍是候选轮（建档流程）。更新轮
    只在 ``daily_topic_updates`` 里开，显式传 ``kind='update'``。
    """
    row = conn.execute(
        "SELECT id FROM daily_topic_rounds WHERE topic_id=? AND round_no=?",
        (topic_id, int(round_no)),
    ).fetchone()
    if row is not None:
        return str(row["id"])
    round_id = new_id("topicround")
    conn.execute(
        "INSERT INTO daily_topic_rounds "
        "(id,persona_id,topic_id,round_no,kind,started_at,expires_at,opened_op_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (round_id, persona_id, topic_id, int(round_no), kind, started_at, expires_at, op_id),
    )
    return round_id


def _iso_after(base: str, seconds: float) -> str:
    """在某个时刻上加一段秒数，写回同样格式的 UTC 字符串。"""
    moment = datetime.fromisoformat(str(base).replace("Z", "+00:00"))
    return ((moment + timedelta(seconds=seconds)).replace(microsecond=0)
            .isoformat().replace("+00:00", "Z"))


def ensure_open_update_round(
    conn: sqlite3.Connection, *, persona_id: str, topic_id: str, stamp: str,
    wait_hours: int,
) -> tuple[int, bool]:
    """active 主题的更新轮：有就复用，没有就开一轮（``round_no+1``，``kind='update'``）。

    为什么开轮不放在"领任务"那一步：一份新材料被归进一个**已有摘要**的主题时，
    它当场就该有个"属于哪一轮"的位置。等到有人按下更新，它已经在那轮里躺了很久
    ——原归属时间才是它的等待起点。**开轮不调模型、不受更新开关控制**；开关管的是
    "要不要自动去问模型"，不是"材料算哪一轮"。

    开轮与成员登记必须同一个事务（调用方负责）：只推进轮次不登记成员，会留下一轮
    空轮；只登记成员不推进轮次，成员就写进了一个主题不认的轮号。
    """
    row = conn.execute(
        "SELECT current_round_no FROM daily_topics WHERE id=?", (topic_id,)
    ).fetchone()
    if row is None:
        raise NotFound("主题不存在")
    open_round = conn.execute(
        "SELECT round_no FROM daily_topic_rounds "
        "WHERE topic_id=? AND kind='update' AND closed_at IS NULL",
        (topic_id,),
    ).fetchone()
    if open_round is not None:
        return int(open_round["round_no"]), False

    old_round = int(row["current_round_no"])
    new_round = old_round + 1
    expires = _iso_after(stamp, wait_hours * 3600)
    # 条件更新：别人已经推进过轮次就整笔失败，不在别人的轮次上再叠一层。
    if conn.execute(
        "UPDATE daily_topics SET current_round_no=?, updated_at=? "
        "WHERE id=? AND current_round_no=?",
        (new_round, stamp, topic_id, old_round),
    ).rowcount == 0:
        raise Conflict("轮次已被别处推进，请重试")
    ensure_round_row(
        conn, persona_id=persona_id, topic_id=topic_id, round_no=new_round,
        started_at=stamp, expires_at=expires, kind="update",
    )
    _event(
        conn, persona_id=persona_id, event_type="daily.topic.update.round_opened",
        payload={"topic_id": topic_id, "round_no": new_round,
                 "previous_round": old_round, "reason": "new_material"},
    )
    return new_round, True


def recompute_update_round_expiry(
    conn: sqlite3.Connection, *, topic_id: str, round_no: int, wait_hours: int,
) -> str:
    """按本轮**最早一份材料的原归属时间**重算最长等待线（只对未关闭的轮）。

    只在"新成员进来了"之后重算：更早的一份被纳入，确实该把这条线往前拉。
    它不随每次扫描往后延，也不是截止时间。
    """
    row = conn.execute(
        "SELECT MIN(added_at) AS earliest FROM daily_topic_round_materials "
        "WHERE topic_id=? AND round_no=?",
        (topic_id, int(round_no)),
    ).fetchone()
    earliest = str(row["earliest"]) if row is not None and row["earliest"] else utcnow_iso()
    expires = _iso_after(earliest, wait_hours * 3600)
    conn.execute(
        "UPDATE daily_topic_rounds SET expires_at=? "
        "WHERE topic_id=? AND round_no=? AND closed_at IS NULL",
        (expires, topic_id, int(round_no)),
    )
    return expires


def close_round_row(
    conn: sqlite3.Connection, *, persona_id: str, topic_id: str, round_no: int,
    started_at: str, expires_at: str, reason: str, detail: str = "", now: str,
    op_id: str | None = None,
) -> bool:
    """关掉一轮。**只关一次**：已有关闭时间的行不再改写（证据不覆盖）。"""
    ensure_round_row(
        conn, persona_id=persona_id, topic_id=topic_id, round_no=round_no,
        started_at=started_at, expires_at=expires_at,
    )
    member_count = int(conn.execute(
        "SELECT COUNT(*) FROM daily_topic_round_materials WHERE topic_id=? AND round_no=?",
        (topic_id, int(round_no)),
    ).fetchone()[0])
    updated = conn.execute(
        "UPDATE daily_topic_rounds SET closed_at=?, close_reason=?, close_detail=?, "
        "member_count=?, closed_op_id=? "
        "WHERE topic_id=? AND round_no=? AND closed_at IS NULL",
        (now, reason, detail[:300], member_count, op_id, topic_id, int(round_no)),
    ).rowcount
    return bool(updated)


def _record_round_member(
    conn: sqlite3.Connection, *, persona_id: str, topic_id: str, material_id: str,
    judgement_id: str, stamp: str, settings: Settings,
) -> None:
    """记下「这份材料参与了这个主题的这一轮积累」。

    这是轮次隔离的唯一凭据。**不要**用"本轮没有 disposition 就算待处理"来推断
    本轮成员——那会把上一轮释放过的旧判定自动带回新一轮：第 2 轮只来了一份新
    材料，按推断就会把第 1 轮的几份一起算进阈值、一起送给模型，而它们刚刚才
    被判定为"这一轮不攒了"。

    只记 assign / propose：defer 虽然可能有 topic_id，但它不是"被认可归入"，
    不该占本轮名额、也不该进综合。

    **只在材料第一次被归入这个主题时记**。补判（旧材料在第二轮开启之后被重读）
    属于"再确认一次旧归属"，不是"这一轮的新材料"；若按当前轮号写，它就会被
    悄悄塞进第二轮，把已经释放的旧材料重新算进阈值、重新送给模型。要真正让
    历史材料参与新一轮，走 ``include_material_in_round`` 显式纳入。
    """
    row = conn.execute(
        "SELECT current_round_no, status FROM daily_topics WHERE id=?", (topic_id,)
    ).fetchone()
    if row is None:
        return
    if conn.execute(
        "SELECT 1 FROM daily_topic_round_materials WHERE material_id=? AND topic_id=? LIMIT 1",
        (material_id, topic_id),
    ).fetchone() is not None:
        return
    # 主题已经有摘要（active）时，新材料属于**更新轮**，不属于那轮早已关闭的
    # 候选轮。少了这一条，材料会被写进一个已经结束的轮次：`_round_members`
    # 按轮号取成员，于是它既不参与更新、也不会被别人看见（M-121）。
    wait_hours = int(settings.topic_update_wait_days) * 24
    active = str(row["status"]) == "active"
    if active:
        round_no, _created = ensure_open_update_round(
            conn, persona_id=persona_id, topic_id=topic_id, stamp=stamp,
            wait_hours=wait_hours,
        )
    else:
        round_no = int(row["current_round_no"])
    # OR IGNORE 靠 UNIQUE(topic_id, round_no, material_id)：同一份材料同一轮
    # 重复判到（补判、合并）不会写出第二行。
    conn.execute(
        "INSERT OR IGNORE INTO daily_topic_round_materials "
        "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (new_id("roundmat"), persona_id, topic_id, round_no,
         material_id, judgement_id, stamp),
    )
    if active:
        recompute_update_round_expiry(
            conn, topic_id=topic_id, round_no=round_no, wait_hours=wait_hours,
        )


def _upsert_judgement(
    conn: sqlite3.Connection, *, persona_id: str, material_id: str, topic_id: str | None,
    judgement: str, paragraphs: list[int], reason: str,
    memory_id: str, revision_id: str, stamp: str, settings: Settings,
) -> None:
    """写一条判定：同目标同结论时合并段落集合，否则新增一次判定。

    补判会带来"同一主题只多出两段"的情况。那时候新增一条 decision 会让
    "这份材料对这个主题判过几次"变成 2，但结论其实没变。这里选择合并正文、
    把变化记进事件——合并只发生在 judgement 相同的时候，结论变了就走新 decision。
    """
    if topic_id is None:
        current = conn.execute(
            "SELECT * FROM daily_material_judgements "
            "WHERE material_id=? AND topic_id IS NULL AND judgement=? AND is_current=1",
            (material_id, judgement),
        ).fetchone()
    else:
        current = conn.execute(
            "SELECT * FROM daily_material_judgements "
            "WHERE material_id=? AND topic_id=? AND is_current=1",
            (material_id, topic_id),
        ).fetchone()

    if current is not None and str(current["judgement"]) == judgement:
        before = sorted(json.loads(current["paragraph_refs"]))
        merged = sorted(set(before) | set(paragraphs))
        if merged != before:
            conn.execute(
                "UPDATE daily_material_judgements SET paragraph_refs=?, last_checked_at=?, "
                "reason=CASE WHEN ?<>'' THEN ? ELSE reason END WHERE id=?",
                (json.dumps(merged), stamp, reason, reason, str(current["id"])),
            )
            _event(
                conn, persona_id=persona_id, event_type="daily.material.judgement_merged",
                payload={"judgement_id": str(current["id"]), "before": before, "after": merged},
                memory_id=memory_id, memory_revision_id=revision_id,
            )
        else:
            conn.execute(
                "UPDATE daily_material_judgements SET last_checked_at=? WHERE id=?",
                (stamp, str(current["id"])),
            )
        if topic_id is not None and judgement in {"assign", "propose"}:
            _record_round_member(
                conn, persona_id=persona_id, topic_id=str(topic_id), material_id=material_id,
                judgement_id=str(current["id"]), stamp=stamp, settings=settings,
            )
        return

    if topic_id is None:
        decision_no = int(conn.execute(
            "SELECT COALESCE(MAX(decision_no),0)+1 FROM daily_material_judgements "
            "WHERE material_id=? AND topic_id IS NULL AND judgement=?",
            (material_id, judgement),
        ).fetchone()[0])
    else:
        decision_no = int(conn.execute(
            "SELECT COALESCE(MAX(decision_no),0)+1 FROM daily_material_judgements "
            "WHERE material_id=? AND topic_id=?",
            (material_id, topic_id),
        ).fetchone()[0])
        # 结论变了：旧判定退出"当前"，但一行都不删。
        conn.execute(
            "UPDATE daily_material_judgements SET is_current=0 WHERE material_id=? AND topic_id=?",
            (material_id, topic_id),
        )
    if topic_id is None:
        conn.execute(
            "UPDATE daily_material_judgements SET is_current=0 "
            "WHERE material_id=? AND topic_id IS NULL AND judgement=?",
            (material_id, judgement),
        )
    judgement_id = new_id("judgement")
    conn.execute(
        "INSERT INTO daily_material_judgements "
        "(id,persona_id,material_id,topic_id,decision_no,is_current,judgement,"
        "paragraph_refs,decided_by,reason,judge_run_id,created_at,last_checked_at) "
        "VALUES (?,?,?,?,?,1,?,?,'model',?,?,?,?)",
        (judgement_id, persona_id, material_id, topic_id, decision_no, judgement,
         json.dumps(sorted(paragraphs)), reason, None, stamp, stamp),
    )
    if topic_id is not None and judgement in {"assign", "propose"}:
        _record_round_member(
            conn, persona_id=persona_id, topic_id=str(topic_id), material_id=material_id,
            judgement_id=judgement_id, stamp=stamp, settings=settings,
        )


# ─────────────────────────────────────────────────────────────
# 一批判定
# ─────────────────────────────────────────────────────────────
def judge_settings_state(settings: Settings) -> dict[str, Any]:
    """判定模型配置情况。未配置不是错误，是"暂停"——T1 照常保存。"""
    try:
        profile = get_chat_profile(settings, JUDGE_ROLE)
    except InvalidRequest as exc:
        return {"configured": False, "reason": str(exc.message), "role": JUDGE_ROLE}
    return {"configured": True, "role": JUDGE_ROLE,
            "model": profile.get("model", ""), "max_input_tokens": profile.get("max_input_tokens")}


def run_judge_batch(
    settings: Settings, *, persona_id: str | None = None, limit: int | None = None,
    request_model: Callable[[dict[str, Any], list[dict[str, Any]]], str] | None = None,
) -> dict[str, Any]:
    """跑一批判定。返回可读的运行摘要（面板与日志都用它）。

    只处理一份材料时也走这里：批内每份材料独立领取、独立提交，一份失败不影响
    同批其他份。
    """
    state = judge_settings_state(settings)
    if not state["configured"]:
        # 明确停住：不写池、不换模型、不改 T1。等配置好了下一轮自然继续。
        log.warning("材料判定暂停：%s", state["reason"])
        return {"status": "paused", "reason": state["reason"], "judged": 0, "failed": 0}
    profile = get_chat_profile(settings, JUDGE_ROLE)
    request = request_model or request_judge_model
    # 模型容量是硬上限，批预算是软上限：两个都要核，先核容量再核批。
    capacity = _input_capacity(profile)

    personas = [persona_id] if persona_id else _personas_with_pending(settings)
    budget = settings.material_judge_batch_chars
    batch_limit = limit or settings.material_judge_batch_materials

    result: dict[str, Any] = {"status": "ok", "judged": 0, "failed": 0, "superseded": 0,
                             "skipped_over_budget": 0, "capacity_chars": capacity,
                             "materials": []}
    # 单次请求的硬上限：模型容量与批预算取小。容量是"发出去就会失败"的界限，
    # 批预算是"这一轮打算花多少"的界限，两个都不能破。
    request_cap = min(capacity, budget)
    for pid in personas:
        candidates = _next_materials(settings, pid, batch_limit)
        if not candidates:
            continue
        used = 0
        for material in candidates:
            try:
                paragraphs, _title = _load_paragraphs(settings, pid, str(material["revision_id"]))
            except (Conflict, NotFound, ServiceUnavailable) as exc:
                # 还没领取，token 为 None：只允许改没人在处理的材料。
                # 走到这里说明"选中之后、读正文之前"换了版（选中时已经核过版本），
                # 因此不计失败——换版不是模型的问题。
                outcome = _note_failure(settings, str(material["id"]), f"正文不可读：{exc}")
                if outcome == "failed":
                    result["failed"] += 1
                elif outcome == "superseded":
                    result["superseded"] += 1
                continue
            if len(paragraphs) != int(material["paragraph_count"]):
                # 段落数变了说明正文与登记时不一致；不猜，重登一次段落数。
                _resync_paragraph_count(settings, str(material["id"]), len(paragraphs))
            targets = _targets(material, len(paragraphs))
            if not targets:
                _finish_without_model(settings, material)
                continue
            topics = _topics_for(settings, pid, paragraphs, targets)
            # 按**实际组装出来的请求**核算：系统提示词、主题清单、段号与全部正文
            # 都在内。原先只累加段落正文字数，提示词和主题清单不计入，模型配了
            # 较小容量也会照样把超量请求发出去。
            system_prompt = memory_prompts.load(settings, "material_judge").render()
            sent, blocked, request_chars = _fit_targets(
                material, paragraphs, targets, topics, capacity=request_cap, system_prompt=system_prompt,
            )
            if not sent:
                _note_over_budget(
                    settings, str(material["id"]), blocked, request_chars,
                    cap=request_cap, capacity=capacity, budget=budget,
                )
                result["skipped_over_budget"] += 1
                continue
            if used and used + request_chars > budget:
                # 批预算到顶：剩下的留给下一批，**不截断正文凑数**。
                break
            used += request_chars
            token = new_id("judgetoken")
            claimed = claim_material(settings, str(material["id"]), token)
            if claimed is None:
                continue
            outcome = _judge_one(
                settings, claimed, paragraphs, sent, topics, profile, request,
                blocked=blocked, system_prompt=system_prompt,
            )
            result["materials"].append(outcome)
            status = outcome.get("status")
            if status in {"judged", "stalled"}:
                result["judged"] += 1
            elif status == "failed":
                result["failed"] += 1
            elif status == "dropped" and outcome.get("reason") == "revision_replaced":
                # 换版作废的不进 failed：它既不是模型失手，也不是需要重试的欠账。
                result["superseded"] += 1
    return result


def _personas_with_pending(settings: Settings) -> list[str]:
    """哪些人格还有值得跑一轮的材料。

    判据必须和 ``_next_materials`` 一致：只剩旧版本材料的人格不该被排进这一轮，
    否则每轮都为它开一次连接、扫一遍空队列。
    """
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT p.persona_id FROM daily_material_pool p "
            f"{_CURRENT_MATERIAL_JOIN} "
            "WHERE " + _CURRENT_MATERIAL_WHERE + " AND ("
            "  p.state IN ('pending','judging')"
            "  OR (p.state='judged' AND p.unresolved_refs<>'[]')"
            ")"
        ).fetchall()
        return [str(row["persona_id"]) for row in rows]
    finally:
        conn.close()


def _targets(material: dict[str, Any], paragraph_count: int) -> list[int]:
    """这一轮该把哪些段落送给模型。

    判据只看"还有哪些段落没有当前判定"，**不看尝试次数**。原先用
    ``judge_attempts == 0`` 判断"首次送全部"，一旦尝试次数只统计漏判（正确
    语义），首次那批没送完的段落就会掉进"次数不为 0 又不在 unresolved 里"
    的缝里，再也送不出去。改成由 ``unresolved_refs`` 单独承担"还差哪些"：
    登记时为空、``judged_at`` 也为空 → 送全部；判过一次之后，剩下的全在
    ``unresolved_refs`` 里。
    """
    unresolved = json.loads(material["unresolved_refs"] or "[]")
    pending: set[int] = set()
    for ref in unresolved:
        try:
            value = int(ref)
        except (TypeError, ValueError):
            continue
        if 1 <= value <= paragraph_count:
            pending.add(value)
    if pending:
        return sorted(pending)
    if material.get("judged_at"):
        return []
    return list(range(1, paragraph_count + 1))


def _resync_paragraph_count(settings: Settings, material_id: str, count: int) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_material_pool SET paragraph_count=?, updated_at=? WHERE id=?",
                (count, utcnow_iso(), material_id),
            )
    finally:
        conn.close()


def _finish_without_model(settings: Settings, material: dict[str, Any]) -> None:
    """没有可判段落（已经全判过）→ 直接收尾，不再调模型。

    同样只在**没人持有**时改状态：这一步没有领取动作，凭什么改写别人正在处理的
    材料。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_material_pool SET state='judged', judge_token=NULL, "
                "judging_since=NULL, unresolved_refs='[]', blocked_refs='[]', "
                "last_error=NULL, updated_at=? "
                "WHERE id=? AND judge_token IS NULL",
                (utcnow_iso(), str(material["id"])),
            )
    finally:
        conn.close()


def _topics_for(
    settings: Settings, persona_id: str, paragraphs: list[str], targets: list[int],
) -> list[dict[str, Any]]:
    """给模型看的候选主题清单（含状态）。拿它算输入长度，也拿它校验归属。"""
    conn = connect(settings.db_path)
    try:
        topics = relevant_topics(conn, persona_id, [paragraphs[i - 1] for i in targets])
    finally:
        conn.close()
    # 摘要在文件里，不在这个 conn 上：清单查完再补节选，别把文件 I/O 夹在
    # 事务里。补完的清单同时用于容量核算和实际发送（两者共用 _assemble）。
    return _attach_topic_excerpts(settings, topics)


def _note_failure(
    settings: Settings, material_id: str, reason: str, *, token: str | None = None,
) -> str:
    """记一次没判成。**只有仍持有处理权的执行者才能改状态。**

    提交成功（``_apply_result``）早就复核了 token；失败路径原先没有复核，于是
    会出现这种接力事故：任务 A 领取后卡住 → 租约过期 → 任务 B 接管并正在判 →
    A 迟到返回错误 → A 把 B 的 ``judge_token`` 抹掉。B 随后提交被拒（它已经不
    是持有者），这一次判定白跑，而且材料状态被一个已经失去资格的人改写了。

    所以这里三道门，返回值说明走了哪条：

    * ``"ignored"``：token 不对（``token`` 给了却不是我持有，或没给却有人持有）
      → 整笔不写，连事件也不写。不是我的活，不留痕。
    * ``"superseded"``：材料已不对应有效当前版本 → **不计失败**。模型没出问题，
      是这份材料作废了；把它记成"模型又失败一次"，等于是让一次换版去污染
      ``judge_failures``，还可能把它推到 stalled 去等一个不存在的人来处理。
    * ``"failed"``：真的没判成，失败计数 +1。

    作废时仍然走一次收尾（清 token、标 ``last_error='superseded'``），否则这条
    记录会永远停在 ``judging``，看起来像有人在处理它。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if token is None:
                guard, params = "id=? AND judge_token IS NULL", (material_id,)
            else:
                guard, params = "id=? AND state='judging' AND judge_token=?", (material_id, token)
            row = conn.execute(
                "SELECT judge_failures,persona_id,memory_id,revision_id,"
                f"{_MATERIAL_STILL_CURRENT_SQL} AS still_current,"
                "(SELECT current_revision_id FROM daily_memories "
                " WHERE id=daily_material_pool.memory_id) AS live_revision_id "
                f"FROM daily_material_pool WHERE {guard}", params
            ).fetchone()
            if row is None:
                return "ignored"
            stamp = utcnow_iso()
            if not int(row["still_current"] or 0):
                conn.execute(
                    "UPDATE daily_material_pool SET state='judged', judge_token=NULL, "
                    "judging_since=NULL, last_error='superseded', "
                    "superseded_by_revision_id=COALESCE(superseded_by_revision_id,?), "
                    "updated_at=? "
                    f"WHERE {guard}",
                    (None if row["live_revision_id"] is None else str(row["live_revision_id"]),
                     stamp, *params),
                )
                _event(
                    conn, persona_id=str(row["persona_id"]),
                    event_type="daily.material.result_dropped",
                    payload={"material_id": material_id, "revision_id": str(row["revision_id"]),
                             "reason": "revision_replaced", "stage": "judge_failed",
                             "detail": reason[:300]},
                    memory_id=str(row["memory_id"]), memory_revision_id=str(row["revision_id"]),
                )
                return "superseded"
            failures = int(row["judge_failures"]) + 1
            state = "stalled" if failures >= 3 else "pending"
            conn.execute(
                "UPDATE daily_material_pool SET state=?, judge_token=NULL, judging_since=NULL, "
                "judge_failures=?, last_error=?, updated_at=? "
                f"WHERE {guard}",
                (state, failures, reason[:300], stamp, *params),
            )
            _event(
                conn, persona_id=str(row["persona_id"]), event_type="daily.material.judge_failed",
                payload={"material_id": material_id, "failures": failures, "reason": reason[:300],
                         "state": state},
                memory_id=str(row["memory_id"]), memory_revision_id=str(row["revision_id"]),
            )
            return "failed"
    finally:
        conn.close()


def _note_over_budget(
    settings: Settings, material_id: str, blocked: list[int], chars: int, *,
    cap: int, capacity: int, budget: int,
) -> None:
    """有段落**单独送都装不下**：不发请求、不算失败、不改状态，只留原因与清单。

    为什么不算失败：失败计数（``judge_failures``）回答的是"模型或输出出了几次
    问题"。容量不足是配置与材料尺寸的关系，把它算进失败会让"这份材料一直没判"
    看起来像模型不稳。同样也不置 ``stalled``：调大容量或主题清单变短之后它自然
    就能判，没必要让人去解一个自己会好的锁。状态留在原样，``blocked_refs`` 与
    ``last_error`` 让面板把"容量阻塞"和"等待分批"分开显示。

    为什么单独记 ``blocked_refs``：``unresolved_refs`` 同时装着"还没轮到"和
    "永远送不进去"两种，光看它分不出"再等等"和"要改配置"。前者会自己前进，
    后者不会，混在一起就成了一笔说不清的欠账。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            refs = sorted({int(ref) for ref in blocked})
            message = (
                f"输入装不下：段落 {refs} 里最小的一段单独送出也需 {chars} 字 > 单次上限 {cap} 字"
                f"（模型容量 {capacity} / 批预算 {budget}），未送判定"
            )[:300]
            row = conn.execute(
                "SELECT judge_token,last_error,blocked_refs,persona_id,memory_id,revision_id "
                "FROM daily_material_pool WHERE id=?", (material_id,),
            ).fetchone()
            if row is None or row["judge_token"] is not None:
                # 有人正在处理它，轮不到我下结论。
                return
            if str(row["last_error"] or "") == message and json.loads(
                row["blocked_refs"] or "[]"
            ) == refs:
                # 同一原因每轮都会撞到一次，不重复记事件、不重复写。
                return
            conn.execute(
                "UPDATE daily_material_pool SET last_error=?, blocked_refs=?, updated_at=? "
                "WHERE id=?",
                (message, json.dumps(refs), utcnow_iso(), material_id),
            )
            _event(
                conn, persona_id=str(row["persona_id"]), event_type="daily.material.over_budget",
                payload={"material_id": material_id, "blocked_refs": refs,
                         "required_chars": chars,
                         "cap_chars": cap, "capacity_chars": capacity, "budget_chars": budget},
                memory_id=str(row["memory_id"]), memory_revision_id=str(row["revision_id"]),
            )
    finally:
        conn.close()


def _judge_one(
    settings: Settings, material: dict[str, Any], paragraphs: list[str],
    targets: list[int], topics: list[dict[str, Any]], profile: dict[str, Any],
    request: Callable[[dict[str, Any], list[dict[str, Any]]], str],
    *, blocked: list[int] | None = None, system_prompt: str | None = None,
) -> dict[str, Any]:
    persona_id = str(material["persona_id"])
    material_id = str(material["id"])
    token = str(material["judge_token"])
    # 只认模型真正看到过的那份清单：它照着别的 id 编归属，说明它没在读清单。
    topics_by_id = {
        str(topic["id"]): {"id": str(topic["id"]), "name": str(topic["name"]),
                           "status": str(topic.get("status") or "")}
        for topic in topics
    }
    # defer 只给名字时按名字在**本轮清单**里找；找不到不建主题（暂缓不建候选）。
    topics_by_name = {
        normalize_topic_name(str(topic["name"])): str(topic["id"])
        for topic in topics if normalize_topic_name(str(topic["name"]))
    }

    def is_foreign(topic_id: str) -> bool:
        """只在这个 id 不在清单里时才被调用：确认它是不是别人格的主题。"""
        conn = connect(settings.db_path)
        try:
            row = conn.execute(
                "SELECT persona_id FROM daily_topics WHERE id=?", (topic_id,)
            ).fetchone()
            return row is not None and str(row["persona_id"]) != persona_id
        finally:
            conn.close()

    messages = _assemble(material, paragraphs, targets, topics, system_prompt=system_prompt)
    try:
        content = request(profile, messages)
        parsed = _json_object(content)
        items = validate_items(
            parsed.get("items"), paragraph_count=len(paragraphs),
            allowed_refs=set(targets), topics_by_id=topics_by_id,
            topics_by_name=topics_by_name, is_foreign=is_foreign,
        )
    except (ValueError, _Rejected) as exc:
        outcome = _note_failure(settings, material_id, f"判定输出不可用：{exc}", token=token)
        if outcome == "superseded":
            return {"material_id": material_id, "status": "dropped",
                    "reason": "revision_replaced"}
        return {"material_id": material_id, "status": "failed", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        # 模型层什么都可能抛（连接、超时、返回结构错、被我们注入的故障）。
        # 一律算"这一次没判成"：材料回待判、失败计数 +1，T1 与聊天不受影响。
        outcome = _note_failure(settings, material_id, f"判定调用失败：{exc}", token=token)
        if outcome == "superseded":
            # 判的这份材料已经作废：不记失败、不回待判，结果直接丢掉。
            return {"material_id": material_id, "status": "dropped",
                    "reason": "revision_replaced"}
        return {"material_id": material_id, "status": "failed", "reason": str(exc)}

    try:
        outcome = _apply_result(
            settings, material, token, items, sent=targets, blocked=blocked,
        )
    except Conflict as exc:
        # 期间被接管或版本失效：不算失败，不重试，交给对方。
        return {"material_id": material_id, "status": "dropped", "reason": str(exc.message)}
    return {"material_id": material_id, **outcome}


def run_judge_round(settings: Settings, **kwargs: Any) -> dict[str, Any]:
    """给 Worker 循环用：补漏 → 标替代 → 判一批。任何一步失败都不外抛。"""
    summary: dict[str, Any] = {"registered": 0, "superseded": 0}
    try:
        summary["registered"] = backfill_pending(settings)["added"]
    except Exception:  # noqa: BLE001 - 补漏失败不该拖垮判定循环
        log.exception("材料补漏扫描失败")
    try:
        summary["superseded"] = mark_superseded(settings)
    except Exception:  # noqa: BLE001
        log.exception("材料替代标记失败")
    try:
        summary.update(run_judge_batch(settings, **kwargs))
    except Exception as exc:  # noqa: BLE001
        log.exception("材料判定批次失败")
        summary.update({"status": "error", "reason": str(exc)})
    return summary


# ─────────────────────────────────────────────────────────────
# 只读查询（面板）
# ─────────────────────────────────────────────────────────────
def pool_overview(settings: Settings, persona_id: str) -> dict[str, Any]:
    """池子的总体情况。

    两套数字，别混：

    * ``total`` 是**物理行数**，含已被替代的历史；
    * ``by_state`` / ``with_unresolved`` / ``capacity_blocked`` 只统计
      **仍对应有效当前版本**的材料——那才是还会被处理的欠账。旧版本材料留在
      行里当历史，但不该在"待判几份"里占一个位置，否则面板会说待判 3 份、
      队列却只列出 1 份，看的人无从判断哪个是对的。
    * ``not_current`` 是两者的差：不参与判定、只留档的部分。

    这个口径和 ``_next_materials`` 用的是同一段 SQL 条件，不是另算一套。
    """
    conn = connect(settings.db_path)
    current = (
        "FROM daily_material_pool p " + _CURRENT_MATERIAL_JOIN +
        " WHERE p.persona_id=? AND " + _CURRENT_MATERIAL_WHERE
    )
    try:
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_material_pool WHERE persona_id=?", (persona_id,)
        ).fetchone()[0])
        by_state = {
            str(row["state"]): int(row["n"]) for row in conn.execute(
                "SELECT p.state,COUNT(*) AS n " + current + " GROUP BY p.state", (persona_id,)
            ).fetchall()
        }
        with_unresolved = int(conn.execute(
            "SELECT COUNT(*) " + current + " AND p.unresolved_refs<>'[]'", (persona_id,)
        ).fetchone()[0])
        # 容量阻塞单独计数：它和"还在分批"看着都是未判，但只有这一种要人去调配置。
        capacity_blocked = int(conn.execute(
            "SELECT COUNT(*) " + current + " AND p.blocked_refs<>'[]'", (persona_id,)
        ).fetchone()[0])
        not_current = total - sum(by_state.values())
        topics = {
            str(row["status"]): int(row["n"]) for row in conn.execute(
                "SELECT status,COUNT(*) AS n FROM daily_topics "
                "WHERE persona_id=? GROUP BY status", (persona_id,)
            ).fetchall()
        }
        age_buckets = _age_buckets(conn, persona_id)
        last_event = conn.execute(
            "SELECT created_at FROM daily_memory_events "
            "WHERE persona_id=? AND type LIKE 'daily.material.%' ORDER BY seq DESC LIMIT 1",
            (persona_id,),
        ).fetchone()
        return {
            "persona_id": persona_id,
            "total": total,
            "by_state": by_state,
            "with_unresolved": with_unresolved,
            "capacity_blocked": capacity_blocked,
            "not_current": not_current,
            "topics": topics,
            "age_buckets": age_buckets,
            "last_activity_at": None if last_event is None else str(last_event["created_at"]),
            "judge": judge_settings_state(settings),
            "judge_enabled_setting": settings.material_judge_enabled,
        }
    finally:
        conn.close()


def _age_buckets(conn: sqlite3.Connection, persona_id: str) -> dict[str, int]:
    now = datetime.now(timezone.utc)
    buckets = {"lt_1h": 0, "lt_24h": 0, "lt_7d": 0, "gte_7d": 0}
    for row in conn.execute(
        "SELECT registered_at FROM daily_material_pool WHERE persona_id=?", (persona_id,)
    ).fetchall():
        try:
            moment = datetime.fromisoformat(str(row["registered_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        age = now - moment
        if age < timedelta(hours=1):
            buckets["lt_1h"] += 1
        elif age < timedelta(hours=24):
            buckets["lt_24h"] += 1
        elif age < timedelta(days=7):
            buckets["lt_7d"] += 1
        else:
            buckets["gte_7d"] += 1
    return buckets


def list_judgements(
    settings: Settings, persona_id: str, *, limit: int = 50, offset: int = 0,
    material_id: str | None = None,
) -> dict[str, Any]:
    """只读列表：一段文字被归到了哪、凭什么、什么时候判的。

    段落原文从正文里现切，不在库里存副本——存了就会和正文脱钩。
    """
    if type(limit) is not int or not 1 <= limit <= 200:
        raise InvalidRequest("列表范围无效")
    if type(offset) is not int or offset < 0:
        raise InvalidRequest("列表偏移无效")
    where = "j.persona_id=?"
    params: list[Any] = [persona_id]
    if material_id:
        where += " AND j.material_id=?"
        params.append(material_id)
    conn = connect(settings.db_path)
    try:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM daily_material_judgements j WHERE {where}", params
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT j.id,j.material_id,j.topic_id,j.judgement,j.paragraph_refs,j.reason,"
            "j.decided_by,j.is_current,j.created_at,j.last_checked_at,"
            "t.name AS topic_name,t.status AS topic_status,"
            "p.memory_id,p.revision_id,p.state AS material_state,p.paragraph_count,"
            "p.unresolved_refs,p.blocked_refs,p.judge_failures,p.last_error,p.registered_at,"
            "m.title AS memory_title "
            f"FROM daily_material_judgements j "
            "JOIN daily_material_pool p ON p.id=j.material_id "
            "LEFT JOIN daily_topics t ON t.id=j.topic_id "
            "LEFT JOIN daily_memories m ON m.id=p.memory_id "
            f"WHERE {where} "
            "ORDER BY j.created_at DESC, j.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    finally:
        conn.close()

    body_cache: dict[str, list[str]] = {}
    items: list[dict[str, Any]] = []
    for row in rows:
        revision_id = str(row["revision_id"])
        if revision_id not in body_cache:
            try:
                body_cache[revision_id] = _load_paragraphs(
                    settings, persona_id, revision_id
                )[0]
            except (Conflict, NotFound, ServiceUnavailable):
                # 版本已过期：段落原文读不出来是正常情况，列表照常显示归属，
                # 只是摘录为空——这本身就是"待复核"的信号。
                body_cache[revision_id] = []
        paragraphs = body_cache[revision_id]
        refs = [int(ref) for ref in json.loads(row["paragraph_refs"])]
        excerpts = [
            {"ref": ref,
             "text": (paragraphs[ref - 1][:160] + "…") if ref - 1 < len(paragraphs)
                     and len(paragraphs[ref - 1]) > 160
                     else (paragraphs[ref - 1] if ref - 1 < len(paragraphs) else "")}
            for ref in refs
        ]
        items.append({
            "id": str(row["id"]),
            "material_id": str(row["material_id"]),
            "memory_id": str(row["memory_id"]),
            "memory_title": str(row["memory_title"] or ""),
            "revision_id": revision_id,
            "topic_id": None if row["topic_id"] is None else str(row["topic_id"]),
            "topic_name": None if row["topic_name"] is None else str(row["topic_name"]),
            "topic_status": None if row["topic_status"] is None else str(row["topic_status"]),
            "judgement": str(row["judgement"]),
            "is_current": bool(row["is_current"]),
            "paragraph_refs": refs,
            "excerpts": excerpts,
            "reason": str(row["reason"] or ""),
            "decided_by": str(row["decided_by"]),
            "material_state": str(row["material_state"]),
            "paragraph_count": int(row["paragraph_count"]),
            "unresolved_refs": json.loads(row["unresolved_refs"] or "[]"),
            "blocked_refs": json.loads(row["blocked_refs"] or "[]"),
            "judge_failures": int(row["judge_failures"]),
            "last_error": None if row["last_error"] is None else str(row["last_error"]),
            "created_at": str(row["created_at"]),
            "last_checked_at": str(row["last_checked_at"]),
        })
    return {"total": total, "items": items}


def queue_preview(settings: Settings, persona_id: str, *, limit: int = 20) -> dict[str, Any]:
    """还没判或需要补判的材料清单（面板用，不触发任何模型调用）。"""
    rows = _next_materials(settings, persona_id, limit)
    return {
        "total": len(rows),
        "items": [
            {
                "id": str(row["id"]),
                "memory_id": str(row["memory_id"]),
                "revision_id": str(row["revision_id"]),
                "state": str(row["state"]),
                "paragraph_count": int(row["paragraph_count"]),
                "unresolved_refs": json.loads(row["unresolved_refs"] or "[]"),
                # 尚未送出里"单独送都装不下"的那部分。它和 unresolved 分开显示：
                # 前者再等一会就会前进，后者不调容量永远不动。
                "blocked_refs": json.loads(row["blocked_refs"] or "[]"),
                "judge_attempts": int(row["judge_attempts"]),
                "judge_failures": int(row["judge_failures"]),
                "last_error": None if row["last_error"] is None else str(row["last_error"]),
                "registered_at": str(row["registered_at"]),
            }
            for row in rows
        ],
    }


# ─────────────────────────────────────────────────────────────
# 后台循环（只在显式启用的实例上起）
# ─────────────────────────────────────────────────────────────
class MaterialJudgeLoop:
    """周期跑判定。线程只做一件事，失败自己吞掉并继续下一轮。

    与作业调度的 Worker 主循环分开：判定是网络调用，可能一次几秒到几十秒，
    塞进作业轮询里会让作业调度跟着卡住。
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.material_judge_interval_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, Any] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="material-judge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.last_summary = run_judge_round(self.settings)


def include_material_in_round(
    settings: Settings, *, persona_id: str, topic_id: str, material_id: str,
) -> dict[str, Any]:
    """把一份历史材料**显式**纳入当前轮（内部方法，本步不做界面）。

    "显式"是这件事的全部意义：新材料自动进本轮，旧材料只有人（或将来某个明确
    的规则）说"它也得算进这一轮"才进。否则到期释放过的材料会在下一轮自动回流，
    轮次就只是个标签。
    """
    conn = connect(settings.db_path)
    try:
        topic = conn.execute(
            "SELECT id,persona_id,status,current_round_no FROM daily_topics WHERE id=?",
            (topic_id,),
        ).fetchone()
        if topic is None or str(topic["persona_id"]) != persona_id:
            raise NotFound("主题不存在或不属于该人格")
        if str(topic["status"]) != "candidate":
            raise Conflict("只有候选主题才能纳入材料")
        judgement = conn.execute(
            "SELECT id FROM daily_material_judgements "
            "WHERE material_id=? AND topic_id=? AND is_current=1",
            (material_id, topic_id),
        ).fetchone()
        if judgement is None:
            raise Conflict("这份材料没有指向该主题的当前判定，不能纳入")
        with tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO daily_topic_round_materials "
                "(id,persona_id,topic_id,round_no,material_id,judgement_id,added_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_id("roundmat"), persona_id, topic_id,
                 int(topic["current_round_no"]), material_id, str(judgement["id"]),
                 utcnow_iso()),
            )
        return {"status": "included", "topic_id": topic_id, "material_id": material_id,
                "round_no": int(topic["current_round_no"])}
    finally:
        conn.close()
