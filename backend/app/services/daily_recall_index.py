"""召回底座：段落派生索引（docs/26 第四、五节）。

权威数据（原子记忆、主题摘要）与索引是「正文—派生」关系：索引坏了可以整段
重建，权威表一行不动。本模块的一切写操作只落在四张索引表里：

- ``daily_recall_index_jobs``        索引任务（登记 / 领取 / 重试 / 作废）
- ``daily_recall_passages``          段落派生索引（按代次组织，原子切换）
- ``daily_recall_passage_embeddings`` 段落向量（passage_id + model 唯一）
- ``daily_recall_state``             同轮预留与观测（本模块只建表不写逻辑，
                                     供后续检索/注入步骤使用）

设计要点（docs/26 §四、§五）：

- **同事务登记**：原子记忆创建/修订、主题摘要首建/更新的提交事务内调用
  :func:`enqueue_for_atomic_memory` / :func:`enqueue_for_digest`。登记失败随权威
  数据一起回滚——宁可发布失败重试，不允许出现"正文换了版本、索引还指向
  旧版"的窗口。
- **指纹幂等**：任务指纹 = 来源 + 实体 + 目标版本 + 正文哈希 + 拆段器版本
  + embedding 模型。同指纹重复登记返回已有任务。
- **提交栅栏**：worker 完成外部调用（读正文、embedding）后，必须在事务内
  重新核验「任务处理权 + 目标版本仍是 current + 正文哈希一致 + 实体仍有效」，
  全部通过才原子激活新代次段落。核验不过 → 任务作废（superseded），
  索引一行不动。
- **向量尽力而为**：embedding 档案未配置视为配置性缺失——段落照常激活、
  向量留空（关键词检索不受影响）；embedding 调用瞬时失败则任务退避重试，
  段落不激活。两种情况的取舍都写死在 :func:`run_job` 里。

本模块不调用大模型；embedding 是外部小模型调用，全部发生在数据库事务外。
"""

from __future__ import annotations

from ..clock import iso_utc
from . import daily_persona_activity as activity_gate

import hashlib
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..ids import new_id
from ..security import PathSecurityError, resolve_within
from . import daily_recall_fts
from .daily_recall_shared import _request_embeddings

log = logging.getLogger(__name__)


class EmbeddingProfileMissing(RuntimeError):
    """embedding 档案未配置/不可读：配置性缺失，不是瞬时故障。"""

# 拆段器版本：拆段规则一变，所有段落必须按新代次重建，旧行全部 superseded。
# 改动拆段逻辑时必须同时提升这个版本号。
PARSER_VERSION = "p1"

#: 段落/线索向量配方版本（v128）：输入拼装方式（前缀、截断、归一化）一变就加一。
#: 向量复用与过期重建都按它判定，避免"同文本但配方变了"被当成可复用。
EMBED_RECIPE_VERSION = "r1"

# 单段落正文上限（Unicode 字符）。超过按句子边界再切；不截断句子。
PARAGRAPH_MAX_CHARS = 1200

# 领取租约与重试。
LEASE_SECONDS = 900
MAX_ATTEMPTS = 5
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600

# 一次 embedding 请求最多带多少段（与 daily_recall 的批处理口径一致）。
EMBED_BATCH = 32

# 段落 ID：确定性派生，重复构建不产生新行。
_PASSAGE_PREFIX = "rp"
_JOB_PREFIX = "ridxjob"


# ─────────────────────────────────────────────────────────────
# 拆段器（确定性）
# ─────────────────────────────────────────────────────────────


def split_passages(text: str, *, max_chars: int = PARAGRAPH_MAX_CHARS) -> list[dict[str, Any]]:
    """把 Markdown 正文确定性拆成段落单元。

    规则（parser_version="p1"）：

    - 标题行（``#`` 开头）开启一个新单元，并与紧随其后的正文合并——
      「标题与其正文作为同一结构单元」（docs/26 §七）；
    - 非标题文本按空行分块；
    - 超过 ``max_chars`` 的块按句子边界（。！？；\n）再切，不截断句子；
    - 全空白单元丢弃；
    - ``paragraph_no`` 从 1 连续编号；``char_start/char_end`` 是原文码点偏移，
      按偏移切片必然还原出 ``content``。

    同一输入永远得到同一输出——这是"索引可重建"的根基。
    """
    units: list[tuple[int, int, str]] = []  # (start, end, content)
    lines = text.splitlines(keepends=True)
    cursor = 0
    current_start: int | None = None
    current_buf: list[str] = []
    in_title_unit = False

    def _flush() -> None:
        nonlocal current_start
        if current_start is None:
            return
        end = current_start + sum(len(part) for part in current_buf)
        content = "".join(current_buf)
        if content.strip():
            units.append((current_start, end, content))
        current_start = None
        current_buf.clear()

    for line in lines:
        stripped = line.strip()
        is_title = stripped.startswith("#") and len(stripped) > 1 and stripped[1] in "# "
        if is_title:
            _flush()
            in_title_unit = True
            current_start = cursor
            current_buf.append(line)
        elif stripped == "":
            if current_start is not None:
                has_body = any(
                    not part.strip().startswith("#") for part in current_buf[1:]
                )
                # 空行必须并入 buf：偏移量按原文连续计，跳过任何一行都会让
                # char_start/char_end 切不回原文（拆段器确定性的另一半）。
                current_buf.append(line)
                if not (in_title_unit and not has_body):
                    _flush()
                    in_title_unit = False
        else:
            if current_start is None:
                current_start = cursor
                current_buf.append(line)
            else:
                current_buf.append(line)
        cursor += len(line)
    _flush()

    passages: list[dict[str, Any]] = []
    no = 0
    for start, end, content in units:
        raw = content.rstrip()
        if len(raw) <= max_chars:
            no += 1
            passages.append({
                "paragraph_no": no,
                "char_start": start,
                "char_end": start + len(raw),
                "content": raw,
            })
            continue
        # 超长块：按句子边界切（含结尾标点），单句超限才硬切。
        # 注意 _split_by_sentences 把 \n 当句界字符，piece 边缘可能带 \n；
        # 偏移推进必须按**原始 piece 长度**，剥离的前导 \n 用 lead 补偿，
        # 否则 char_start/char_end 切不回原文（实测 300 组随机输入 68 组漂移）。
        offset = start
        for piece in _split_by_sentences(raw, max_chars):
            stripped_piece = piece.strip("\n")
            if not stripped_piece:
                offset += len(piece)
                continue
            # lead 只算**前导** \n（尾部剥离由 char_end 止于 \n 前体现）；
            # 用两端 strip 的差值会把尾部 \n 误当偏移，整段右移。
            lead = len(piece) - len(piece.lstrip("\n"))
            no += 1
            passages.append({
                "paragraph_no": no,
                "char_start": offset + lead,
                "char_end": offset + lead + len(stripped_piece),
                "content": stripped_piece,
            })
            offset += len(piece)
    return passages


def _split_by_sentences(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for ch in text:
        buf.append(ch)
        buf_len += 1
        if ch in "。！？；\n" and buf_len >= max_chars * 0.5:
            pieces.append("".join(buf))
            buf = []
            buf_len = 0
        elif buf_len >= max_chars:
            # 一整句就超限：按上限硬切（整句超限只有超长表格/引用会触发）。
            pieces.append("".join(buf))
            buf = []
            buf_len = 0
    if buf:
        pieces.append("".join(buf))
    return pieces


def passage_id(revision_id: str, parser_version: str, generation: int, paragraph_no: int) -> str:
    digest = hashlib.sha256(
        f"{revision_id}|{parser_version}|{generation}|{paragraph_no}".encode("utf-8")
    ).hexdigest()
    return _PASSAGE_PREFIX + digest[:24]


# ─────────────────────────────────────────────────────────────
# 登记（权威提交事务内调用）
# ─────────────────────────────────────────────────────────────


def _embedding_model_id(settings: Settings) -> str:
    """embedding 档案的模型名；未配置返回空串（向量路缺失，不是故障）。"""
    try:
        from ..model_profiles import get_chat_profile

        profile = get_chat_profile(settings, "embedding")
        return str(profile.get("model") or "")
    except Exception:  # noqa: BLE001 —— 配置缺失/损坏都不阻塞登记
        return ""


def enqueue(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    persona_id: str,
    source_kind: str,
    entity_id: str,
    revision_id: str,
    body_sha256: str,
    embedding_model: str | None = None,
    parser_version: str = PARSER_VERSION,
) -> str:
    """在**调用方已开启的事务**里登记一个索引任务。

    - 同指纹已有任务：直接返回该任务 ID（pending/running/retry/succeeded 都是幂等）；
      同指纹任务若曾被新版本压掉（superseded）而权威指针又回到了它，重新拉起。
    - 新任务：generation 取该实体历史最大值 +1。
    - 同实体的旧 pending/retry 任务压成 superseded；**running 的不压**——
      它们完成后会被提交栅栏拦下（docs/26 §五）。
    """
    if source_kind not in {"topic_digest", "atomic_memory", "self_awareness"}:
        raise ValueError(f"未知的索引来源类型：{source_kind}")
    if embedding_model is None:
        embedding_model = _embedding_model_id(settings)
    now = utcnow_iso()
    existing = conn.execute(
        "SELECT id, status FROM daily_recall_index_jobs "
        "WHERE source_kind=? AND entity_id=? AND target_revision_id=? "
        "AND body_sha256=? AND parser_version=? AND embedding_model=?",
        (source_kind, entity_id, revision_id, body_sha256, parser_version, embedding_model),
    ).fetchone()
    if existing is not None:
        if str(existing["status"]) == "superseded":
            conn.execute(
                "UPDATE daily_recall_index_jobs SET status='pending', next_retry_at=NULL, "
                "lease_token=NULL, lease_until=NULL, finished_at=NULL, updated_at=? WHERE id=?",
                (now, existing["id"]),
            )
        return str(existing["id"])

    generation = int(conn.execute(
        "SELECT COALESCE(MAX(generation),0)+1 FROM daily_recall_index_jobs "
        "WHERE source_kind=? AND entity_id=?",
        (source_kind, entity_id),
    ).fetchone()[0])
    job_id = new_id(_JOB_PREFIX)
    conn.execute(
        "INSERT INTO daily_recall_index_jobs "
        "(id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,"
        "parser_version,embedding_model,generation,status,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
        (job_id, persona_id, source_kind, entity_id, revision_id, body_sha256,
         parser_version, embedding_model, generation, now, now),
    )
    conn.execute(
        "UPDATE daily_recall_index_jobs SET status='superseded', finished_at=?, updated_at=? "
        "WHERE source_kind=? AND entity_id=? AND id<>? AND status IN ('pending','retry')",
        (now, now, source_kind, entity_id, job_id),
    )
    return job_id


def enqueue_for_atomic_memory(
    conn: sqlite3.Connection, settings: Settings, atomic_memory_id: str,
) -> str | None:
    """原子记忆创建/修订事务内的索引登记入口；非 active 或 private 域一律不进普通索引。"""
    row = conn.execute(
        "SELECT m.persona_id, m.status, COALESCE(d.system_key,'') AS system_key, "
        "r.id AS revision_id, r.content_sha256 "
        "FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "LEFT JOIN daily_atomic_memory_revisions r ON r.id = m.current_revision_id "
        "WHERE m.id=?",
        (atomic_memory_id,),
    ).fetchone()
    if row is None or str(row["status"]) != "active" or str(row["system_key"]) == "private":
        return None
    if row["revision_id"] is None or row["content_sha256"] is None:
        return None
    return enqueue(
        conn, settings,
        persona_id=str(row["persona_id"]),
        source_kind="atomic_memory",
        entity_id=atomic_memory_id,
        revision_id=str(row["revision_id"]),
        body_sha256=str(row["content_sha256"]),
    )


def enqueue_for_digest(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    persona_id: str,
    topic_id: str,
    digest_id: str,
    revision_id: str,
    body_sha256: str,
) -> str:
    """主题摘要首建/更新事务内的登记入口。"""
    return enqueue(
        conn, settings,
        persona_id=persona_id,
        source_kind="topic_digest",
        entity_id=digest_id,
        revision_id=revision_id,
        body_sha256=body_sha256,
    )


def enqueue_for_self_awareness(
    conn: sqlite3.Connection, settings: Settings, self_awareness_id: str,
) -> str | None:
    """活跃 T3 自我认知创建/修订事务内的索引登记入口；非 active 或已升格常驻 T4 时自动摘除。"""
    row = conn.execute(
        "SELECT s.persona_id, s.status, r.id AS revision_id, r.sha256, "
        "EXISTS ("
        "  SELECT 1 FROM daily_core_memory_t3_links l "
        "  JOIN daily_core_memories cm ON cm.id = l.core_memory_id "
        "  WHERE l.t3_id = s.id AND cm.status='active' AND cm.residency_state='resident'"
        ") AS in_resident_t4 "
        "FROM daily_self_awareness s "
        "LEFT JOIN daily_self_awareness_revisions r ON r.id = s.current_revision_id "
        "WHERE s.id=?",
        (self_awareness_id,),
    ).fetchone()
    if row is None or str(row["status"]) != "active" or int(row["in_resident_t4"] or 0):
        drop_for_self_awareness(conn, self_awareness_id)
        return None
    if row["revision_id"] is None or row["sha256"] is None:
        return None
    job_id = enqueue(
        conn, settings,
        persona_id=str(row["persona_id"]),
        source_kind="self_awareness",
        entity_id=self_awareness_id,
        revision_id=str(row["revision_id"]),
        body_sha256=str(row["sha256"]),
    )
    # 若该版本曾成功建过索引但后被摘除（active 段落已不存在），enqueue 的指纹幂等会直接返回
    # 旧 succeeded 任务；必须显式递增 generation 并重新拉回 pending，避免与历史 superseded 段落撞键。
    job_row = conn.execute(
        "SELECT status, generation FROM daily_recall_index_jobs WHERE id=?",
        (job_id,),
    ).fetchone()
    if job_row is not None and str(job_row["status"]) == "succeeded":
        has_active_passage = conn.execute(
            "SELECT 1 FROM daily_recall_passages "
            "WHERE source_kind='self_awareness' AND entity_id=? AND revision_id=? AND state='active' LIMIT 1",
            (self_awareness_id, str(row["revision_id"])),
        ).fetchone() is not None
        if not has_active_passage:
            max_passage_gen = int(conn.execute(
                "SELECT COALESCE(MAX(generation), 0) FROM daily_recall_passages WHERE revision_id=?",
                (str(row["revision_id"]),),
            ).fetchone()[0])
            next_gen = max(int(job_row["generation"]), max_passage_gen) + 1
            conn.execute(
                "UPDATE daily_recall_index_jobs SET status='pending', generation=?, attempts=0, "
                "next_retry_at=NULL, lease_token=NULL, lease_until=NULL, started_at=NULL, "
                "finished_at=NULL, last_error='', updated_at=? WHERE id=?",
                (next_gen, utcnow_iso(), job_id),
            )
    return job_id


def drop_for_self_awareness(conn: sqlite3.Connection, self_awareness_id: str) -> None:
    """当 T3 休眠/合并/升格常驻 T4 时，摘除其召回段落与 FTS 索引。"""
    conn.execute(
        "UPDATE daily_recall_passages SET state='superseded' "
        "WHERE source_kind='self_awareness' AND entity_id=? AND state='active'",
        (self_awareness_id,),
    )
    conn.execute(
        "DELETE FROM daily_recall_fts WHERE source_kind='self_awareness' AND entity_id=?",
        (self_awareness_id,),
    )


# ─────────────────────────────────────────────────────────────
# 领取与执行（worker 侧）
# ─────────────────────────────────────────────────────────────


def _retire_legacy_jobs_tx(conn: sqlite3.Connection, now: str) -> None:
    """End retired work without reading retired authority or stealing a live lease."""
    conn.execute(
        "UPDATE daily_recall_index_jobs SET status='superseded',last_error='retired_source',"
        "finished_at=?,updated_at=?,next_retry_at=NULL,lease_token=NULL,lease_until=NULL "
        "WHERE source_kind='batch' AND (status IN ('pending','retry') "
        "OR (status='running' AND (lease_until IS NULL OR lease_until<=? OR lease_token IS NULL)))",
        (now, now, now),
    )
    conn.execute("UPDATE daily_recall_passages SET state='superseded' WHERE source_kind='batch' AND state='active'")
    conn.execute("DELETE FROM daily_recall_fts WHERE source_kind='batch'")


def claim_jobs(settings: Settings, *, limit: int = 4, worker_id: str = "recall-index") -> list[dict[str, Any]]:
    """领取待处理任务：一条一条条件 UPDATE，命中才算领到（租约防双跑）。

    除 ``pending``/``retry`` 外，**崩溃悬挂的 ``running`` 任务**（进程被杀、
    租约未释放）在 ``lease_until`` 过期后由同一条条件 UPDATE 原子回收：
    换新 token 重新领取、attempts 继续累计。旧进程若其实还活着，它的
    收尾（``_finish``/``_defer``）与栅栏复核都带旧 token，命中不了
    ``lease_token=?`` 只会得到 lost/作废——不会双写，也不会双激活。
    """
    now = utcnow_iso()
    claimed: list[dict[str, Any]] = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _retire_legacy_jobs_tx(conn, now)
            candidates = conn.execute(
                "SELECT id FROM daily_recall_index_jobs "
                "WHERE NOT EXISTS (SELECT 1 FROM meta WHERE key='persona_paused:' || daily_recall_index_jobs.persona_id) "
                "AND ((status IN ('pending','retry') "
                "       AND (next_retry_at IS NULL OR next_retry_at<=?) "
                "       AND (lease_until IS NULL OR lease_until<?)) "
                "   OR (status='running' AND lease_until IS NOT NULL AND lease_until<?)) "
                "ORDER BY created_at LIMIT ?",
                (now, now, now, limit),
            ).fetchall()
            token = new_id("ridxtok")
            until = _lease_until(now)
            for row in candidates:
                updated = conn.execute(
                    "UPDATE daily_recall_index_jobs SET status='running', lease_token=?, "
                    "lease_until=?, attempts=attempts+1, started_at=COALESCE(started_at,?), "
                    "updated_at=? WHERE id=? AND ("
                    "status IN ('pending','retry') "
                    "AND (next_retry_at IS NULL OR next_retry_at<=?) "
                    "AND (lease_until IS NULL OR lease_until<?) "
                    "OR status='running' AND lease_until IS NOT NULL AND lease_until<?)",
                    (token, until, now, now, row["id"], now, now, now),
                ).rowcount
                if updated:
                    job = conn.execute(
                        "SELECT * FROM daily_recall_index_jobs WHERE id=?", (row["id"],)
                    ).fetchone()
                    claimed.append({**dict(job), "_token": token, "_worker_id": worker_id})
                if len(claimed) >= limit:
                    break
    finally:
        conn.close()
    return claimed


def _lease_until(now: str) -> str:
    base = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return iso_utc(base + timedelta(seconds=LEASE_SECONDS))


def run_index_round(settings: Settings, *, limit: int = 4) -> dict[str, int]:
    """跑一轮：领取 → 执行 → 汇总。供 IndexLoop 与 --index-once 共用。"""
    summary = {"claimed": 0, "succeeded": 0, "retry": 0, "failed": 0,
               "superseded": 0, "lost": 0}
    jobs = claim_jobs(settings, limit=limit)
    summary["claimed"] = len(jobs)
    for job in jobs:
        try:
            outcome = run_job(settings, job)
        except Exception:  # noqa: BLE001 —— 单任务崩溃不拖垮整轮：
            # 租约原样悬挂；lease_until 过期后 claim_jobs 会把悬挂的
            # running 任务原子回收（换新 token 重领），旧 token 的收尾
            # 命中不了只会 lost，不会双写。
            log.exception("索引任务 %s 执行异常", job.get("id"))
            outcome = "retry"
        summary[outcome] = summary.get(outcome, 0) + 1
    return summary


def run_job(settings: Settings, job: dict[str, Any]) -> str:
    """执行单个索引任务，返回结果分类（succeeded/retry/failed/superseded/lost）。"""
    with activity_gate.activity(settings, job["persona_id"], "index") as allowed:
        if not allowed:
            return "lost"
        return _run_active_job(settings, job)


def _run_active_job(settings, job):
    job_id = str(job["id"])
    token = str(job["_token"])
    source_kind = str(job["source_kind"])
    entity_id = str(job["entity_id"])

    if source_kind == "batch":
        return _finish(settings, job_id, token, "superseded", "retired_source")

    # ── 权威快照（事务外读取；提交时还会在事务内重核）──
    snapshot = _authoritative_snapshot(settings, source_kind, entity_id)
    if snapshot is None or str(snapshot["revision_id"]) != str(job["target_revision_id"]):
        return _finish(settings, job_id, token, "superseded", "entity_or_revision_gone",
                       drop_revision=str(job["target_revision_id"]))
    if source_kind == "atomic_memory":
        body = snapshot.get("body_text")
    else:
        body = _read_body(settings, str(snapshot["relative_path"]))
    if body is None:
        # 正文不可读走退避重试（与瞬时故障同一通道）：不设 next_retry_at
        # 会被 claim 无间隔反复领取，且永远到不了 failed 上限。
        return _defer(settings, job_id, token, int(job["attempts"]),
                      RuntimeError("body_unreadable"))
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if body_sha != str(snapshot["sha256"]):
        return _finish(settings, job_id, token, "superseded", "body_hash_mismatch",
                       drop_revision=str(job["target_revision_id"]))

    passages = split_passages(body)

    # ── 关键词索引（事务外分词；FTS 只是派生数据，随本次提交同事务写入）──
    fts_rows = _fts_rows(job, passages, _passage_tokens(passages))

    # ── 向量（事务外；瞬时失败退避重试，配置缺失则跳过）──
    embedding_model = str(job["embedding_model"] or "")
    vectors: dict[int, list[float]] = {}
    cue_texts: list[str] = []
    cue_vectors: list[list[float]] = []
    if source_kind == "atomic_memory":
        cue_texts = daily_recall_fts.parse_cues(snapshot.get("cues_json"))
    if embedding_model:
        # 执行时解析当前档案：模型已切换 → 本任务作废并按当前模型重入队
        # （按旧模型名落库会让检索的模型过滤永远查不到这些向量）。
        current_model = _embedding_model_id(settings)
        if current_model and current_model != embedding_model:
            return _requeue_model_changed(settings, job, current_model)
        try:
            vectors = _compute_vectors(settings, passages)
            if cue_texts:
                cue_vectors = _compute_cue_vectors(settings, cue_texts)
        except EmbeddingProfileMissing:
            # 登记时配置了 embedding、构建时档案被移除：视为配置性缺失，
            # 段落照常激活（关键词检索不受影响），向量等重建补齐。
            vectors = {}
            cue_vectors = []
            log.warning("任务 %s：embedding 档案缺失，本代次只建段落索引", job_id)
        except Exception as exc:  # noqa: BLE001
            return _defer(settings, job_id, token, int(job["attempts"]), exc)

    # ── 提交栅栏：同事务核验处理权 + 版本 + 哈希 + 实体状态，全过才激活 ──
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            current = conn.execute(
                "SELECT status, lease_token, lease_until FROM daily_recall_index_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if current is None or str(current["status"]) != "running" \
                    or str(current["lease_token"] or "") != token \
                    or not current["lease_until"] or str(current["lease_until"]) <= utcnow_iso():
                return "lost"
            fresh = _authoritative_snapshot_tx(conn, source_kind, entity_id)
            ok = (
                fresh is not None
                and str(fresh["revision_id"]) == str(job["target_revision_id"])
                and str(fresh["sha256"]) == str(job["body_sha256"])
                and str(fresh["state"]) == "current"
                and bool(fresh["entity_active"])
            )
            if not ok:
                conn.execute(
                    "UPDATE daily_recall_index_jobs SET status='superseded', finished_at=?, "
                    "updated_at=?, last_error='fence_rejected' WHERE id=?",
                    (utcnow_iso(), utcnow_iso(), job_id),
                )
                conn.execute(
                    "DELETE FROM daily_recall_fts WHERE revision_id=?",
                    (str(job["target_revision_id"]),),
                )
                return "superseded"
            _publish_passages_tx(conn, job, snapshot, passages, vectors, fts_rows)
            now = utcnow_iso()
            # 线索向量：只对原子记忆；同修订同模型整份替换。
            if cue_texts and cue_vectors and embedding_model:
                conn.execute(
                    "DELETE FROM daily_recall_cue_embeddings "
                    "WHERE atomic_memory_id=? AND model=?",
                    (entity_id, embedding_model),
                )
                for cue_no, (cue, vector) in enumerate(zip(cue_texts, cue_vectors), 1):
                    conn.execute(
                        "INSERT INTO daily_recall_cue_embeddings "
                        "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                        " model,dimensions,vector_json,recipe_version,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (str(job["persona_id"]), entity_id, str(job["target_revision_id"]),
                         cue_no, hashlib.sha256(cue.encode("utf-8")).hexdigest(),
                         embedding_model, len(vector),
                         json.dumps(vector, ensure_ascii=False), EMBED_RECIPE_VERSION, now),
                    )
            conn.execute(
                "UPDATE daily_recall_index_jobs SET status='succeeded', finished_at=?, "
                "updated_at=?, lease_token=NULL, lease_until=NULL, last_error='' WHERE id=?",
                (now, now, job_id),
            )
            return "succeeded"
    finally:
        conn.close()


def _passage_tokens(passages):
    return {int(p["paragraph_no"]): daily_recall_fts.tokenized(str(p["content"])) for p in passages}


def _fts_rows(job, passages, tokens):
    source_kind, entity_id = job["source_kind"], job["entity_id"]
    return [
        {
            "passage_id": passage_id(
                str(job["target_revision_id"]), str(job["parser_version"]),
                int(job["generation"]), int(passage["paragraph_no"]),
            ),
            "persona_id": str(job["persona_id"]),
            "source_kind": source_kind,
            "entity_id": entity_id,
            "revision_id": str(job["target_revision_id"]),
            "paragraph_no": int(passage["paragraph_no"]),
            "parser_version": str(job["parser_version"]),
            "generation": int(job["generation"]),
            "tokens": tokens[int(passage["paragraph_no"])],
        }
        for passage in passages
    ]

def _publish_passages_tx(conn, job, snapshot, passages, vectors, fts_rows):
    """调用者已校验权威版本，在其写事务中一次切换段落、向量和关键词。"""
    source_kind, entity_id = job["source_kind"], job["entity_id"]
    embedding_model = job["embedding_model"]
    generation = int(job["generation"])
    now = utcnow_iso()
    conn.execute(
        "UPDATE daily_recall_passages SET state='superseded' "
        "WHERE source_kind=? AND entity_id=? AND parser_version=? AND generation<?",
        (source_kind, entity_id, str(job["parser_version"]), generation),
    )
    for passage in passages:
        pid = passage_id(
            str(job["target_revision_id"]), str(job["parser_version"]),
            generation, int(passage["paragraph_no"]),
        )
        psha = hashlib.sha256(passage["content"].encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT OR IGNORE INTO daily_recall_passages "
            "(id,persona_id,source_kind,topic_id,digest_id,atomic_memory_id,entity_id,"
            "revision_id,paragraph_no,char_start,char_end,parser_version,generation,"
            "body_sha256,passage_sha256,content,state,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?)",
            (pid, str(job["persona_id"]), source_kind,
             str(snapshot["topic_id"]) if source_kind == "topic_digest" else None,
             entity_id if source_kind == "topic_digest" else None,
             entity_id if source_kind == "atomic_memory" else None,
             entity_id, str(job["target_revision_id"]),
             int(passage["paragraph_no"]), int(passage["char_start"]),
             int(passage["char_end"]), str(job["parser_version"]), generation,
             str(job["body_sha256"]), psha, passage["content"], now),
        )
        vector = vectors.get(int(passage["paragraph_no"]))
        if vector is not None and embedding_model:
            store_passage_vector(
                conn, passage_id=pid, model=embedding_model, vector=vector,
                passage_sha=psha, recipe_version=EMBED_RECIPE_VERSION, created_at=now)
    # 关键词索引：旧代次与段落 superseded 同步清掉，本修订整份替换。
    daily_recall_fts.delete_generations_before(
        conn, source_kind=source_kind, entity_id=entity_id, generation=generation,
    )
    daily_recall_fts.replace_revision(conn, fts_rows)


def prepare_digest_index(settings, body):
    """回顾写入前准备索引，网络和分词均不占写事务。"""
    passages = split_passages(body)
    if not passages:
        raise ValueError("empty_digest_passages")
    model = _embedding_model_id(settings)
    vectors = _compute_vectors(settings, passages) if model else {}
    if model and any(not vectors.get(int(p["paragraph_no"])) for p in passages):
        raise ValueError("incomplete_digest_vectors")
    return passages, _passage_tokens(passages), model, vectors


def publish_digest_index_tx(conn, settings, prepared, *, persona_id, topic_id, digest_id, revision_id, sha):
    passages, tokens, model, vectors = prepared
    if _embedding_model_id(settings) != model:
        raise ValueError("embedding_model_changed")
    job_id = enqueue(conn, settings, persona_id=persona_id, source_kind="topic_digest",
                     entity_id=digest_id, revision_id=revision_id, body_sha256=sha, embedding_model=model)
    job = conn.execute("SELECT * FROM daily_recall_index_jobs WHERE id=?", (job_id,)).fetchone()
    snapshot = _authoritative_snapshot_tx(conn, "topic_digest", digest_id)
    if (job["status"] != "pending" or not snapshot or snapshot["revision_id"] != revision_id
            or not snapshot["entity_active"] or snapshot["sha256"] != sha or snapshot["topic_id"] != topic_id):
        raise ValueError("digest_index_changed")
    _publish_passages_tx(conn, job, snapshot, passages, vectors, _fts_rows(job, passages, tokens))
    now = utcnow_iso()
    conn.execute("UPDATE daily_recall_index_jobs SET status='succeeded',finished_at=?,updated_at=? WHERE id=?",
                 (now, now, job_id))


def store_passage_vector(
    conn: sqlite3.Connection, *, passage_id: str, model: str, vector: list[float],
    passage_sha: str, recipe_version: str, created_at: str,
) -> None:
    """写一条段落向量。冲突时**覆盖**而不是忽略。

    段落 id 在换配方/换解析器时可能不变，``DO NOTHING`` 会让任务"成功"却留
    着旧配方向量；而查询侧按配方过滤 → 这些段落永远用不上向量，``requeue``
    也补不回来（每轮任务都成功、每轮都写不进去）。审计 P2-2。
    """
    conn.execute(
        "INSERT INTO daily_recall_passage_embeddings "
        "(passage_id,model,dimensions,vector_json,passage_sha256,recipe_version,created_at) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(passage_id,model) DO UPDATE SET "
        "dimensions=excluded.dimensions, vector_json=excluded.vector_json, "
        "passage_sha256=excluded.passage_sha256, "
        "recipe_version=excluded.recipe_version, created_at=excluded.created_at",
        (passage_id, model, len(vector), json.dumps(vector, ensure_ascii=False),
         passage_sha, recipe_version, created_at),
    )


def _authoritative_snapshot(settings: Settings, source_kind: str, entity_id: str) -> dict[str, Any] | None:
    conn = connect(settings.db_path)
    try:
        return _authoritative_snapshot_tx(conn, source_kind, entity_id)
    finally:
        conn.close()


def _authoritative_snapshot_tx(
    conn: sqlite3.Connection, source_kind: str, entity_id: str
) -> dict[str, Any] | None:
    if source_kind == "atomic_memory":
        row = conn.execute(
            "SELECT r.id AS revision_id, r.content_sha256 AS sha256, r.state, "
            "'' AS relative_path, r.content AS body_text, r.cues_json, m.domain_id, "
            "m.status AS entity_status, "
            "(m.status='active' AND COALESCE(d.system_key,'')<>'private') AS entity_active "
            "FROM daily_atomic_memories m "
            "JOIN daily_domains d ON d.id=m.domain_id "
            "JOIN daily_atomic_memory_revisions r ON r.id=m.current_revision_id "
            "WHERE m.id=?",
            (entity_id,),
        ).fetchone()
    elif source_kind == "topic_digest":
        row = conn.execute(
            "SELECT r.id AS revision_id, r.sha256, r.state, r.relative_path, "
            "d.topic_id, d.status AS entity_status, (t.status='active') AS entity_active "
            "FROM daily_topic_digests d JOIN daily_topic_digest_revisions r "
            "ON r.id=d.current_revision_id JOIN daily_topics t ON t.id=d.topic_id "
            "WHERE d.id=?",
            (entity_id,),
        ).fetchone()
    elif source_kind == "self_awareness":
        row = conn.execute(
            "SELECT r.id AS revision_id, r.sha256, r.state, r.relative_path, "
            "s.status AS entity_status, "
            "(s.status='active' AND NOT EXISTS ("
            "  SELECT 1 FROM daily_core_memory_t3_links l "
            "  JOIN daily_core_memories cm ON cm.id = l.core_memory_id "
            "  WHERE l.t3_id = s.id AND cm.status='active' AND cm.residency_state='resident'"
            ")) AS entity_active "
            "FROM daily_self_awareness s "
            "JOIN daily_self_awareness_revisions r ON r.id = s.current_revision_id "
            "WHERE s.id=?",
            (entity_id,),
        ).fetchone()
    else:
        return None
    if row is None:
        return None
    snapshot = dict(row)
    snapshot["revision_id"] = str(snapshot["revision_id"])
    return snapshot


def _read_body(settings: Settings, relative_path: str) -> str | None:
    """读权威正文：相对路径按 memories 根解析，绝对路径直接读。

    防穿越交给 resolve_within；读取失败返回 None（任务重试）。
    """
    root = Path(settings.db_path.parent) / "memories"
    path = Path(relative_path)
    try:
        if path.is_absolute():
            if not path.is_file():
                return None
            return path.read_text(encoding="utf-8")
        return resolve_within(root, relative_path).read_text(encoding="utf-8")
    except (OSError, PathSecurityError, UnicodeDecodeError):
        return None


def _compute_vectors(settings: Settings, passages: list[dict[str, Any]]) -> dict[int, list[float]]:
    """对段落请求 embedding，内容寻址复用旧向量。

    同一模型下正文片段一字未改（``passage_sha256`` 相同）就不重算——
    来源换版但段落未变的场景（摘要增量更新最典型）整版免嵌。复用查询
    失败不阻断索引，退回全量重嵌。瞬时失败向上抛（调用方转 retry）；
    档案缺失抛 :class:`EmbeddingProfileMissing`（调用方跳过向量）。"""
    from ..model_profiles import get_chat_profile

    try:
        profile = get_chat_profile(settings, "embedding")
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingProfileMissing(f"embedding 档案不可用：{exc}") from exc
    if not profile.get("model"):
        raise EmbeddingProfileMissing("embedding 档案缺少模型名")
    texts = [str(p["content"]) for p in passages]
    model = str(profile["model"])
    shas = {
        index + 1: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for index, text in enumerate(texts)
    }
    reused = _reuse_vectors(settings, model, set(shas.values()))
    vectors: dict[int, list[float]] = {}
    pending = [i for i in range(1, len(texts) + 1) if shas[i] not in reused]
    for offset in range(0, len(pending), EMBED_BATCH):
        batch = [texts[i - 1] for i in pending[offset:offset + EMBED_BATCH]]
        rows = _request_embeddings(profile, batch)
        for index, vector in enumerate(rows):
            vectors[pending[offset + index]] = vector
    for i, sha in shas.items():
        if sha in reused:
            vectors[i] = reused[sha]
    return vectors


def _compute_cue_vectors(settings: Settings, cues: list[str]) -> list[list[float]]:
    """线索向量：短线索不参与内容寻址复用（文本短、变化快，复用收益低）。

    与段落向量同一档案、同一批大小；失败语义也一致（瞬时失败向上抛，
    档案缺失抛 :class:`EmbeddingProfileMissing`）。"""
    from ..model_profiles import get_chat_profile

    try:
        profile = get_chat_profile(settings, "embedding")
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingProfileMissing(f"embedding 档案不可用：{exc}") from exc
    if not profile.get("model"):
        raise EmbeddingProfileMissing("embedding 档案缺少模型名")
    vectors: list[list[float]] = []
    for offset in range(0, len(cues), EMBED_BATCH):
        vectors.extend(_request_embeddings(profile, cues[offset:offset + EMBED_BATCH]))
    if len(vectors) != len(cues):
        raise RuntimeError("线索向量数量与线索条数不一致")
    return vectors


def _reuse_vectors(
    settings: Settings, model: str, passage_shas: set[str],
) -> dict[str, list[float]]:
    """按 ``(model, passage_sha256)`` 查旧向量直接拷贝。

    键里含模型：换模型不会误用旧代次向量；文本相同跨 revision/跨人格
    复用是安全的——同模型同文本的 embedding 只依赖这两个因素。"""
    if not passage_shas:
        return {}
    shas = list(passage_shas)
    result: dict[str, list[float]] = {}
    conn = connect(settings.db_path)
    try:
        for offset in range(0, len(shas), 200):
            chunk = shas[offset:offset + 200]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                "SELECT passage_sha256, vector_json FROM daily_recall_passage_embeddings "
                f"WHERE model=? AND recipe_version=? AND passage_sha256 IN ({placeholders})",
                [model, EMBED_RECIPE_VERSION, *chunk],
            ).fetchall()
            for row in rows:
                sha = str(row["passage_sha256"])
                if sha in result:
                    continue
                try:
                    vector = [float(v) for v in json.loads(row["vector_json"])]
                except (ValueError, TypeError):
                    continue
                if vector:
                    result[sha] = vector
    except sqlite3.Error:
        # 复用是优化不是依赖：查询失败就全量重嵌。
        return {}
    finally:
        conn.close()
    return result


def _finish(settings: Settings, job_id: str, token: str, status: str, error: str,
            *, drop_revision: str | None = None) -> str:
    """终态收尾（succeeded 之外的两种）：条件 UPDATE，命中不了即 lost。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            updated = conn.execute(
                "UPDATE daily_recall_index_jobs SET status=?, last_error=?, "
                "finished_at=?, updated_at=?, lease_token=NULL, lease_until=NULL "
                "WHERE id=? AND status='running' AND lease_token=? AND lease_until>?",
                (status, error, utcnow_iso(), utcnow_iso(), job_id, token, utcnow_iso()),
            ).rowcount
            if not updated:
                return "lost"
            if drop_revision is not None:
                conn.execute("DELETE FROM daily_recall_fts WHERE revision_id=?", (drop_revision,))
            return status
    finally:
        conn.close()


def _defer(settings: Settings, job_id: str, token: str, attempts: int, exc: Exception) -> str:
    """瞬时失败：退避重试；尝试额度耗尽转 failed（不再自动重试）。"""
    status = "retry" if attempts < MAX_ATTEMPTS else "failed"
    delay = min(RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0)), RETRY_MAX_SECONDS)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            updated = conn.execute(
                "UPDATE daily_recall_index_jobs SET status=?, last_error=?, "
                "next_retry_at=datetime('now', ?), "
                "finished_at=CASE WHEN ?='failed' THEN ? ELSE finished_at END, "
                "updated_at=?, lease_token=NULL, lease_until=NULL "
                "WHERE id=? AND status='running' AND lease_token=? AND lease_until>?",
                (status, f"{type(exc).__name__}: {exc}"[:500],
                 f"+{delay} seconds", status, utcnow_iso(), utcnow_iso(), job_id, token, utcnow_iso()),
            ).rowcount
            if not updated:
                return "lost"
            return status
    finally:
        conn.close()


def _requeue_model_changed(settings: Settings, job: dict[str, Any], current_model: str) -> str:
    """执行时发现 embedding 模型已切换：作废本任务，按当前模型重新入队。

    新指纹（同实体/版本/正文哈希 + 新模型）不会与旧任务冲突；旧任务标记
    superseded 留痕。返回与 run_job 相同的结果分类。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            updated = conn.execute(
                "UPDATE daily_recall_index_jobs SET status='superseded', "
                "last_error='embedding_model_changed', finished_at=?, updated_at=?, "
                "lease_token=NULL, lease_until=NULL "
                "WHERE id=? AND status='running' AND lease_token=? AND lease_until>?",
                (utcnow_iso(), utcnow_iso(), str(job["id"]), str(job["_token"]), utcnow_iso()),
            ).rowcount
            if not updated:
                return "lost"
            enqueue(conn, settings, persona_id=str(job["persona_id"]),
                    source_kind=str(job["source_kind"]), entity_id=str(job["entity_id"]),
                    revision_id=str(job["target_revision_id"]),
                    body_sha256=str(job["body_sha256"]),
                    embedding_model=current_model)
        return "superseded"
    finally:
        conn.close()


def backfill_missing_self_awareness(settings: Settings, *, limit: int = 200) -> int:
    """为升级前存量活跃 T3（且未升格常驻 T4、尚无 active 段落或 pending 任务）补建召回索引任务。"""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT s.id, s.persona_id FROM daily_self_awareness s "
            "WHERE s.status='active' AND s.current_revision_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM meta WHERE key='persona_paused:' || s.persona_id) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM daily_core_memory_t3_links l "
            "  JOIN daily_core_memories cm ON cm.id = l.core_memory_id "
            "  WHERE l.t3_id = s.id AND cm.status='active' AND cm.residency_state='resident'"
            ") AND NOT EXISTS ("
            "  SELECT 1 FROM daily_recall_passages p "
            "  WHERE p.source_kind='self_awareness' AND p.entity_id=s.id "
            "    AND p.revision_id=s.current_revision_id AND p.state='active'"
            ") AND NOT EXISTS ("
            "  SELECT 1 FROM daily_recall_index_jobs j "
            "  WHERE j.source_kind='self_awareness' AND j.entity_id=s.id "
            "    AND j.target_revision_id=s.current_revision_id AND j.status IN ('pending','running','retry')"
            ") LIMIT ?",
            (limit,),
        ).fetchall()
        if not rows:
            return 0
        count = 0
        with tx(conn):
            for r in rows:
                if not activity_gate.enabled(conn, r["persona_id"]):
                    continue
                if enqueue_for_self_awareness(conn, settings, str(r["id"])):
                    count += 1
        return count
    finally:
        conn.close()


def requeue_stale_models(settings: Settings) -> dict[str, int]:
    """对账入口：缺当前模型向量的实体按当前模型重新入队。

    覆盖「换 embedding 模型后旧代次向量整体失效、而保存挂点不会再触发」
    的空窗。只对「权威指针仍指向该版本且哈希一致」的实体重建；其余等下次
    保存自然登记。配置了 embedding 档案才有意义。worker 周期调用。
    """
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _retire_legacy_jobs_tx(conn, utcnow_iso())
    finally:
        conn.close()
    # 补齐存量尚未建索引的活跃 T3 自我认知（升级前已有 T3 也能自动入队）
    backfilled_t3 = backfill_missing_self_awareness(settings)
    current_model = _embedding_model_id(settings)
    if not current_model:
        return {"requeued": 0, "backfilled_t3": backfilled_t3}
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT persona_id, source_kind, entity_id, revision_id, body_sha256 "
            "FROM daily_recall_passages WHERE state='active' "
            "AND source_kind IN ('atomic_memory','topic_digest','self_awareness')"
        ).fetchall()
        requeued = 0
        for row in rows:
            has_current = conn.execute(
                "SELECT 1 FROM daily_recall_passages p "
                "JOIN daily_recall_passage_embeddings e ON e.passage_id=p.id "
                "WHERE p.source_kind=? AND p.entity_id=? AND p.revision_id=? "
                "AND p.body_sha256=? AND e.model=? AND e.recipe_version=? LIMIT 1",
                (row["source_kind"], row["entity_id"], row["revision_id"],
                 row["body_sha256"], current_model, EMBED_RECIPE_VERSION),
            ).fetchone()
            if has_current is not None:
                continue
            src = _authoritative_snapshot_tx(
                conn, str(row["source_kind"]), str(row["entity_id"]))
            if src is None or str(src["revision_id"]) != str(row["revision_id"]) \
                    or str(src["sha256"]) != str(row["body_sha256"]):
                continue
            with tx(conn):
                if not activity_gate.enabled(conn, row["persona_id"]):
                    continue
                existing = conn.execute(
                    "SELECT id, status FROM daily_recall_index_jobs "
                    "WHERE source_kind=? AND entity_id=? AND target_revision_id=? "
                    "AND body_sha256=? AND parser_version=? AND embedding_model=?",
                    (str(row["source_kind"]), str(row["entity_id"]),
                     str(row["revision_id"]), str(row["body_sha256"]),
                     PARSER_VERSION, current_model),
                ).fetchone()
                if existing is None:
                    enqueue(conn, settings, persona_id=str(row["persona_id"]),
                            source_kind=str(row["source_kind"]),
                            entity_id=str(row["entity_id"]),
                            revision_id=str(row["revision_id"]),
                            body_sha256=str(row["body_sha256"]),
                            embedding_model=current_model)
                elif str(existing["status"]) not in {"pending", "running"}:
                    # 同指纹任务已收尾（succeeded/superseded/failed/retry）但向量
                    # 缺失：enqueue 的幂等会直接跳过，必须显式拉回 pending。
                    conn.execute(
                        "UPDATE daily_recall_index_jobs SET status='pending', "
                        "next_retry_at=NULL, lease_token=NULL, lease_until=NULL, "
                        "finished_at=NULL, last_error='', updated_at=? WHERE id=?",
                        (utcnow_iso(), str(existing["id"])),
                    )
            requeued += 1
        return {"requeued": requeued, "backfilled_t3": backfilled_t3}
    finally:
        conn.close()


class IndexLoop:
    """周期构建段落索引。独立线程：embedding 是网络调用，不与其他循环混跑。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.recall_index_interval_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, int] | None = None
        self._rounds = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="recall-index", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_summary = run_index_round(self.settings)
                if self.last_summary.get("claimed"):
                    log.info("召回索引轮次：%s", self.last_summary)
            except Exception:  # noqa: BLE001
                log.exception("召回索引轮次失败")
            # 每 20 轮对账一次：换 embedding 模型后重建缺失向量（低频）。
            self._rounds += 1
            if self._rounds % 20 == 0:
                try:
                    requeued = requeue_stale_models(self.settings)
                    if requeued.get("requeued"):
                        log.info("召回索引模型对账：%s", requeued)
                except Exception:  # noqa: BLE001
                    log.exception("召回索引模型对账失败")
