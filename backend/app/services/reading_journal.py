"""列车读书室第三期：个人/人格阅读手记（主聊天模型生成）、重读轮次与岁月批注。

严格约束：
- 人格阅读手记由该人格绑定主聊天模型生成（assistant_primary/assistant_secondary），不使用 reading_processing；
- 手记写入 reading_journals，绝不写入 daily_memories / daily_worldbook / daily_user_profile / daily_core_memories；
- 开启重读保留全部往轮记录，岁月批注默认收起往轮事后评论防止剧透。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any, Callable

from . import daily_persona_activity as activity_gate
from .. import model_profiles
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_model_io, daily_personas
from .reading_door import capture_write_guard, verify_write_guard
from .reading_derived_guard import build_derived_sources, compute_materials_fingerprint, is_derived_readable_for_persona, verify_materials_unchanged
from .reading_filter import ReadableMaterialFilter
from .reading_organizer import record_engagement
from .reading_permissions import ReaderIdentity, assert_space_access, list_opened_chapters_conn


def _decode_round(row: sqlite3.Row | dict[str, Any], *, sanitize_for_persona: bool = False) -> dict[str, Any]:
    d = dict(row)
    snap = json.loads(d.pop("snapshot_json", "{}") or "{}")
    if sanitize_for_persona and isinstance(snap, dict):
        for p in snap.get("progress") or []:
            if isinstance(p, dict):
                p["quote_preview"] = ""
                p["prefix_context"] = ""
                p["suffix_context"] = ""
    d["snapshot"] = snap
    return d


def _decode_journal(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["is_generated"] = bool(d.get("is_generated"))
    if "sources_json" in d:
        d["sources"] = json.loads(d.pop("sources_json") or "[]")
    return d


def ensure_initial_round_tx(conn: sqlite3.Connection, space: dict[str, Any]) -> None:
    cur_round = int(space.get("current_round") or 1)
    ver_id = str(space.get("current_version_id") or "")
    if not ver_id:
        return
    exists = conn.execute(
        "SELECT 1 FROM reading_rounds WHERE space_id = ? AND round_number = ?",
        (space["space_id"], cur_round),
    ).fetchone()
    if exists:
        return
    now = utcnow_iso()
    conn.execute(
        """
        INSERT INTO reading_rounds
            (id, space_id, book_id, version_id, round_number, status, snapshot_json, started_at, completed_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'active', '{}', ?, NULL, ?, ?)
        """,
        (new_id("rrnd"), space["space_id"], space["book_id"], ver_id, cur_round, now, now, now),
    )


def list_rounds(settings: Settings, space_id: str, reader: ReaderIdentity) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ensure_initial_round_tx(conn, space)
        rows = conn.execute(
            "SELECT * FROM reading_rounds WHERE space_id = ? ORDER BY round_number DESC",
            (space_id,),
        ).fetchall()
    return [_decode_round(r, sanitize_for_persona=(reader.kind == "persona")) for r in rows]


def start_reread_round(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """开启新一轮重读：快照旧轮次进度、递增 current_round/perm_version 并重置当前游标，完整保留往轮记录。"""
    if reader.kind != "user":
        raise Forbidden("只有用户可以开启新一轮重读")
    if not confirm:
        raise InvalidRequest("开启重读将重置当前轮阅读游标并保留往轮记录，请传 confirm=true 确认")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        ensure_initial_round_tx(conn, space)
        old_round = int(space["current_round"])
        new_round = old_round + 1
        prog_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT reader_kind, reader_id, chapter_index, para_index, char_offset, "
                "furthest_chapter_index, furthest_para_index, furthest_char_offset, progress_ratio "
                "FROM reading_progress WHERE space_id = ?",
                (space_id,),
            ).fetchall()
        ]
        bm_rows = [
            dict(r) for r in conn.execute(
                "SELECT id, kind, chapter_index, para_index, char_offset, status, message "
                "FROM reading_bookmarks WHERE space_id = ? AND round_number = ?",
                (space_id, old_round),
            ).fetchall()
        ]
        conn.execute(
            "UPDATE reading_bookmarks SET status = 'cancelled', updated_at = ? "
            "WHERE space_id = ? AND round_number = ? AND status IN ('active', 'partner_arrived', 'both_arrived')",
            (now, space_id, old_round),
        )
        snap = {"completed_round": old_round, "completed_at": now, "progress": prog_rows, "bookmarks": bm_rows}
        conn.execute(
            """
            UPDATE reading_rounds
            SET status = 'completed', snapshot_json = ?, completed_at = ?, updated_at = ?
            WHERE space_id = ? AND round_number = ?
            """,
            (json.dumps(snap, ensure_ascii=False), now, now, space_id, old_round),
        )
        conn.execute(
            "UPDATE reading_spaces SET current_round = ?, perm_version = perm_version + 1, updated_at = ? WHERE id = ?",
            (new_round, now, space_id),
        )
        new_rid = new_id("rrnd")
        conn.execute(
            """
            INSERT INTO reading_rounds
                (id, space_id, book_id, version_id, round_number, status, snapshot_json, started_at, completed_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', '{}', ?, NULL, ?, ?)
            """,
            (new_rid, space_id, space["book_id"], ver_id, new_round, now, now, now),
        )
        conn.execute(
            """
            UPDATE reading_progress
            SET chapter_index = 0, para_index = 0, char_offset = 0,
                quote_preview = '', prefix_context = '', suffix_context = '',
                furthest_chapter_index = 0, furthest_para_index = 0, furthest_char_offset = 0,
                read_ranges_json = '[]', read_spans_json = '[]', progress_ratio = 0.0,
                revision = revision + 1, updated_at = ?
            WHERE space_id = ?
            """,
            (now, space_id),
        )
        round_row = conn.execute("SELECT * FROM reading_rounds WHERE id = ?", (new_rid,)).fetchone()
        return {"round": _decode_round(round_row), "previous_round": old_round, "current_round": new_round}


def _check_journal_visibility(j: dict[str, Any], reader: ReaderIdentity) -> bool:
    if j.get("deleted_at") is not None:
        return False
    vis = str(j.get("visibility") or "space")
    if vis == "space":
        return True
    return str(j.get("author_kind")) == reader.kind and str(j.get("author_id")) == reader.reader_id


def _resolve_persona_journal_access(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str,
    ver_id: str,
    raw_vis: Any,
    ch_idx: Any,
    p_idx: Any,
    c_off: int,
) -> tuple[str, int | None, tuple[int, int] | None]:
    """统一核验人格手记锚点与可见性；超前内容或超前模式下无锚点手记默认私存，严禁伪装为共享。"""
    resolved_ch: int | None = None
    ch_span: tuple[int, int] | None = None
    if p_idx is not None:
        prow = conn.execute(
            "SELECT chapter_index FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (ver_id, int(p_idx)),
        ).fetchone()
        if prow is None:
            raise NotFound("目标段落不存在")
        actual_ch = int(prow["chapter_index"])
        if ch_idx is not None and int(ch_idx) != actual_ch:
            raise InvalidRequest("手记章节与段落不匹配")
        resolved_ch = actual_ch
    elif ch_idx is not None:
        crow = conn.execute(
            "SELECT paragraph_start, paragraph_count FROM reading_chapters WHERE version_id = ? AND chapter_index = ?",
            (ver_id, int(ch_idx)),
        ).fetchone()
        if crow is None:
            raise NotFound("目标章节不存在")
        resolved_ch = int(ch_idx)
        p_start = int(crow["paragraph_start"])
        p_cnt = int(crow["paragraph_count"])
        ch_span = (p_start, p_start + max(0, p_cnt - 1))

    share_flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id, for_user_sharing=True)
    personal_flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id, for_user_sharing=False)

    def _allowed(flt: ReadableMaterialFilter) -> bool:
        if p_idx is not None:
            return flt.is_pos_readable(int(p_idx), c_off, inclusive_end=True)
        if resolved_ch is not None:
            if not flt.is_chapter_opened(resolved_ch):
                return False
            if flt.cap_pos is not None and ch_span is not None and ch_span[0] > flt.cap_pos[0]:
                return False
            return True
        # 无锚点手记在超前模式下无法证明未混入超前剧情，禁止作为共享手记
        return flt is personal_flt or not personal_flt.unrestricted

    explicit = str(raw_vis).strip() if raw_vis is not None else ""
    if not explicit:
        if _allowed(share_flt):
            vis = "space"
        elif personal_flt.unrestricted and _allowed(personal_flt):
            vis = "private"
        else:
            raise Forbidden("手记锚点超出当前允许阅读范围")
    else:
        if explicit not in ("private", "space"):
            raise InvalidRequest("可见范围仅支持 private 或 space")
        if explicit == "space" and not _allowed(share_flt):
            raise Forbidden("共享手记只能锚定在对方已开放的章节内；超前内容请存为私密手记")
        if explicit == "private" and not _allowed(personal_flt):
            raise Forbidden("手记锚点超出当前允许阅读范围")
        vis = explicit

    cap = share_flt.cap_pos if vis == "space" else personal_flt.cap_pos
    return vis, resolved_ch, cap


def create_journal(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    payload: dict[str, Any],
) -> dict[str, Any]:
    body = str(payload.get("body") or "").strip()[:6000]
    if not body:
        raise InvalidRequest("手记正文不能为空")
    title = str(payload.get("title") or "").strip()[:160]
    raw_vis = payload.get("visibility")
    ch_idx = payload.get("anchor_chapter_index")
    p_idx = payload.get("anchor_para_index")
    c_off = max(0, int(payload.get("anchor_char_offset") or 0))
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        covered_end_p, covered_end_c = None, None
        resolved_ch = int(ch_idx) if ch_idx is not None else None
        if reader.kind == "persona":
            visibility, resolved_ch, cap = _resolve_persona_journal_access(
                conn, space_id, reader.reader_id, ver_id, raw_vis, ch_idx, p_idx, c_off,
            )
            if cap is not None:
                covered_end_p, covered_end_c = cap
        else:
            visibility = str(raw_vis).strip() if raw_vis is not None and str(raw_vis).strip() else "space"
            if visibility not in ("private", "space"):
                raise InvalidRequest("可见范围仅支持 private 或 space")
            if p_idx is not None:
                covered_end_p, covered_end_c = int(p_idx), c_off
        if p_idx is not None:
            sources_obj: list[dict[str, Any]] = [{
                "kind": "span",
                "chapter_index": resolved_ch,
                "start_para": int(p_idx),
                "start_char": c_off,
                "end_para": int(p_idx),
                "end_char": c_off,
            }]
        elif resolved_ch is not None:
            sources_obj = [{"kind": "chapter", "chapter_index": resolved_ch}]
        else:
            sources_obj = []
        jid = new_id("rjnl")
        conn.execute(
            """
            INSERT INTO reading_journals
                (id, space_id, book_id, version_id, round_number, author_kind, author_id,
                 visibility, title, body, anchor_chapter_index, anchor_para_index, anchor_char_offset,
                 covered_end_para, covered_end_char, sources_json, model_role, model_name, is_generated,
                 deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 0, NULL, ?, ?)
            """,
            (
                jid, space_id, space["book_id"], ver_id, int(space["current_round"]),
                reader.kind, reader.reader_id, visibility, title, body,
                resolved_ch,
                int(p_idx) if p_idx is not None else None,
                c_off, covered_end_p, covered_end_c,
                json.dumps(sources_obj, ensure_ascii=False),
                now, now,
            ),
        )
        return _decode_journal(conn.execute("SELECT * FROM reading_journals WHERE id = ?", (jid,)).fetchone())


def _build_persona_journal_messages(
    p_label: str,
    p_desc: str,
    title: str,
    round_number: int,
    excerpt: str,
    highlights: list[dict[str, Any]],
    prior: list[dict[str, Any]],
    prompt_hint: str,
) -> list[dict[str, Any]]:
    hl_txt = "\n".join(f"- {h['quote_text'][:100]}" for h in highlights[-10:])
    prior_txt = "\n".join(f"[第{j['round_number']}轮] {j['title']}：{j['body'][:120]}" for j in prior)
    return [
        {
            "role": "system",
            "content": f"你是共读伙伴「{p_label}」。人设：{p_desc}\n请仅基于给定的已读原文与可见划线，用第一人称写一篇简短真诚的个人阅读手记。严禁提及或猜测未提供内容。",
        },
        {
            "role": "user",
            "content": f"书名：{title}（第 {round_number} 轮）\n可见片段：\n{excerpt}\n"
            + (f"可见划线：\n{hl_txt}\n" if hl_txt else "")
            + (f"过往手记：\n{prior_txt}\n" if prior_txt else "")
            + (f"主题提示：{prompt_hint[:200]}" if prompt_hint else "写下此刻最真实的感受与疑问。"),
        },
    ]


@activity_gate.guarded("reading", "space_id")
def generate_persona_journal(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    title: str = "",
    visibility: str = "space",
    prompt_hint: str = "",
    include_prior_rounds: bool = False,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """用人格自身绑定的主聊天模型生成个人阅读手记（绝不使用 reading_processing）。"""
    if reader.kind != "user":
        raise Forbidden("请通过用户操作或工具触发人格手记生成")
    if visibility not in ("private", "space"):
        raise InvalidRequest("可见范围仅支持 private 或 space")
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        persona_id = str(space.get("persona_id") or "")
        if space.get("space_kind") != "coread" or not persona_id:
            raise InvalidRequest("仅共读空间可生成人格阅读手记")
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        persona = conn.execute(
            "SELECT label, ai_persona FROM daily_personas WHERE id = ?", (persona_id,)
        ).fetchone()
        p_label = str(persona["label"]) if persona else "共读伙伴"
        p_desc = str(persona["ai_persona"] or "")[:600] if persona else ""
        mat = ReadableMaterialFilter.load_summary_materials(conn, space_id, persona_id, for_user_sharing=(visibility == "space"))
        flt: ReadableMaterialFilter = mat["filter"]
        role = daily_personas.get_persona_chat_model_role_conn(conn, persona_id)
        guard = capture_write_guard(
            conn, space_id, persona_id,
            boundary=flt,
        )
        prior_sql = (
            "SELECT * FROM reading_journals WHERE space_id = ? AND version_id = ? "
            "AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL"
        )
        prior_params: list[Any] = [space_id, ver_id, persona_id]
        if visibility == "space":
            prior_sql += " AND visibility = 'space'"
        if not include_prior_rounds:
            prior_sql += " AND round_number = ?"
            prior_params.append(int(mat["round_number"]))
        prior_sql += " ORDER BY created_at DESC LIMIT 10"
        prior = [
            dict(r) for r in conn.execute(prior_sql, prior_params).fetchall()
            if is_derived_readable_for_persona(conn, flt, dict(r), kind="journal", allow_prior_round=include_prior_rounds)
        ][:3]
        used_paras = mat["paragraphs"][-12:]
        used_hls = mat["highlights"][-10:]
        expected_fp = compute_materials_fingerprint(paragraphs=mat['paragraphs'], highlights=mat['highlights'], annotations=mat['annotations'])
    excerpt = "\n".join(str(p.get("text") or "") for p in used_paras)[:4000]
    if not excerpt:
        raise InvalidRequest("当前共读范围内尚无已读正文，无法生成手记")
    messages = _build_persona_journal_messages(
        p_label, p_desc, str(space['title']), int(mat['round_number']), excerpt, used_hls, prior, prompt_hint,
    )
    if model_fn is None:
        profile = model_profiles.get_chat_profile(settings, role)
        if not profile:
            raise InvalidRequest(f"尚未配置人格聊天模型 {role}")
        resp = daily_model_io._request_model(profile, messages)
        model_name = str(resp.get("model") or profile.get("model") or "")
    else:
        resp = model_fn({"_role": role}, messages)
        model_name = str((resp or {}).get("model") or "mock-persona-main")
    body = str((resp or {}).get("content") or "").strip()[:6000]
    if not body:
        raise InvalidRequest("人格暂时没有写出阅读手记")

    last_p = mat["paragraphs"][-1]
    end_p = int(last_p["para_index"])
    end_c = int(last_p.get("slice_end_cp", last_p.get("char_count", 0)))
    end_ch = int(last_p["chapter_index"])
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        verify_write_guard(conn, guard)
        verify_materials_unchanged(conn, space_id, persona_id, expected_fp, for_user_sharing=(visibility == "space"))
        j_sources = build_derived_sources(paragraphs=used_paras, highlights=used_hls, journals=prior)
        jid = new_id("rjnl")
        conn.execute(
            """
            INSERT INTO reading_journals
                (id, space_id, book_id, version_id, round_number, author_kind, author_id,
                 visibility, title, body, anchor_chapter_index, anchor_para_index, anchor_char_offset,
                 covered_end_para, covered_end_char, sources_json, model_role, model_name, is_generated,
                 deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'persona', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
            """,
            (
                jid, space_id, space["book_id"], ver_id, int(mat["round_number"]), persona_id,
                visibility, (title.strip() or f"第 {end_ch + 1} 章手记")[:160], body,
                end_ch, end_p, end_c, end_p, end_c, json.dumps(j_sources, ensure_ascii=False), role, model_name, now, now,
            ),
        )
        record_engagement(
            conn, space_id=space_id, book_id=str(space["book_id"]), version_id=ver_id,
            round_number=int(mat["round_number"]), actor_kind="persona", actor_id=persona_id,
            engagement_kind="organized", target_kind="journal", target_id=jid,
            chapter_index=end_ch, detail={"model_role": role, "model": model_name},
        )
        return _decode_journal(conn.execute("SELECT * FROM reading_journals WHERE id = ?", (jid,)).fetchone())


def list_journals(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    round_number: int | None = None,
    include_prior_rounds: bool = False,
) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        sql = "SELECT * FROM reading_journals WHERE space_id = ? AND deleted_at IS NULL"
        params: list[Any] = [space_id]
        if reader.kind == "persona" and not include_prior_rounds:
            sql += " AND round_number = ? AND version_id = ?"
            params.extend([int(space["current_round"]), str(space.get("current_version_id") or "")])
        elif round_number is not None:
            sql += " AND round_number = ?"
            params.append(int(round_number))
        sql += " ORDER BY round_number DESC, created_at DESC"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
        cur_ver = str(space.get("current_version_id") or "")
        cur_round = int(space["current_round"])
        opened = set(list_opened_chapters_conn(conn, space_id, cur_ver, cur_round)) if (reader.kind == "user" and space.get("space_kind") == "coread") else None
        out: list[dict[str, Any]] = []
        for r in rows:
            if not _check_journal_visibility(r, reader):
                continue
            if flt is not None and not is_derived_readable_for_persona(conn, flt, r, kind="journal", allow_prior_round=include_prior_rounds):
                continue
            if (
                opened is not None
                and str(r.get("author_kind")) == "persona"
                and str(r.get("version_id") or "") == cur_ver
                and int(r.get("round_number") or 0) == cur_round
            ):
                ach = r.get("anchor_chapter_index")
                # P4A-05: 已在写入时决定可见性，历史上已分享的无章节手记不因切换模式重新隐藏
                if ach is not None and int(ach) not in opened:
                    continue
            out.append(_decode_journal(r))
        return out


def update_journal(settings: Settings, journal_id: str, reader: ReaderIdentity, payload: dict[str, Any]) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_journals WHERE id = ? AND deleted_at IS NULL", (journal_id,)).fetchone()
        if row is None:
            raise NotFound("阅读手记不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        if reader.kind != "user" and (str(row["author_kind"]) != reader.kind or str(row["author_id"]) != reader.reader_id):
            raise Forbidden("只能编辑自己的阅读手记")
        title = str(payload.get("title", row["title"])).strip()[:160]
        body = str(payload.get("body", row["body"])).strip()[:6000]
        if not body:
            raise InvalidRequest("手记正文不能为空")
        vis = str(payload.get("visibility", row["visibility"]))
        if vis not in ("private", "space"):
            raise InvalidRequest("可见范围不合法")
        if reader.kind == "persona" and vis == "space":
            _resolve_persona_journal_access(
                conn, str(row["space_id"]), reader.reader_id, str(row["version_id"] or ""),
                "space", row["anchor_chapter_index"], row["anchor_para_index"], int(row["anchor_char_offset"] or 0),
            )
        conn.execute("UPDATE reading_journals SET title=?, body=?, visibility=?, updated_at=? WHERE id=?", (title, body, vis, utcnow_iso(), journal_id))
        return _decode_journal(conn.execute("SELECT * FROM reading_journals WHERE id = ?", (journal_id,)).fetchone())


def delete_journal(settings: Settings, journal_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_journals WHERE id = ? AND deleted_at IS NULL", (journal_id,)).fetchone()
        if row is None:
            raise NotFound("阅读手记不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        if reader.kind != "user" and (str(row["author_kind"]) != reader.kind or str(row["author_id"]) != reader.reader_id):
            raise Forbidden("只能删除自己的阅读手记")
        conn.execute("UPDATE reading_journals SET deleted_at=?, updated_at=? WHERE id=?", (now, now, journal_id))
        return {"deleted": True, "id": journal_id}


def get_aged_annotations(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    reveal_prior_spoilers: bool = False,
) -> list[dict[str, Any]]:
    """岁月批注：返回往轮划线与讨论串；默认收起往轮事后评论防止剧透，展开时标注轮次与时间。"""
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        cur_round = int(space["current_round"])
        ver_id = str(space.get("current_version_id") or "")
        hls = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM reading_highlights WHERE space_id = ? AND version_id = ? "
                "AND round_number < ? AND deleted_at IS NULL ORDER BY round_number DESC, start_para_index ASC",
                (space_id, ver_id, cur_round),
            ).fetchall()
        ]
        anns = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM reading_annotations WHERE space_id = ? AND round_number < ? "
                "AND deleted_at IS NULL ORDER BY created_at ASC",
                (space_id, cur_round),
            ).fetchall()
        ]
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None

    anns_by_hl: dict[str, list[dict[str, Any]]] = {}
    for a in anns:
        if a["visibility"] == "private" and (a["author_kind"] != reader.kind or a["author_id"] != reader.reader_id):
            continue
        anns_by_hl.setdefault(str(a["highlight_id"]), []).append(a)

    items: list[dict[str, Any]] = []
    for h in hls:
        if h["visibility"] == "private" and (h["author_kind"] != reader.kind or h["author_id"] != reader.reader_id):
            continue
        if flt is not None and not flt.is_span_fully_readable(
            int(h["start_para_index"]), int(h["start_char_offset"]), int(h["end_para_index"]), int(h["end_char_offset"])
        ):
            continue
        h_anns = anns_by_hl.get(str(h["id"]), [])
        if reveal_prior_spoilers:
            shown_anns = [
                {"id": a["id"], "author_kind": a["author_kind"], "body": a["body"], "round_number": a["round_number"], "created_at": a["created_at"]}
                for a in h_anns
            ]
            note_text = str(h.get("note_text") or "")
            quote_text = str(h.get("quote_text") or "")
            hidden = False
        else:
            shown_anns = [
                {"id": a["id"], "author_kind": a["author_kind"], "body": "（往轮批注已默认收起，防剧透）", "round_number": a["round_number"], "created_at": a["created_at"]}
                for a in h_anns
            ]
            note_text = "（往轮笔记已默认收起）" if h.get("note_text") else ""
            quote_text = "（往轮摘句已收起，点击展开）"
            hidden = True
        items.append({
            "highlight_id": str(h["id"]),
            "round_number": int(h["round_number"]),
            "chapter_index": int(h["chapter_index"]),
            "start_para_index": int(h["start_para_index"]),
            "start_char_offset": int(h["start_char_offset"]),
            "quote_text": quote_text,
            "note_text": note_text,
            "spoiler_hidden": hidden,
            "created_at": str(h["created_at"]),
            "annotations": shown_anns,
        })
    return items
