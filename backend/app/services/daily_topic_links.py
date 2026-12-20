"""主题连线的归属校验、幂等写入、状态与目录读取。"""

from __future__ import annotations

from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id


def _assert_topics(conn, persona_id: str, source_topic_id: str, target_topic_id: str) -> None:
    """校验两个主题同人格、非 private、且互异。"""
    if source_topic_id == target_topic_id:
        raise InvalidRequest("不能把主题连到自己")
    rows = conn.execute(
        "SELECT t.id, t.persona_id, t.domain_id, d.system_key FROM daily_topics t "
        "LEFT JOIN daily_domains d ON d.id = t.domain_id "
        "WHERE t.id IN (?,?)",
        (source_topic_id, target_topic_id),
    ).fetchall()
    by_id = {str(r["id"]): r for r in rows}
    for tid in (source_topic_id, target_topic_id):
        if tid not in by_id:
            raise NotFound(f"主题不存在：{tid}")
        r = by_id[tid]
        if str(r["persona_id"]) != persona_id:
            raise NotFound(f"主题不属于该人格：{tid}")
        # 严格排除 private 域。
        if r["domain_id"] and r["system_key"] == "private":
            raise InvalidRequest("私密主题不参与跨域连线")


def create_link(
    settings: Settings, persona_id: str, source_topic_id: str, target_topic_id: str,
    *, relation_note: str = "", created_by: str = "human",
) -> dict[str, Any]:
    """创建一条跨域连线（幂等：同向已存在则返回原连线）。"""
    if created_by not in ("model", "human"):
        raise InvalidRequest("created_by 必须是 model 或 human")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _assert_topics(conn, persona_id, source_topic_id, target_topic_id)
            existing = conn.execute(
                "SELECT id, status, relation_note FROM daily_topic_links WHERE persona_id=? AND "
                "source_topic_id=? AND target_topic_id=?",
                (persona_id, source_topic_id, target_topic_id),
            ).fetchone()
            if existing is not None:
                link_id = str(existing["id"])
                if existing["status"] == "removed":
                    conn.execute(
                        "UPDATE daily_topic_links SET status='active', relation_note=? WHERE id=?",
                        (relation_note, link_id),
                    )
                else:
                    relation_note = existing["relation_note"]
                return {"id": link_id, "source_topic_id": source_topic_id,
                        "target_topic_id": target_topic_id, "status": "active",
                        "relation_note": relation_note}
            link_id = new_id("topiclink")
            now = utcnow_iso()
            conn.execute(
                "INSERT INTO daily_topic_links (id,persona_id,source_topic_id,target_topic_id,"
                "relation_note,created_by,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (link_id, persona_id, source_topic_id, target_topic_id,
                 relation_note, created_by, "active", now),
            )
            return {"id": link_id, "source_topic_id": source_topic_id,
                    "target_topic_id": target_topic_id, "status": "active",
                    "relation_note": relation_note}
    finally:
        conn.close()


def list_links(settings: Settings, persona_id: str, *, topic_id: str | None = None) -> dict[str, Any]:
    """列出某人格的全部活跃连线（可按某主题过滤其作为源或目标的连线）。"""
    conn = connect(settings.db_path)
    try:
        where = "persona_id=? AND status='active'"
        params: list[Any] = [persona_id]
        if topic_id:
            where += " AND (source_topic_id=? OR target_topic_id=?)"
            params += [topic_id, topic_id]
        rows = conn.execute(
            f"SELECT * FROM daily_topic_links WHERE {where} ORDER BY created_at, id",
            tuple(params),
        ).fetchall()
        return {"links": [
            {"id": str(r["id"]), "source_topic_id": str(r["source_topic_id"]),
             "target_topic_id": str(r["target_topic_id"]),
             "relation_note": r["relation_note"], "created_by": str(r["created_by"]),
             "created_at": str(r["created_at"])}
            for r in rows
        ]}
    finally:
        conn.close()


def remove_link(settings: Settings, persona_id: str, link_id: str) -> dict[str, Any]:
    """逻辑删除一条连线（status → removed，不物理删除）。"""
    conn = connect(settings.db_path)
    try:
        updated = conn.execute(
            "UPDATE daily_topic_links SET status='removed' WHERE id=? AND persona_id=?",
            (link_id, persona_id),
        ).rowcount
        if updated == 0:
            raise NotFound("连线不存在或不属于该人格")
        conn.commit()
        return {"id": link_id, "status": "removed"}
    finally:
        conn.close()
