"""人格工作室验收、展示、撤下、回退、私有作品馆与隔离沙盒承载（A4）。

核心约束：
- 自动检查不能代替人格验收：展示/回退目标版本必须同时满足 ``review_status='accepted'`` 与 ``check_status='passed'`` 且实时摘要校验通过。
- 校验失败返回具体原因，绝不影响上一展示版。
- 展示与撤下本身不代发日常聊天消息；撤下后立即阻止新访问（含已签发沙盒票据）。
- 沙盒承载使用短时、单作品单版本作用域 HMAC 票据，不暴露主站 api_token，配合前端 opaque-origin iframe 隔离浏览器存储。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
from pathlib import Path
import time
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import studio_creations, studio_preview

VALID_REVIEW_DECISIONS = frozenset({"accepted", "rework", "deferred"})
VALID_VISIBILITY_ACTIONS = frozenset({"publish", "unpublish", "rollback"})
TICKET_TTL_SECONDS = 1800

SANDBOX_CSP = (
    "sandbox allow-scripts; "
    "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; "
    "connect-src 'none'; form-action 'none'; base-uri 'none';"
)


def build_sandbox_csp(ticket_base_url: str = "") -> str:
    """Build response-level CSP enforcing opaque-origin sandbox even on direct top-level opens.

    When ``sandbox allow-scripts`` (without ``allow-same-origin``) is set, the document origin becomes
    ``null`` (opaque), so ``'self'`` alone cannot load sibling assets of the same creation. Including
    only the exact ``ticket_base_url`` prefix permits the creation's own static assets while blocking
    every other creation, the main app API, storage access, and external network requests.
    """
    prefix = (ticket_base_url or "").strip()
    asset_src = f"{prefix} 'unsafe-inline' 'unsafe-eval' data: blob:" if prefix else "'self' 'unsafe-inline' 'unsafe-eval' data: blob:"
    return (
        f"sandbox allow-scripts; "
        f"default-src {asset_src}; "
        f"connect-src 'none'; form-action 'none'; base-uri 'none';"
    )


def _record_event(
    conn,
    *,
    creation_id: str,
    persona_id: str,
    event_type: str,
    version_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    eid = new_id("cevt")
    now = utcnow_iso()
    dedupe = f"{event_type}:{creation_id}:{version_id or 'none'}:{eid}"
    conn.execute(
        "INSERT INTO studio_events (id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?)",
        (eid, creation_id, persona_id, version_id, event_type, dedupe, json.dumps(payload or {}, ensure_ascii=False), now),
    )


def review_creation(
    settings: Settings,
    creation_id: str,
    version_id: str,
    decision: str,
    *,
    persona_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    if decision not in VALID_REVIEW_DECISIONS:
        raise InvalidRequest(f"不支持的验收决定：{decision}（可选 accepted / rework / deferred）")
    clean_note = (note or "").strip()[:2000]
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        ver = conn.execute(
            "SELECT * FROM studio_versions WHERE id=? AND creation_id=?",
            (version_id, creation_id),
        ).fetchone()
        if ver is None:
            raise NotFound(f"版本不存在：{version_id}")
        with tx(conn):
            conn.execute(
                "UPDATE studio_versions SET review_status=?, review_note=?, reviewed_at=? WHERE id=?",
                (decision, clean_note, now, version_id),
            )
            conn.execute("UPDATE studio_creations SET updated_at=? WHERE id=?", (now, creation_id))
            _record_event(
                conn,
                creation_id=creation_id,
                persona_id=row["persona_id"],
                event_type=f"creation.review.{decision}",
                version_id=version_id,
                payload={"decision": decision, "note": clean_note},
            )
        from . import notifications, studio_controls
        rework = studio_controls.compute_creation_rework_streak(conn, creation_id)
        if decision == "rework" and rework["rework_streak"] >= 3:
            with tx(conn):
                notifications.record_studio_rework_warning(
                    conn,
                    str(row["persona_id"]),
                    creation_id,
                    str(row["title"]),
                    version_id,
                    rework["rework_streak"],
                )
        updated = conn.execute("SELECT * FROM studio_versions WHERE id=?", (version_id,)).fetchone()
        out_ver = studio_creations._serialize_version(updated)
        out_ver["rework_streak"] = rework["rework_streak"]
        out_ver["rework_warning"] = rework["rework_warning"]
        return out_ver
    finally:
        conn.close()


def set_creation_visibility(
    settings: Settings,
    creation_id: str,
    action: str,
    *,
    persona_id: str | None = None,
    version_id: str | None = None,
    actor: str = "persona",
    reason: str = "",
) -> dict[str, Any]:
    if action not in VALID_VISIBILITY_ACTIONS:
        raise InvalidRequest(f"不支持的展示操作：{action}（可选 publish / unpublish / rollback）")
    if actor not in ("persona", "owner"):
        raise InvalidRequest("actor 必须是 persona 或 owner")

    conn = connect(settings.db_path)
    try:
        row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        owner_persona = row["persona_id"]
        now = utcnow_iso()

        if action == "unpublish":
            prev_pub = row["published_version_id"]
            with tx(conn):
                conn.execute(
                    "UPDATE studio_creations SET published_version_id=NULL, published_at=NULL, updated_at=? WHERE id=?",
                    (now, creation_id),
                )
                _record_event(
                    conn,
                    creation_id=creation_id,
                    persona_id=owner_persona,
                    event_type="creation.unpublished",
                    version_id=prev_pub,
                    payload={"actor": actor, "reason": (reason or "").strip()[:500]},
                )
            fresh = studio_creations._require_creation(conn, creation_id)
            return studio_creations._serialize_creation(fresh, session_id=studio_creations._session_id_for(conn, creation_id))

        if row["lifecycle_status"] != "active":
            raise Conflict("仅活跃状态的作品可以切换展示，请先恢复为活跃状态")

        expected_prev_pub = row["published_version_id"]
        target_vid = version_id or (row["latest_version_id"] if action == "publish" else None)
        if not target_vid:
            raise InvalidRequest("请指定要展示或回退的 version_id")
        ver = conn.execute(
            "SELECT * FROM studio_versions WHERE id=? AND creation_id=?",
            (target_vid, creation_id),
        ).fetchone()
        if ver is None:
            raise NotFound(f"版本不存在：{target_vid}")
        if ver["review_status"] != "accepted":
            raise Conflict(
                "自动检查不能代替人格验收：目标版本尚未通过验收（review_status != accepted）",
                detail={"code_hint": "version_not_accepted", "review_status": ver["review_status"]},
            )
        if ver["check_status"] != "passed":
            raise Conflict(
                "目标版本尚未通过基础预览检查，已拒绝展示；上一展示版不受影响",
                detail={"code_hint": "version_check_not_passed", "check_status": ver["check_status"]},
            )
    finally:
        conn.close()

    # Re-verify snapshot integrity & digest outside write tx before atomic switch
    integrity = studio_preview.check_snapshot(settings, creation_id, target_vid, persona_id=persona_id)
    if not integrity["ok"]:
        raise Conflict(
            "快照完整性校验失败，已拒绝切换展示；上一展示版不受影响",
            detail={"code_hint": "snapshot_integrity_failed", "errors": integrity["errors"]},
        )

    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
            if row["lifecycle_status"] != "active":
                raise Conflict(
                    "作品状态在校验期间已变更（非活跃），已拒绝切换展示；上一展示版不受影响",
                    detail={"code_hint": "lifecycle_changed", "lifecycle_status": row["lifecycle_status"]},
                )
            prev_pub = row["published_version_id"]
            if prev_pub != expected_prev_pub:
                raise Conflict(
                    "作品当前展示版本在校验期间已发生变化（可能已被并发撤下、回退或切换），已拒绝过期切换",
                    detail={"code_hint": "published_pointer_changed", "expected": expected_prev_pub, "actual": prev_pub},
                )
            fresh_ver = conn.execute(
                "SELECT * FROM studio_versions WHERE id=? AND creation_id=?",
                (target_vid, creation_id),
            ).fetchone()
            if fresh_ver is None:
                raise NotFound(f"目标版本已不存在：{target_vid}")
            if fresh_ver["review_status"] != "accepted":
                raise Conflict(
                    "目标版本在校验期间已被改为未验收/返工，已拒绝上架；上一展示版不受影响",
                    detail={"code_hint": "version_not_accepted", "review_status": fresh_ver["review_status"]},
                )
            if fresh_ver["check_status"] != "passed":
                raise Conflict(
                    "目标版本在校验期间检查状态已失效，已拒绝上架；上一展示版不受影响",
                    detail={"code_hint": "version_check_not_passed", "check_status": fresh_ver["check_status"]},
                )
            if fresh_ver["content_sha256"] != integrity["content_sha256"]:
                raise Conflict(
                    "目标版本摘要在校验期间发生变化，已拒绝上架；上一展示版不受影响",
                    detail={"code_hint": "version_digest_changed"},
                )
            conn.execute(
                "UPDATE studio_creations SET published_version_id=?, published_at=?, updated_at=? WHERE id=?",
                (target_vid, now, now, creation_id),
            )
            _record_event(
                conn,
                creation_id=creation_id,
                persona_id=row["persona_id"],
                event_type="creation.rolled_back" if action == "rollback" else "creation.published",
                version_id=target_vid,
                payload={"actor": actor, "previous_version_id": prev_pub, "reason": (reason or "").strip()[:500]},
            )
        fresh = studio_creations._require_creation(conn, creation_id)
        return studio_creations._serialize_creation(fresh, session_id=studio_creations._session_id_for(conn, creation_id))
    finally:
        conn.close()


def list_gallery(
    settings: Settings,
    *,
    persona_id: str | None = None,
    kind: str | None = None,
    sort: str = "updated_desc",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    clauses = ["c.lifecycle_status = 'active'", "c.published_version_id IS NOT NULL"]
    params: list[Any] = []
    if persona_id:
        clauses.append("c.persona_id = ?")
        params.append(persona_id)
    if kind:
        if kind not in studio_creations.VALID_KINDS:
            raise InvalidRequest(f"不支持的作品类型：{kind}")
        clauses.append("c.kind = ?")
        params.append(kind)
    order = "c.updated_at ASC, c.id ASC" if sort == "updated_asc" else "c.updated_at DESC, c.id DESC"
    where = "WHERE " + " AND ".join(clauses)

    conn = connect(settings.db_path)
    try:
        total = int(conn.execute(f"SELECT COUNT(*) FROM studio_creations c {where}", params).fetchone()[0])
        rows = conn.execute(
            f"SELECT c.*, p.label AS persona_label, v.version_no AS published_version_no, "
            f"v.content_sha256 AS published_sha256, v.entry_path AS published_entry_path "
            f"FROM studio_creations c "
            f"JOIN daily_personas p ON p.id = c.persona_id "
            f"JOIN studio_versions v ON v.id = c.published_version_id "
            f"{where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        items = []
        for r in rows:
            vid = r["published_version_id"]
            cover_file = studio_preview.preview_image_path(settings, r["id"], vid, "desktop")
            items.append({
                "id": r["id"],
                "persona_id": r["persona_id"],
                "persona_label": r["persona_label"],
                "title": r["title"],
                "summary": r["summary"],
                "kind": r["kind"],
                "published_version_id": vid,
                "published_version_no": int(r["published_version_no"]),
                "published_sha256": r["published_sha256"],
                "published_entry_path": r["published_entry_path"],
                "published_at": r["published_at"],
                "updated_at": r["updated_at"],
                "cover_url": f"/api/studio/creations/{r['id']}/versions/{vid}/preview/desktop" if cover_file.is_file() else None,
            })
        return {"items": items, "total": total, "limit": limit, "offset": offset}
    finally:
        conn.close()


def _signing_key(settings: Settings) -> bytes:
    secret = f"aevora-studio-sandbox:{settings.api_token or ''}:{settings.db_path}"
    return hashlib.sha256(secret.encode("utf-8")).digest()


def issue_view_ticket(
    settings: Settings,
    creation_id: str,
    *,
    mode: str = "gallery",
    version_id: str | None = None,
    persona_id: str | None = None,
    ttl_seconds: int = TICKET_TTL_SECONDS,
) -> dict[str, Any]:
    if mode not in ("gallery", "version"):
        raise InvalidRequest("mode 必须是 gallery 或 version")
    conn = connect(settings.db_path)
    try:
        row = studio_creations._require_creation(conn, creation_id, persona_id=persona_id)
        if mode == "gallery":
            if row["lifecycle_status"] != "active" or not row["published_version_id"]:
                raise NotFound("该作品当前未在作品馆展示")
            vid = row["published_version_id"]
        else:
            vid = version_id or row["latest_version_id"]
            if not vid:
                raise NotFound("该作品尚无可供预览的版本快照")
        ver = conn.execute(
            "SELECT id, entry_path, content_sha256 FROM studio_versions WHERE id=? AND creation_id=?",
            (vid, creation_id),
        ).fetchone()
        if ver is None:
            raise NotFound("目标版本不存在")
        entry_path = ver["entry_path"]
        sha = ver["content_sha256"]
    finally:
        conn.close()

    exp = int(time.time()) + max(60, min(int(ttl_seconds), 3600))
    payload = {"m": mode, "c": creation_id, "v": vid, "e": exp}
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    ticket = f"{raw}.{sig}"
    return {
        "ticket": ticket,
        "creation_id": creation_id,
        "version_id": vid,
        "content_sha256": sha,
        "entry_path": entry_path,
        "expires_at": exp,
        "url": (
            f"{settings.studio_sandbox_origin}/studio-sandbox/{ticket}/{entry_path}"
            if getattr(settings, "studio_sandbox_origin", "")
            else f"/studio-sandbox/{ticket}/{entry_path}"
        ),
    }


def resolve_view_ticket(settings: Settings, ticket: str, rel_path: str) -> tuple[Path, str]:
    if not ticket or "." not in ticket:
        raise Forbidden("无效的沙盒访问票据")
    raw, sig = ticket.rsplit(".", 1)
    expected = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        raise Forbidden("沙盒访问票据签名无效")
    padded = raw + "=" * (-len(raw) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise Forbidden("沙盒访问票据解析失败") from exc
    if int(payload.get("e", 0)) < int(time.time()):
        raise Forbidden("沙盒访问票据已过期，请刷新页面")

    mode = payload.get("m")
    cid = str(payload.get("c") or "")
    vid = str(payload.get("v") or "")

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM studio_creations WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise NotFound("作品不存在")
        if mode == "gallery":
            if row["lifecycle_status"] != "active" or row["published_version_id"] != vid:
                raise NotFound("该作品已撤下或不再展示")
        ver = conn.execute(
            "SELECT snapshot_rel_path, entry_path FROM studio_versions WHERE id=? AND creation_id=?",
            (vid, cid),
        ).fetchone()
        if ver is None:
            raise NotFound("版本快照不存在")
        snap_rel = ver["snapshot_rel_path"]
        default_entry = ver["entry_path"]
    finally:
        conn.close()

    clean_rel = studio_creations._validate_rel_path(rel_path or default_entry)
    snap_dir = studio_creations.snapshots_root(settings) / snap_rel
    candidate = snap_dir / clean_rel
    if candidate.is_symlink():
        raise Forbidden("禁止访问符号链接")
    resolved = studio_creations._assert_inside_root(snap_dir, candidate)
    if not resolved.is_file():
        raise NotFound("作品文件不存在")
    mime, _ = mimetypes.guess_type(str(resolved))
    return resolved, mime or "application/octet-stream"


def get_share_card_status(settings: Settings, creation_id: str) -> dict[str, Any]:
    """Return live availability for a daily-chat studio share card.

    Once unpublished or archived, the card immediately reports ``available: False``.
    """
    try:
        studio_creations._valid_id(creation_id, "creation_id")
    except InvalidRequest:
        return {"id": creation_id, "available": False, "reason": "无效的作品标识"}
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT c.id, c.persona_id, c.title, c.summary, c.kind, c.lifecycle_status, "
            "c.published_version_id, c.updated_at, p.label AS persona_label, v.version_no "
            "FROM studio_creations c "
            "JOIN daily_personas p ON p.id = c.persona_id "
            "LEFT JOIN studio_versions v ON v.id = c.published_version_id "
            "WHERE c.id = ?",
            (creation_id,),
        ).fetchone()
        if row is None or row["lifecycle_status"] != "active" or not row["published_version_id"]:
            return {"id": creation_id, "available": False, "reason": "该作品已撤下或暂不可用"}
        return {
            "id": row["id"],
            "available": True,
            "persona_id": row["persona_id"],
            "persona_label": row["persona_label"],
            "title": row["title"],
            "summary": row["summary"],
            "kind": row["kind"],
            "published_version_id": row["published_version_id"],
            "published_version_no": int(row["version_no"] or 1),
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()
