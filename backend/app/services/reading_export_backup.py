"""列车读书室第四期 D：摘抄/批注/手记/记录导出，以及便携 .zip 备份、冲突预览与恢复校验。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from threading import Lock
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings, effective_reading_dir
from ..db import SCHEMA_VERSION, connect, tx
from ..errors import InvalidRequest
from ..security import resolve_within
from .reading_anchors import extract_quote
from .reading_stats import reading_stats_conn

BACKUP_TABLES: tuple[str, ...] = (
    "reading_books",
    "reading_book_versions",
    "reading_chapters",
    "reading_paragraphs",
    "reading_resources",
    "reading_custom_fonts",
    "reading_spaces",
    "reading_progress",
    "reading_opened_chapters",
    "reading_rounds",
    "reading_highlights",
    "reading_annotations",
    "reading_bookmarks",
    "reading_notifications",
    "reading_chat_links",
    "reading_chapter_summaries",
    "reading_stage_summaries",
    "reading_fact_versions",
    "reading_annotation_digests",
    "reading_journals",
    "reading_processing_records",
    "reading_organize_jobs",
    "reading_preferences",
    "reading_recommendations",
    "reading_bookshop",
    "reading_door_locks",
    "reading_autonomy_policies",
    "reading_autonomy_usage",
    "reading_invitations",
    "reading_invitation_events",
    "reading_activity_sessions",
    "reading_memorial_items",
    "reading_completion_records",
)

_INV_ACTION_LABELS: dict[str, str] = {
    "sent": "发出邀请",
    "accepted": "接受",
    "later": "改天再读",
    "declined": "婉拒",
}


def _fetch_export_rows(conn: sqlite3.Connection, space_id: str | None, persona_id: str | None, include_private: bool) -> dict[str, Any]:
    vis_clause = "(h.visibility = 'space' OR (h.visibility = 'private' AND h.author_kind = 'user'))" if include_private else "h.visibility = 'space'"
    hl_clauses = ["h.deleted_at IS NULL", vis_clause]
    params: list[Any] = []
    if space_id:
        hl_clauses.append("h.space_id = ?")
        params.append(space_id)
    elif persona_id:
        hl_clauses.append("h.space_id IN (SELECT id FROM reading_spaces WHERE persona_id = ?)")
        params.append(persona_id)
    highlights = [
        dict(r) for r in conn.execute(
            f"SELECT h.*, b.title AS book_title FROM reading_highlights h "
            f"JOIN reading_books b ON b.id = h.book_id WHERE {' AND '.join(hl_clauses)} ORDER BY h.created_at ASC",
            params,
        ).fetchall()
    ]
    hl_ids = [str(h["id"]) for h in highlights]
    annotations: list[dict[str, Any]] = []
    if hl_ids:
        marks = ",".join("?" for _ in hl_ids)
        ann_vis = "(visibility = 'space' OR (visibility = 'private' AND author_kind = 'user'))" if include_private else "visibility = 'space'"
        annotations = [
            dict(r) for r in conn.execute(
                f"SELECT * FROM reading_annotations WHERE highlight_id IN ({marks}) AND deleted_at IS NULL AND {ann_vis} ORDER BY created_at ASC",
                hl_ids,
            ).fetchall()
        ]

    j_vis = "(visibility = 'space' OR (visibility = 'private' AND author_kind = 'user'))" if include_private else "visibility = 'space'"
    j_clauses = ["deleted_at IS NULL", j_vis]
    j_params: list[Any] = []
    if space_id:
        j_clauses.append("space_id = ?")
        j_params.append(space_id)
    elif persona_id:
        j_clauses.append("space_id IN (SELECT id FROM reading_spaces WHERE persona_id = ?)")
        j_params.append(persona_id)
    journals = [dict(r) for r in conn.execute(f"SELECT * FROM reading_journals WHERE {' AND '.join(j_clauses)} ORDER BY created_at ASC", j_params).fetchall()]

    inv_clauses = ["1=1"]
    inv_params: list[Any] = []
    if persona_id:
        inv_clauses.append("persona_id = ?")
        inv_params.append(persona_id)
    if space_id:
        inv_clauses.append(
            "(space_id = ? OR (space_id IS NULL AND book_id = (SELECT book_id FROM reading_spaces WHERE id = ?) "
            "AND persona_id = (SELECT persona_id FROM reading_spaces WHERE id = ?)))"
        )
        inv_params.extend([space_id, space_id, space_id])
    invitations = [dict(r) for r in conn.execute(f"SELECT * FROM reading_invitations WHERE {' AND '.join(inv_clauses)} ORDER BY created_at ASC", inv_params).fetchall()]
    inv_ids = [str(i["id"]) for i in invitations]
    inv_events: list[dict[str, Any]] = []
    if inv_ids:
        marks = ",".join("?" for _ in inv_ids)
        inv_events = [dict(r) for r in conn.execute(f"SELECT * FROM reading_invitation_events WHERE invitation_id IN ({marks}) ORDER BY created_at ASC", inv_ids).fetchall()]

    m_clauses = ["1=1"]
    m_params: list[Any] = []
    if space_id:
        m_clauses.append("space_id = ?")
        m_params.append(space_id)
    elif persona_id:
        m_clauses.append("persona_id = ?")
        m_params.append(persona_id)
    memorials = [dict(r) for r in conn.execute(f"SELECT * FROM reading_memorial_items WHERE {' AND '.join(m_clauses)} ORDER BY created_at ASC", m_params).fetchall()]

    return {
        "highlights": highlights,
        "annotations": annotations,
        "journals": journals,
        "invitations": invitations,
        "invitation_events": inv_events,
        "memorial_items": memorials,
    }


def _render_stats_markdown(stats: dict[str, Any]) -> list[str]:
    human = stats.get("human") or {}
    persona = stats.get("persona") or {}
    minutes = round(int(human.get("active_seconds_total") or 0) / 60, 1)
    lines = [
        "## 阅读记录与统计",
        f"- 人类有效阅读：{int(human.get('active_seconds_total') or 0)} 秒（约 {minutes} 分钟），精读章节 {int(human.get('deep_read_chapters') or 0)} 章",
        f"- 人格阅读处理：精读 {int(persona.get('deep_read_chars') or 0)} 字 / {int(persona.get('deep_read_paragraphs') or 0)} 段，略读 {int(persona.get('skimmed_count') or 0)} 次",
    ]
    completed = stats.get("completed_books") or []
    if completed:
        lines.append("### 共同读完书目")
        for b in completed:
            badge = "（第一本共同读完）" if b.get("is_first_joint_book") else ""
            lines.append(f"- 《{b.get('title') or ''}》{badge} · {str(b.get('joint_completed_at') or '')[:10]}")
    cal = stats.get("calendar_days") or []
    if cal:
        lines.append("### 共同阅读日历")
        for d in cal[:30]:
            label = "共同阅读" if d.get("is_joint_day") else ("我阅读" if int(d.get("user_active_seconds") or 0) > 0 else "对方阅读")
            lines.append(f"- {d.get('date')}：{label}")
    return lines


def _render_markdown(payload: dict[str, Any]) -> str:
    anns_by_hl: dict[str, list[dict[str, Any]]] = {}
    for a in payload.get("annotations") or []:
        anns_by_hl.setdefault(str(a.get("highlight_id") or ""), []).append(a)
    evts_by_inv: dict[str, list[dict[str, Any]]] = {}
    for ev in payload.get("invitation_events") or []:
        evts_by_inv.setdefault(str(ev.get("invitation_id") or ""), []).append(ev)

    lines = ["# 列车读书室导出", f"- 导出时间：{payload['exported_at']}", f"- 包含用户私密内容：{'是' if payload['include_private'] else '否'}", ""]
    lines.append(f"## 摘抄与划线（{len(payload['highlights'])}）")
    for h in payload["highlights"]:
        lines.append(f"- 《{h.get('book_title', '')}》：{h.get('quote_text', '')}")
        if h.get("note_text"):
            lines.append(f"  - 批注：{h['note_text']}")
        for a in anns_by_hl.get(str(h.get("id") or ""), []):
            ts = str(a.get("created_at") or "")[:19].replace("T", " ")
            suffix = f"（{ts}）" if ts else ""
            lines.append(f"  - 回复（{a.get('author_kind')}）{suffix}：{a.get('body') or ''}")

    lines.extend(["", f"## 阅读手记（{len(payload['journals'])}）"])
    for j in payload["journals"]:
        lines.append(f"### {j.get('title') or '未命名手记'}")
        lines.append(str(j.get("body") or ""))

    lines.extend(["", f"## 共读邀请往来（{len(payload['invitations'])}）"])
    for inv in payload["invitations"]:
        lines.append(f"- [{inv.get('status')}] {inv.get('sender_kind')} → {inv.get('recipient_kind')}：{inv.get('invitation_text')}")
        for ev in evts_by_inv.get(str(inv.get("id") or ""), []):
            act = _INV_ACTION_LABELS.get(str(ev.get("action") or ""), str(ev.get("action") or ""))
            ts = str(ev.get("created_at") or "")[:19].replace("T", " ")
            note = str(ev.get("note") or "").strip()
            detail = f"：{note}" if note else ""
            suffix = f"（{ts}）" if ts else ""
            lines.append(f"  - [{act}] {ev.get('actor_kind')}{suffix}{detail}")

    lines.extend(["", f"## 纪念页条目（{len(payload['memorial_items'])}）"])
    for m in payload["memorial_items"]:
        lines.append(f"- [{m.get('kind')}] {m.get('title') or ''} {m.get('body')}")

    if payload.get("stats"):
        lines.append("")
        lines.extend(_render_stats_markdown(payload["stats"]))
    return "\n".join(lines) + "\n"


def export_reading_data(
    settings: Settings,
    *,
    space_id: str | None = None,
    persona_id: str | None = None,
    fmt: str = "json",
    include_private: bool = False,
) -> dict[str, Any]:
    if fmt not in {"json", "markdown"}:
        raise InvalidRequest("导出格式仅支持 json / markdown")
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        stats = reading_stats_conn(conn, persona_id=persona_id, space_id=space_id)
        data = _fetch_export_rows(conn, space_id, persona_id, include_private)
    payload = {
        "exported_at": utcnow_iso(),
        "schema_version": SCHEMA_VERSION,
        "include_private": bool(include_private),
        "scope": {"space_id": space_id, "persona_id": persona_id},
        **data,
        "stats": stats,
    }
    if fmt == "markdown":
        return {"format": "markdown", "filename": "aevora-reading-export.md", "content": _render_markdown(payload)}
    return {"format": "json", "filename": "aevora-reading-export.json", "data": payload}


def _collect_backup_files(reading_root: Path) -> list[tuple[str, Path, str]]:
    if not reading_root.exists():
        return []
    out: list[tuple[str, Path, str]] = []
    for p in sorted(reading_root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(reading_root).as_posix()
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            out.append((rel, p, sha))
    return out


# 单进程服务中，导出不能读到恢复尚未提交的资源，失败清理也不能删除另一次恢复的文件。
_bundle_lock = Lock()


def _check_sources(books: list[dict[str, Any]], hashes: dict[str, str]) -> None:
    for book in books:
        rel = book.get("source_file_relpath")
        if not rel or rel not in hashes or hashes[rel] != book.get("source_sha256"):
            raise InvalidRequest(f"原书文件缺失或校验失败：{book.get('title') or '未知书目'}")


def create_reading_backup_bundle(settings: Settings) -> tuple[bytes, dict[str, Any]]:
    with _bundle_lock:
        return _create_bundle(settings)


def _create_bundle(settings: Settings) -> tuple[bytes, dict[str, Any]]:
    reading_root = effective_reading_dir(settings)
    tables_data: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = {}
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")  # 多表共用同一只读快照
        existing_tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for tbl in BACKUP_TABLES:
            if tbl in existing_tables:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {tbl}").fetchall()]
                if tbl == "reading_organize_jobs":
                    for job in rows:
                        job["claimed_by"] = ""
                tables_data[tbl] = rows
                counts[tbl] = len(rows)

    file_entries = _collect_backup_files(reading_root)
    _check_sources(tables_data["reading_books"], {rel: sha for rel, _, sha in file_entries})
    manifest = {
        "format": "aevora-reading-backup-v1",
        "created_at": utcnow_iso(),
        "schema_version": SCHEMA_VERSION,
        "table_counts": counts,
        "files": [{"rel_path": rel, "sha256": sha} for rel, _, sha in file_entries],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("reading_tables.json", json.dumps(tables_data, ensure_ascii=False))
        for rel, path, _ in file_entries:
            zf.write(path, arcname=f"files/{rel}")
    return buf.getvalue(), manifest


def _read_bundle(bundle_bytes: bytes) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], dict[str, bytes]]:
    try:
        with zipfile.ZipFile(io.BytesIO(bundle_bytes), "r") as zf:
            return _decode_bundle(zf)
    except (zipfile.BadZipFile, ValueError, UnicodeError) as exc:
        raise InvalidRequest("备份文件不是有效的 zip 归档") from exc


def _decode_bundle(zf: zipfile.ZipFile) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], dict[str, bytes]]:
    names = set(zf.namelist())
    if "manifest.json" not in names or "reading_tables.json" not in names:
        raise InvalidRequest("备份缺少 manifest.json 或 reading_tables.json")
    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    tables = json.loads(zf.read("reading_tables.json").decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("format") != "aevora-reading-backup-v1":
        raise InvalidRequest("无法识别读书室备份格式")
    if not isinstance(tables, dict) or "reading_books" not in tables or any(
        not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
        for rows in tables.values()
    ):
        raise InvalidRequest("读书室备份表结构不完整")
    if not isinstance(manifest.get("files"), list) or any(not isinstance(f, dict) for f in manifest["files"]):
        raise InvalidRequest("资源清单格式错误")
    hashes: dict[str, str] = {}
    files: dict[str, bytes] = {}
    for fmeta in manifest.get("files", []):
        rel = str(fmeta.get("rel_path") or "")
        expected_sha = str(fmeta.get("sha256") or "")
        arc = f"files/{rel}"
        if arc not in names:
            raise InvalidRequest(f"备份缺少资源文件：{rel}")
        raw = zf.read(arc)
        actual_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha and actual_sha != expected_sha:
            raise InvalidRequest(f"资源文件校验失败：{rel}")
        hashes[rel] = actual_sha
        files[rel] = raw
    _check_sources(tables["reading_books"], hashes)
    return manifest, tables, files


def _collect_needed_personas(tables: dict[str, list[dict[str, Any]]]) -> set[str]:
    needed: set[str] = set()
    for rows in tables.values():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid = row.get("persona_id")
            if pid:
                needed.add(str(pid))
    return needed


def _collect_needed_conversations(tables: dict[str, list[dict[str, Any]]]) -> set[str]:
    needed: set[str] = set()
    for row in tables.get("reading_invitations", []) or []:
        if isinstance(row, dict) and row.get("conversation_id"):
            needed.add(str(row["conversation_id"]))
    return needed


def preview_reading_backup_restore(settings: Settings, bundle_bytes: bytes) -> dict[str, Any]:
    manifest, tables, files = _read_bundle(bundle_bytes)
    with closing(connect(settings.db_path)) as conn:
        existing_books = {str(r[0]) for r in conn.execute("SELECT id FROM reading_books").fetchall()}
        existing_spaces = {str(r[0]) for r in conn.execute("SELECT id FROM reading_spaces").fetchall()}
        existing_personas = {str(r[0]) for r in conn.execute("SELECT id FROM daily_personas").fetchall()}
        existing_conversations = {str(r[0]) for r in conn.execute("SELECT id FROM daily_conversations").fetchall()}
    b_ids = {str(r.get("id")) for r in tables.get("reading_books", []) if r.get("id")}
    s_ids = {str(r.get("id")) for r in tables.get("reading_spaces", []) if r.get("id")}
    needed_personas = _collect_needed_personas(tables)
    needed_convs = _collect_needed_conversations(tables)
    return {
        "valid": True,
        "schema_version": manifest.get("schema_version"),
        "table_counts": manifest.get("table_counts", {}),
        "file_count": len(files),
        "conflicts": {
            "existing_books": sorted(b_ids & existing_books),
            "existing_spaces": sorted(s_ids & existing_spaces),
            "missing_personas": sorted(needed_personas - existing_personas),
            "missing_conversations": sorted(needed_convs - existing_conversations),
        },
        "modified_database": False,
    }


def _verify_restored_anchors(conn: sqlite3.Connection, highlight_ids: list[str]) -> dict[str, Any]:
    if not highlight_ids:
        return {"highlights_total": 0, "highlights_verified": 0, "mismatched_ids": []}
    marks = ",".join("?" for _ in highlight_ids)
    rows = conn.execute(
        f"SELECT id, version_id, start_para_index, start_char_offset, end_para_index, end_char_offset, quote_text "
        f"FROM reading_highlights WHERE deleted_at IS NULL AND id IN ({marks})",
        highlight_ids,
    ).fetchall()
    hl_ok = 0
    mismatched: list[str] = []
    for r in rows:
        paras = [
            dict(p) for p in conn.execute(
                "SELECT para_index, text FROM reading_paragraphs "
                "WHERE version_id = ? AND para_index BETWEEN ? AND ? ORDER BY para_index ASC",
                (r["version_id"], int(r["start_para_index"]), int(r["end_para_index"])),
            ).fetchall()
        ]
        try:
            extracted, _pre, _suf, _sha = extract_quote(
                paras,
                int(r["start_para_index"]),
                int(r["start_char_offset"]),
                int(r["end_para_index"]),
                int(r["end_char_offset"]),
            )
            if extracted == str(r["quote_text"] or ""):
                hl_ok += 1
            else:
                mismatched.append(str(r["id"]))
        except Exception:
            mismatched.append(str(r["id"]))
    return {"highlights_total": len(rows), "highlights_verified": hl_ok, "mismatched_ids": mismatched}


def _unlink_paths(paths: list[Path]) -> None:
    for p in reversed(paths):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _write_backup_files(reading_root: Path, files: dict[str, bytes]) -> list[Path]:
    pending: list[tuple[Path, bytes]] = []
    for rel, raw in files.items():
        dest = resolve_within(reading_root, rel)
        expected_sha = hashlib.sha256(raw).hexdigest()
        if dest.exists():
            actual_sha = hashlib.sha256(dest.read_bytes()).hexdigest()
            if actual_sha != expected_sha:
                raise InvalidRequest(f"目标路径已存在内容不一致的资源文件：{rel}，已保留原文件并中止恢复")
            continue
        pending.append((dest, raw))

    written_paths: list[Path] = []
    try:
        for dest, raw in pending:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=dest.parent,
                    prefix=f".{dest.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tf:
                    tmp_path = Path(tf.name)
                    tf.write(raw)
                    tf.flush()
                    os.fsync(tf.fileno())
                os.replace(tmp_path, dest)
                tmp_path = None
                written_paths.append(dest)
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
    except Exception:
        _unlink_paths(written_paths)
        raise
    return written_paths


def restore_reading_backup_bundle(settings: Settings, bundle_bytes: bytes, *, confirm: bool = False) -> dict[str, Any]:
    if not confirm:
        raise InvalidRequest("恢复备份前必须先预览并显式确认（confirm=true）")
    manifest, tables, files = _read_bundle(bundle_bytes)
    with closing(connect(settings.db_path)) as conn:
        existing_personas = {str(r[0]) for r in conn.execute("SELECT id FROM daily_personas").fetchall()}
    missing_personas = sorted(_collect_needed_personas(tables) - existing_personas)
    if missing_personas:
        raise InvalidRequest(f"目标数据库缺少对应人格：{', '.join(missing_personas)}，已中止恢复以避免数据不完整")

    with _bundle_lock:
        return _restore_bundle(settings, manifest, tables, files)


def _restore_bundle(
    settings: Settings, manifest: dict[str, Any], tables: dict[str, list[dict[str, Any]]], files: dict[str, bytes],
) -> dict[str, Any]:
    reading_root = effective_reading_dir(settings)
    reading_root.mkdir(parents=True, exist_ok=True)
    written_paths = _write_backup_files(reading_root, files)

    inserted: dict[str, int] = {}
    restored_hl_ids: list[str] = []
    detached_chat_invitations = 0
    try:
        with closing(connect(settings.db_path)) as conn, tx(conn):
            existing_tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            existing_conversations = {str(r[0]) for r in conn.execute("SELECT id FROM daily_conversations").fetchall()}
            for tbl in BACKUP_TABLES:
                if tbl not in existing_tables:
                    continue
                rows = tables.get(tbl, [])
                if not rows:
                    continue
                valid_cols = [str(c[1]) for c in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
                cnt = 0
                for row in rows:
                    row_to_insert = dict(row)
                    if tbl == "reading_organize_jobs" and row_to_insert.get("status") == "running":
                        row_to_insert.update(status="failed", claimed_by="", claimed_at=None,
                                             last_error="备份中的整理未完成，确认后可重试")
                    conversation = row_to_insert.get("conversation_id") if tbl == "reading_invitations" else None
                    detach = bool(conversation and conversation not in existing_conversations)
                    if detach:
                        row_to_insert["conversation_id"] = None
                    cols = [c for c in valid_cols if c in row_to_insert]
                    marks = ",".join("?" for _ in cols)
                    cur = conn.execute(
                        f"INSERT OR IGNORE INTO {tbl} ({','.join(cols)}) VALUES ({marks})",
                        [row_to_insert[c] for c in cols],
                    )
                    if cur.rowcount and int(cur.rowcount) > 0:
                        cnt += int(cur.rowcount)
                        if detach:
                            detached_chat_invitations += 1
                        if tbl == "reading_highlights" and row_to_insert.get("id"):
                            restored_hl_ids.append(str(row_to_insert["id"]))
                inserted[tbl] = cnt
            anchor_check = _verify_restored_anchors(conn, restored_hl_ids)
    except Exception:
        _unlink_paths(written_paths)
        raise

    return {
        "restored": True,
        "backup_schema_version": manifest.get("schema_version"),
        "inserted_counts": inserted,
        "restored_files": len(written_paths),
        "skipped_missing_persona": 0,
        "detached_chat_invitations": detached_chat_invitations,
        "anchor_check": anchor_check,
    }
