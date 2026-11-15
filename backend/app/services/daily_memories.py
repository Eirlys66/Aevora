"""日常区正式记忆与心语卡片的 Markdown/SQLite 存储层。

SQL 保存身份、版本、来源、状态与关联；Markdown 文件是正文权威副本。
本模块不调用模型，也不决定何时生成记忆。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import canonical_digest, new_id
from ..security import PathSecurityError, resolve_within
from . import daily_recall_index

SourceKind = Literal["user", "assistant"]
_ENTITY = {
    "memory": {
        "table": "daily_memories",
        "revision_table": "daily_memory_revisions",
        "parent_column": "memory_id",
        "prefix": "memory",
        "directory": "memories",
        "source_table": "daily_memory_sources",
        "event_prefix": "daily.memory",
    },
    "card": {
        "table": "daily_emotion_cards",
        "revision_table": "daily_emotion_card_revisions",
        "parent_column": "card_id",
        "prefix": "feel",
        "directory": "emotion-cards",
        "source_table": "daily_emotion_card_sources",
        "event_prefix": "daily.emotion_card",
    },
}
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,95}$")


def _markdown(title: str, body: str) -> tuple[str, str, str]:
    clean_title = " ".join(str(title).split()).strip()
    clean_body = str(body).strip()
    if not clean_title or len(clean_title) > 200:
        raise InvalidRequest("记忆标题不能为空且不得超过 200 个字符")
    if not clean_body or len(clean_body) > 100_000:
        raise InvalidRequest("记忆正文不能为空且不得超过 100000 个字符")
    text = f"# {clean_title}\n\n{clean_body}\n"
    return clean_title, clean_body, text


def _sources(refs: list[dict[str, str]]) -> list[tuple[str, str]]:
    if not isinstance(refs, list) or not refs or len(refs) > 500:
        raise InvalidRequest("必须提供 1 至 500 条原始消息来源")
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("kind") not in {"user", "assistant"}:
            raise InvalidRequest("来源必须指定 kind=user 或 kind=assistant")
        source_id = str(ref.get("id") or "").strip()
        if not source_id or len(source_id) > 128:
            raise InvalidRequest("来源消息 ID 无效")
        item = (str(ref["kind"]), source_id)
        if item in seen:
            raise InvalidRequest("同一版本中不能重复引用同一条来源消息")
        seen.add(item)
        result.append(item)
    return result


def _memory_root(settings: Settings) -> Path:
    # Store runtime memory documents below the already-private data directory. The
    # systemd unit grants writes there and the repository ignores it as runtime data.
    return settings.db_path.parent / "memories"


def _resolve_memory_path(root: Path, relative_path: str) -> Path:
    if root.is_symlink():
        raise PathSecurityError("记忆存储根目录不能是符号链接")
    return resolve_within(root, relative_path)


def _event(
    conn,
    *,
    persona_id: str,
    event_type: str,
    payload: dict[str, Any],
    memory_id: str | None = None,
    card_id: str | None = None,
    memory_revision_id: str | None = None,
    card_revision_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO daily_memory_events "
        "(persona_id,memory_id,card_id,memory_revision_id,card_revision_id,type,payload,created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            persona_id, memory_id, card_id, memory_revision_id, card_revision_id,
            event_type, json.dumps(payload, ensure_ascii=False, sort_keys=True), utcnow_iso(),
        ),
    )


def _source_persona(conn, kind: str, source_id: str) -> str | None:
    if kind == "user":
        row = conn.execute(
            "SELECT c.persona_id FROM daily_source_messages s "
            "JOIN daily_conversations c ON c.id=s.conversation_id WHERE s.id=?",
            (source_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT c.persona_id FROM daily_messages m "
            "JOIN daily_conversations c ON c.id=m.conversation_id WHERE m.id=?",
            (source_id,),
        ).fetchone()
    return None if row is None else str(row["persona_id"])


def _insert_sources(conn, kind: str, entity_id: str, revision_id: str, persona_id: str,
                    refs: list[tuple[str, str]], now: str) -> None:
    table = _ENTITY[kind]["source_table"]
    parent_column = _ENTITY[kind]["parent_column"]
    for ordinal, (source_kind, source_id) in enumerate(refs):
        if _source_persona(conn, source_kind, source_id) != persona_id:
            raise InvalidRequest("来源消息不存在，或属于其他人格的会话")
        user_id = source_id if source_kind == "user" else None
        assistant_id = source_id if source_kind == "assistant" else None
        conn.execute(
            f"INSERT INTO {table} "
            f"({parent_column},revision_id,persona_id,ordinal,source_user_message_id,"
            "source_assistant_message_id,created_at) VALUES (?,?,?,?,?,?,?)",
            (entity_id, revision_id, persona_id, ordinal, user_id, assistant_id, now),
        )


def _atomic_write(root: Path, relative_path: str, text: str, expected_sha256: str) -> None:
    try:
        if root.is_symlink():
            raise PathSecurityError("记忆存储根目录不能是符号链接")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(root, 0o700)
        target = _resolve_memory_path(root, relative_path)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for directory in (target.parent, *target.parent.parents):
            if directory == root.parent:
                break
            if directory == root or root in directory.parents:
                os.chmod(directory, 0o700)
        data = text.encode("utf-8")
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() == expected_sha256:
                return
            raise ServiceUnavailable("记忆文件与待写入版本冲突；已保留现场")
        fd, temp_name = tempfile.mkstemp(prefix=".memory.", dir=target.parent)
        temp_path = Path(temp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, target)
            dir_fd = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            temp_path.unlink(missing_ok=True)
            raise
    except PathSecurityError as exc:
        raise ServiceUnavailable("记忆存储路径校验失败") from exc


def _finalize(conn, kind: str, entity_id: str, revision_id: str,
              *, memory_kind: str | None = None) -> None:
    spec = _ENTITY[kind]
    table, revision_table = spec["table"], spec["revision_table"]
    parent_column = spec["parent_column"]
    revision = conn.execute(
        f"SELECT * FROM {revision_table} WHERE id=? AND {parent_column}=?",
        (revision_id, entity_id),
    ).fetchone()
    entity = conn.execute(f"SELECT * FROM {table} WHERE id=?", (entity_id,)).fetchone()
    if revision is None or entity is None:
        raise NotFound("待完成的记忆版本不存在")
    if revision["state"] in {"current", "superseded"}:
        if memory_kind is not None and kind == "memory":
            conn.execute("UPDATE daily_memories SET memory_kind=? WHERE id=?",
                         (memory_kind, entity_id))
        return
    if revision["state"] != "pending":
        raise Conflict("该记忆版本处于不可写状态")

    current_id = entity["current_revision_id"]
    if current_id:
        conn.execute(
            f"UPDATE {revision_table} SET state='superseded' "
            f"WHERE id=? AND {parent_column}=? AND state='current'",
            (current_id, entity_id),
        )
    conn.execute(f"UPDATE {revision_table} SET state='current' WHERE id=?", (revision_id,))
    conn.execute(
        f"UPDATE {table} SET title=?,status='active',current_revision_id=?,updated_at=? "
        "WHERE id=?",
        (revision["title"], revision_id, utcnow_iso(), entity_id),
    )
    if memory_kind is not None and kind == "memory":
        # 类型必须与"可见"同时落定：批次 T1 不能先以 event 身份露头。
        conn.execute("UPDATE daily_memories SET memory_kind=? WHERE id=?",
                     (memory_kind, entity_id))
    persona_id = str(entity["persona_id"])
    revision_field = "memory_revision_id" if kind == "memory" else "card_revision_id"
    entity_field = "memory_id" if kind == "memory" else "card_id"
    _event(
        conn,
        persona_id=persona_id,
        event_type=f"{spec['event_prefix']}.revision_committed",
        payload={"revision_no": revision["revision_no"]},
        **{entity_field: entity_id, revision_field: revision_id},
    )


@contextmanager
def _tx_scope(conn: sqlite3.Connection, external: bool):
    """外部连接意味着调用方已经持有事务，直接复用，不再 BEGIN（不可嵌套）。"""
    if external:
        yield conn
        return
    with tx(conn):
        yield conn


def _save_revision(
    settings: Settings,
    kind: Literal["memory", "card"],
    persona_id: str,
    title: str,
    body: str,
    source_refs: list[dict[str, str]],
    idempotency_key: str,
    *,
    entity_id: str | None = None,
    expected_revision_id: str | None = None,
    memory_ids: list[str] | None = None,
    link_source: str = "live_dialogue",
    card_type: str = "expression",
    topic_id: str | None = None,
    conn: sqlite3.Connection | None = None,
    memory_kind: Literal["event", "batch"] | None = None,
    edit_actor: str | None = None,
) -> dict[str, Any]:
    """写入一个记忆/卡片版本。

    ``conn`` 非空时整个写入落在调用方已开启的事务里（不外开连接、不再 BEGIN），
    调用方因此可以把"核验处理权 + 记忆可见 + 进度推进"合成一个原子发布步骤。
    """
    spec = _ENTITY[kind]
    title, clean_body, text = _markdown(title, body)
    refs = _sources(source_refs)
    key = str(idempotency_key or "").strip()
    if len(key) < 8 or len(key) > 128:
        raise InvalidRequest("幂等键长度必须为 8 至 128 个字符")
    linked_memory_ids = sorted(set(memory_ids or [])) if kind == "card" else []
    if kind == "memory" and memory_ids:
        raise InvalidRequest("正式记忆不能通过该入口附加心语卡片")
    if kind == "card" and len(linked_memory_ids) > 1:
        raise InvalidRequest("每张心语卡最多只能挂靠一条正式记忆")
    if kind == "card" and link_source not in {"live_dialogue", "daily_archive"}:
        raise InvalidRequest("心语卡片关联来源无效")
    # 挂靠目标唯一：一条 T1 或一个主题摘要，二选一（心语卡是记忆上的评论，
    # 不再允许独立存在）。
    if kind == "card" and topic_id is not None and linked_memory_ids:
        raise InvalidRequest("一张心语卡只能选择一个挂靠对象：T1 或主题摘要")
    if kind == "card" and entity_id is None and not linked_memory_ids and topic_id is None:
        raise InvalidRequest("心语卡必须挂靠 T1 或主题摘要；未挂靠卡已不再支持")
    if kind == "card" and card_type not in {"expression", "reflection"}:
        raise InvalidRequest("心语卡类型必须是 expression 或 reflection")
    if kind != "card" and (topic_id is not None or card_type != "expression"):
        raise InvalidRequest("正式记忆不携带心语卡类型或主题挂靠")
    if len(linked_memory_ids) != len(memory_ids or []):
        raise InvalidRequest("同一心语卡片关联目标不能重复")
    markdown_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source_digest = canonical_digest({"sources": refs})
    request_digest = canonical_digest({
        "title": title,
        "body": clean_body,
        "sources": refs,
        **({"edit_actor": edit_actor, "edit_basis": expected_revision_id} if edit_actor else {}),
        "memory_ids": linked_memory_ids,
        "link_source": link_source if kind == "card" else None,
        "card_type": card_type if kind == "card" else None,
        "topic_id": topic_id if kind == "card" else None,
    })

    external = conn is not None
    if conn is None:
        conn = connect(settings.db_path)
    try:
        with _tx_scope(conn, external):
            persona = conn.execute(
                "SELECT id FROM daily_personas WHERE id=? AND status='active'", (persona_id,)
            ).fetchone()
            if persona is None:
                raise NotFound("人格不存在或已归档")
            existing = conn.execute(
                f"SELECT * FROM {spec['revision_table']} "
                "WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise Conflict("相同幂等键不能用于不同记忆内容或来源")
                found_entity_id = str(existing[spec["parent_column"]])
                if entity_id is not None and entity_id != found_entity_id:
                    raise Conflict("相同幂等键已用于另一条记忆")
                entity_id = found_entity_id
                revision_id = str(existing["id"])
                revision_no = int(existing["revision_no"])
                relative_path = str(existing["relative_path"])
                revision_state = str(existing["state"])
                if revision_state == "inconsistent":
                    raise Conflict("该记忆版本已标记为不一致；保留现场并先调查")
                # 幂等不能复活已删除的记忆。命中一条已删/待删实体的旧版本会让调用方
                # 以为"保存成功"，蒸馏批次就会据此标 succeeded 并指向一条空壳。
                entity_row = conn.execute(
                    f"SELECT status FROM {spec['table']} WHERE id=?", (entity_id,)
                ).fetchone()
                if entity_row is None or entity_row["status"] in {"deleted", "delete_pending"}:
                    raise Conflict(
                        "该幂等键对应的记忆已被删除；不能复用其幂等键",
                        detail={
                            "memory_id": entity_id,
                            "memory_status": None if entity_row is None else entity_row["status"],
                        },
                    )
            else:
                if entity_id is None:
                    entity_id = new_id(spec["prefix"])
                    if not _ID_RE.fullmatch(persona_id):
                        raise InvalidRequest("人格 ID 不适用于安全存储路径")
                    if kind == "card":
                        conn.execute(
                            f"INSERT INTO {spec['table']} "
                            "(id,persona_id,title,card_type,status,created_at,updated_at) "
                            "VALUES (?,?,?,?, 'writing',?,?)",
                            (entity_id, persona_id, title, card_type,
                             utcnow_iso(), utcnow_iso()),
                        )
                    else:
                        conn.execute(
                            f"INSERT INTO {spec['table']} "
                            "(id,persona_id,title,status,created_at,updated_at) "
                            "VALUES (?,?,?,'writing',?,?)",
                            (entity_id, persona_id, title, utcnow_iso(), utcnow_iso()),
                        )
                else:
                    if not _ID_RE.fullmatch(entity_id):
                        raise InvalidRequest("记忆 ID 无效")
                    entity = conn.execute(
                        f"SELECT * FROM {spec['table']} WHERE id=? AND persona_id=?",
                        (entity_id, persona_id),
                    ).fetchone()
                    if entity is None or entity["status"] != "active":
                        raise NotFound("可更新的记忆不存在")
                    if entity["current_revision_id"] != expected_revision_id:
                        raise Conflict("记忆版本已变化；请重新读取后再更新")
                    pending = conn.execute(
                        f"SELECT 1 FROM {spec['revision_table']} "
                        f"WHERE {spec['parent_column']}=? AND state='pending'", (entity_id,)
                    ).fetchone()
                    if pending is not None:
                        raise Conflict("该记忆已有待恢复版本，不能并发更新")

                if kind == "card":
                    if expected_revision_id is not None:
                        existing_parents = [str(row[0]) for row in conn.execute(
                            "SELECT memory_id FROM daily_memory_emotion_cards "
                            "WHERE card_id=? ORDER BY memory_id", (entity_id,),
                        ).fetchall()]
                        if existing_parents != linked_memory_ids:
                            raise Conflict("心语卡必须保持原有的唯一记忆归属")
                    for memory_id in linked_memory_ids:
                        memory = conn.execute(
                            "SELECT id FROM daily_memories "
                            "WHERE id=? AND persona_id=? AND status='active'",
                            (memory_id, persona_id),
                        ).fetchone()
                        if memory is None:
                            raise InvalidRequest("心语卡片只能关联同一人格下的有效记忆")
                    if topic_id is not None:
                        # 挂主题摘要：主题须属于本人格且有正式摘要（active）。
                        # 一张卡只挂一次：已存在任何挂靠对象时拒绝再挂。
                        topic = conn.execute(
                            "SELECT id,persona_id,status FROM daily_topics WHERE id=?",
                            (topic_id,),
                        ).fetchone()
                        if topic is None or topic["persona_id"] != persona_id:
                            raise InvalidRequest("主题不存在或不属于当前人格")
                        if topic["status"] != "active":
                            raise InvalidRequest("只有已发布摘要的正式主题可以挂靠心语卡")
                        topic_linked = conn.execute(
                            "SELECT 1 FROM daily_topic_emotion_cards WHERE card_id=?",
                            (entity_id,),
                        ).fetchone()
                        if topic_linked is not None and expected_revision_id is not None:
                            pass  # 修订沿用原挂靠，幂等写不新增
                        if topic_linked is None and linked_memory_ids:
                            raise Conflict("心语卡已挂靠 T1，不能再挂主题摘要")

                revision_no = int(conn.execute(
                    f"SELECT COALESCE(MAX(revision_no),0)+1 FROM {spec['revision_table']} "
                    f"WHERE {spec['parent_column']}=?", (entity_id,)
                ).fetchone()[0])
                revision_id = new_id("memrev" if kind == "memory" else "feelrev")
                relative_path = (
                    f"personas/{persona_id}/{spec['directory']}/{entity_id}/"
                    f"revisions/{revision_no:06d}.md"
                )
                now = utcnow_iso()
                conn.execute(
                    f"INSERT INTO {spec['revision_table']} "
                    f"(id,{spec['parent_column']},persona_id,revision_no,title,relative_path,"
                    "sha256,body_chars,source_digest,request_digest,idempotency_key,state,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                    (revision_id, entity_id, persona_id, revision_no, title, relative_path,
                     markdown_sha, len(clean_body), source_digest, request_digest, key, now),
                )
                _insert_sources(conn, kind, entity_id, revision_id, persona_id, refs, now)
                if kind == "card":
                    for memory_id in linked_memory_ids:
                        conn.execute(
                            "INSERT INTO daily_memory_emotion_cards "
                            "(persona_id,memory_id,card_id,created_at,link_source) VALUES (?,?,?,?,?) "
                            "ON CONFLICT(memory_id,card_id) DO NOTHING",
                            (persona_id, memory_id, entity_id, now, link_source),
                        )
                    if topic_id is not None:
                        conn.execute(
                            "INSERT INTO daily_topic_emotion_cards "
                            "(persona_id,topic_id,card_id,created_at) VALUES (?,?,?,?) "
                            "ON CONFLICT(topic_id,card_id) DO NOTHING",
                            (persona_id, topic_id, entity_id, now),
                        )
                entity_field = "memory_id" if kind == "memory" else "card_id"
                revision_field = "memory_revision_id" if kind == "memory" else "card_revision_id"
                _event(
                    conn,
                    persona_id=persona_id,
                    event_type=f"{spec['event_prefix']}.revision_prepared",
                    payload={"revision_no": revision_no, **({"edit_actor": edit_actor} if edit_actor else {})},
                    **{entity_field: entity_id, revision_field: revision_id},
                )
                revision_state = "pending"

        if revision_state == "pending":
            file_written = False
            try:
                _atomic_write(_memory_root(settings), relative_path, text, markdown_sha)
                file_written = True
                with _tx_scope(conn, external):
                    _finalize(conn, kind, entity_id, revision_id, memory_kind=memory_kind)
                    if kind == "memory":
                        # 召回索引任务与权威数据同事务登记（docs/26 §五）：
                        # 登记 = 一行 INSERT + 两条条件 UPDATE，失败随本事务
                        # 一起回滚。只登记批次 T1（内部按 memory_kind 过滤）；
                        # 幂等命中路径不走这里（版本没变，无需重新登记）。
                        daily_recall_index.enqueue_for_memory(conn, settings, entity_id)
            except Exception:
                entity_field = "memory_id" if kind == "memory" else "card_id"
                revision_field = "memory_revision_id" if kind == "memory" else "card_revision_id"
                try:
                    with _tx_scope(conn, external):
                        _event(
                            conn,
                            persona_id=persona_id,
                            event_type=f"{spec['event_prefix']}.revision_failed",
                            payload={"code": "metadata_commit_failed" if file_written else "markdown_write_failed"},
                            **{entity_field: entity_id, revision_field: revision_id},
                        )
                except Exception:
                    pass
                raise
        elif memory_kind is not None and kind == "memory":
            # 幂等命中一份已发布的记忆：类型仍需按本次调用方要求对齐
            # （例如历史遗留的 event 类型批次 T1）。
            with _tx_scope(conn, external):
                conn.execute(
                    "UPDATE daily_memories SET memory_kind=? WHERE id=?",
                    (memory_kind, entity_id),
                )
        if external:
            # 调用方事务尚未提交：另开连接看不到这些行，直接回传写入结果。
            # 走到这里说明版本已在同一事务内 _finalize（pending → current）。
            return {
                "id": entity_id,
                "persona_id": persona_id,
                "revision_id": revision_id,
                "revision_no": revision_no,
                "title": title,
                "status": "active" if revision_state in {"pending", "current"} else "writing",
                "revision_state": "current" if revision_state == "pending" else revision_state,
                "sha256": markdown_sha,
                "memory_kind": memory_kind,
            }
        return _get_revision(settings, kind, revision_id)
    finally:
        if not external:
            # 外部连接归调用方（及其事务）所有，这里不能关。
            conn.close()


def create_memory(
    settings: Settings, persona_id: str, title: str, body: str,
    source_refs: list[dict[str, str]], idempotency_key: str,
    *, conn: sqlite3.Connection | None = None,
    memory_kind: Literal["event", "batch"] | None = None,
) -> dict[str, Any]:
    """创建 T1 日常记忆；正文只写 Markdown，SQL 只存索引与来源。

    ``conn`` 非空表示加入调用方已开启的事务：记忆的行、版本行、来源引用与
    可见状态都在该事务内落定，随事务一起回滚。蒸馏提交依赖这一点——被接管
    的执行者不能留下一条已经可见的孤立记忆。

    正文 Markdown 文件不在此列：磁盘写入不参与事务回滚。事务在写完文件之后
    回滚（或调用方事务回滚）时，会留下一个没有任何版本行引用的 .md。它不可达，
    不参与列表与召回，目前也没有清理入口（维护事项 M-001）。
    """
    return _save_revision(
        settings, "memory", persona_id, title, body, source_refs, idempotency_key,
        conn=conn, memory_kind=memory_kind,
    )


def revise_memory(
    settings: Settings, memory_id: str, persona_id: str, title: str, body: str,
    source_refs: list[dict[str, str]], idempotency_key: str, expected_revision_id: str,
) -> dict[str, Any]:
    return _save_revision(
        settings, "memory", persona_id, title, body, source_refs, idempotency_key,
        entity_id=memory_id, expected_revision_id=expected_revision_id,
    )


def create_emotion_card(
    settings: Settings, persona_id: str, title: str, body: str,
    source_refs: list[dict[str, str]], idempotency_key: str,
    *, memory_ids: list[str] | None = None, link_source: str = "live_dialogue",
    card_type: str = "expression", topic_id: str | None = None,
) -> dict[str, Any]:
    """创建心语卡片：记忆上的评论，必须挂靠一条 T1 或一个主题摘要。

    ``card_type``：expression（自由表达）不参与认知整理提醒；reflection（反思）
    是后续认知形成的候选材料。
    """
    return _save_revision(
        settings, "card", persona_id, title, body, source_refs, idempotency_key,
        memory_ids=memory_ids, link_source=link_source,
        card_type=card_type, topic_id=topic_id,
    )


def revise_emotion_card(
    settings: Settings, card_id: str, persona_id: str, title: str, body: str,
    source_refs: list[dict[str, str]], idempotency_key: str, expected_revision_id: str,
    *, memory_ids: list[str] | None = None,
) -> dict[str, Any]:
    if memory_ids is None:
        conn = connect(settings.db_path)
        try:
            memory_ids = [str(row[0]) for row in conn.execute(
                "SELECT memory_id FROM daily_memory_emotion_cards WHERE card_id=? ORDER BY memory_id",
                (card_id,),
            ).fetchall()]
        finally:
            conn.close()
        if len(memory_ids) != 1:
            raise Conflict("无法确认心语卡的唯一记忆归属；保留现场并先检查")
    return _save_revision(
        settings, "card", persona_id, title, body, source_refs, idempotency_key,
        entity_id=card_id, expected_revision_id=expected_revision_id, memory_ids=memory_ids,
    )


def _read_revision_file(settings: Settings, row) -> str:
    try:
        path = _resolve_memory_path(_memory_root(settings), row["relative_path"])
        data = path.read_bytes()
    except (OSError, PathSecurityError) as exc:
        raise ServiceUnavailable("记忆正文文件缺失或不可读取；已保留 SQL 现场") from exc
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise ServiceUnavailable("记忆正文校验失败；已保留文件与 SQL 现场")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailable("记忆正文不是有效 UTF-8；已保留现场") from exc


def _revision_sources(conn, kind: str, revision_id: str) -> list[dict[str, Any]]:
    table = _ENTITY[kind]["source_table"]
    rows = conn.execute(
        f"SELECT ordinal,source_user_message_id,source_assistant_message_id,created_at "
        f"FROM {table} WHERE revision_id=? ORDER BY ordinal",
        (revision_id,),
    ).fetchall()
    return [
        {
            "ordinal": row["ordinal"],
            "kind": "user" if row["source_user_message_id"] else "assistant",
            "id": row["source_user_message_id"] or row["source_assistant_message_id"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _get_revision(settings: Settings, kind: str, revision_id: str) -> dict[str, Any]:
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            f"SELECT r.*,e.status AS entity_status FROM {spec['revision_table']} r "
            f"JOIN {spec['table']} e ON e.id=r.{spec['parent_column']} WHERE r.id=?",
            (revision_id,),
        ).fetchone()
        if row is None:
            raise NotFound("记忆版本不存在")
        if row["state"] == "pending":
            raise Conflict("记忆版本尚未完成；可运行一致性恢复")
        if row["state"] == "inconsistent":
            raise ServiceUnavailable("记忆版本已标记为不一致；已保留现场")
        result = {
            "id": row[spec["parent_column"]],
            "persona_id": row["persona_id"],
            "revision_id": row["id"],
            "revision_no": row["revision_no"],
            "title": row["title"],
            "status": row["entity_status"],
            "revision_state": row["state"],
            "sha256": row["sha256"],
            "created_at": row["created_at"],
            "markdown": _read_revision_file(settings, row),
            "sources": _revision_sources(conn, kind, revision_id),
        }
        return result
    finally:
        conn.close()


def read_memory(settings: Settings, memory_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT m.id,m.current_revision_id,r.state AS revision_state FROM daily_memories m "
            "LEFT JOIN daily_memory_revisions r ON r.id=m.current_revision_id "
            "WHERE m.id=? AND m.status IN ('active','archived')", (memory_id,)
        ).fetchone()
        if row is None or row["current_revision_id"] is None:
            raise NotFound("正式记忆不存在")
        if row["revision_state"] != "current":
            raise ServiceUnavailable("正式记忆版本指针不一致；已保留现场")
        revision_id = str(row["current_revision_id"])
        links = conn.execute(
            "SELECT card.id,card.current_revision_id,revision.state AS revision_state "
            "FROM daily_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE link.memory_id=? AND card.status='active' "
            "AND card.current_revision_id IS NOT NULL AND revision.state='current' "
            "ORDER BY COALESCE((SELECT MAX(event.seq) FROM daily_memory_events event "
            "WHERE event.card_id=card.id AND event.type='daily.emotion_card.revision_committed'),0) DESC,"
            "card.updated_at DESC,card.id DESC LIMIT 1",
            (memory_id,),
        ).fetchone()
        emotion_card_count = int(conn.execute(
            "SELECT COUNT(*) FROM daily_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "WHERE link.memory_id=? AND card.status IN ('active','archived')",
            (memory_id,),
        ).fetchone()[0])
    finally:
        conn.close()
    memory = _get_revision(settings, "memory", revision_id)
    memory["tier"] = "T2" if links else "T1"
    memory["latest_emotion_card"] = (
        _get_revision(settings, "card", str(links["current_revision_id"])) if links else None
    )
    memory["emotion_card_count"] = emotion_card_count
    return memory


def list_memory_emotion_cards(
    settings: Settings, memory_id: str, persona_id: str, *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("心语卡列表范围无效；每次最多读取 5 张")
    conn = connect(settings.db_path)
    try:
        memory = conn.execute(
            "SELECT id FROM daily_memories WHERE id=? AND persona_id=? AND status='active'",
            (memory_id, persona_id),
        ).fetchone()
        if memory is None:
            raise NotFound("当前人格下没有这条可读取的有效记忆")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "WHERE link.memory_id=? AND card.status IN ('active','archived')",
            (memory_id,),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT card.id,card.title,card.card_type,card.status,card.created_at,card.updated_at,"
            "revision.id AS revision_id,revision.revision_no,revision.created_at AS revision_created_at "
            "FROM daily_memory_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE link.memory_id=? AND card.status IN ('active','archived') "
            "AND revision.state='current' "
            "ORDER BY COALESCE((SELECT MAX(event.seq) FROM daily_memory_events event "
            "WHERE event.card_id=card.id AND event.type='daily.emotion_card.revision_committed'),0) DESC,"
            "card.updated_at DESC,card.id DESC LIMIT ? OFFSET ?",
            (memory_id, limit, offset),
        ).fetchall()
        cards = [dict(row) for row in rows]
        return {"memory_id": memory_id, "total_count": total, "offset": offset,
                "limit": limit, "has_more": offset + len(cards) < total, "cards": cards}
    finally:
        conn.close()


def list_emotion_card_revisions(
    settings: Settings, memory_id: str, persona_id: str, card_id: str, *,
    offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("心语卡版本列表范围无效；每次最多读取 5 个版本")
    conn = connect(settings.db_path)
    try:
        owner = conn.execute(
            "SELECT 1 FROM daily_memory_emotion_cards link "
            "JOIN daily_memories memory ON memory.id=link.memory_id "
            "AND memory.persona_id=link.persona_id AND memory.status='active' "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "WHERE link.memory_id=? AND link.card_id=? AND link.persona_id=? "
            "AND card.status IN ('active','archived')",
            (memory_id, card_id, persona_id),
        ).fetchone()
        if owner is None:
            raise NotFound("这张心语卡不属于当前记忆或人格")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_emotion_card_revisions "
            "WHERE card_id=? AND state IN ('current','superseded')", (card_id,),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT id AS revision_id,revision_no,title,state,created_at "
            "FROM daily_emotion_card_revisions WHERE card_id=? AND state IN ('current','superseded') "
            "ORDER BY revision_no DESC LIMIT ? OFFSET ?", (card_id, limit, offset),
        ).fetchall()
        revisions = [dict(row) for row in rows]
        return {"memory_id": memory_id, "card_id": card_id, "total_count": total,
                "offset": offset, "limit": limit, "has_more": offset + len(revisions) < total,
                "revisions": revisions}
    finally:
        conn.close()


def read_memory_emotion_card_revision(
    settings: Settings, memory_id: str, persona_id: str, card_id: str,
    revision_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        revision = conn.execute(
            "SELECT revision.id FROM daily_memory_emotion_cards link "
            "JOIN daily_memories memory ON memory.id=link.memory_id "
            "AND memory.persona_id=link.persona_id AND memory.status='active' "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision ON revision.card_id=card.id "
            "WHERE link.memory_id=? AND link.card_id=? AND link.persona_id=? "
            "AND card.status IN ('active','archived') "
            "AND revision.state IN ('current','superseded') "
            "AND (? IS NULL OR revision.id=?) "
            "ORDER BY CASE WHEN revision.state='current' THEN 0 ELSE 1 END,revision.revision_no DESC LIMIT 1",
            (memory_id, card_id, persona_id, revision_id, revision_id),
        ).fetchone()
        if revision is None:
            raise NotFound("心语卡版本不存在，或不属于当前记忆和人格")
        selected_revision_id = str(revision["id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", selected_revision_id)


def list_topic_emotion_cards(
    settings: Settings, topic_id: str, persona_id: str, *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    """主题摘要挂靠的心语卡目录（标题/版本号，不含正文）。"""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("心语卡列表范围无效；每次最多读取 5 张")
    conn = connect(settings.db_path)
    try:
        topic = conn.execute(
            "SELECT id FROM daily_topics WHERE id=? AND persona_id=?", (topic_id, persona_id),
        ).fetchone()
        if topic is None:
            raise NotFound("当前人格下没有这个主题")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_topic_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "WHERE link.topic_id=? AND card.status IN ('active','archived')",
            (topic_id,),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT card.id,card.title,card.card_type,card.status,card.created_at,card.updated_at,"
            "revision.id AS revision_id,revision.revision_no,revision.created_at AS revision_created_at "
            "FROM daily_topic_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE link.topic_id=? AND card.status IN ('active','archived') "
            "AND revision.state='current' "
            "ORDER BY link.created_at DESC,card.updated_at DESC,card.id DESC LIMIT ? OFFSET ?",
            (topic_id, limit, offset),
        ).fetchall()
        cards = [dict(row) for row in rows]
        return {"topic_id": topic_id, "total_count": total, "offset": offset,
                "limit": limit, "has_more": offset + len(cards) < total, "cards": cards}
    finally:
        conn.close()


def read_topic_emotion_card_revision(
    settings: Settings, topic_id: str, persona_id: str, card_id: str,
    revision_id: str | None = None,
) -> dict[str, Any]:
    """读取挂在主题摘要下的一张心语卡的当前或指定历史版本。"""
    conn = connect(settings.db_path)
    try:
        revision = conn.execute(
            "SELECT revision.id FROM daily_topic_emotion_cards link "
            "JOIN daily_topics topic ON topic.id=link.topic_id AND topic.persona_id=link.persona_id "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision ON revision.card_id=card.id "
            "WHERE link.topic_id=? AND link.card_id=? AND link.persona_id=? "
            "AND card.status IN ('active','archived') "
            "AND revision.state IN ('current','superseded') "
            "AND (? IS NULL OR revision.id=?) "
            "ORDER BY CASE WHEN revision.state='current' THEN 0 ELSE 1 END,"
            "revision.revision_no DESC LIMIT 1",
            (topic_id, card_id, persona_id, revision_id, revision_id),
        ).fetchone()
        if revision is None:
            raise NotFound("心语卡版本不存在，或不属于当前主题和人格")
        selected_revision_id = str(revision["id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", selected_revision_id)


def read_memory_source_messages(
    settings: Settings,
    memory_id: str,
    persona_id: str,
    revision_id: str,
    source_refs: list[int] | None = None,
) -> dict[str, Any]:
    """Read a revision's original messages through short, revision-local refs.

    The model sees integer refs rather than stable database IDs. The host maps
    them back to immutable SQL source links and enforces persona ownership.
    ``source_refs=None`` returns only the small index; a supplied list reads
    just those original messages.
    """
    conn = connect(settings.db_path)
    try:
        revision = conn.execute(
            "SELECT r.id,r.state FROM daily_memory_revisions r "
            "JOIN daily_memories m ON m.id=r.memory_id AND m.persona_id=r.persona_id "
            "WHERE r.id=? AND r.memory_id=? AND r.persona_id=? AND m.status='active' "
            "AND r.state IN ('current','superseded')",
            (revision_id, memory_id, persona_id),
        ).fetchone()
        if revision is None:
            raise NotFound("人格下的记忆版本不存在或不可读取")

        rows = conn.execute(
            "SELECT src.ordinal,'user' AS role,s.id,s.content,s.attachments,s.created_at,c.title AS conversation_title "
            "FROM daily_memory_sources src "
            "JOIN daily_source_messages s ON s.id=src.source_user_message_id "
            "JOIN daily_conversations c ON c.id=s.conversation_id "
            "WHERE src.memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "UNION ALL "
            "SELECT src.ordinal,'assistant' AS role,m.id,m.content,'[]' AS attachments,m.created_at,c.title AS conversation_title "
            "FROM daily_memory_sources src "
            "JOIN daily_messages m ON m.id=src.source_assistant_message_id "
            "JOIN daily_conversations c ON c.id=m.conversation_id "
            "WHERE src.memory_id=? AND src.revision_id=? AND src.persona_id=? "
            "ORDER BY ordinal",
            (memory_id, revision_id, persona_id, memory_id, revision_id, persona_id),
        ).fetchall()
        indexed = [dict(row) | {"ref": int(row["ordinal"]) + 1} for row in rows]
        if source_refs is None:
            return {
                "memory_id": memory_id,
                "revision_id": revision_id,
                "sources": [
                    {"ref": row["ref"], "role": row["role"], "created_at": row["created_at"]}
                    for row in indexed
                ],
            }
        if (not isinstance(source_refs, list) or not source_refs or len(source_refs) > 20
                or any(type(ref) is not int or ref < 1 for ref in source_refs)
                or len(set(source_refs)) != len(source_refs)):
            raise InvalidRequest("一次最多读取 20 条且不可重复的来源编号")
        by_ref = {row["ref"]: row for row in indexed}
        if any(ref not in by_ref for ref in source_refs):
            raise InvalidRequest("来源编号不属于指定记忆版本")
        selected = [by_ref[ref] for ref in source_refs]
        if sum(len(str(row["content"])) for row in selected) > 60_000:
            raise InvalidRequest("所选原文超过单次读取上限；请缩小来源范围")
        return {
            "memory_id": memory_id,
            "revision_id": revision_id,
            "messages": [
                {
                    "ref": row["ref"], "role": row["role"], "created_at": row["created_at"],
                    "conversation_title": row["conversation_title"], "content": row["content"],
                    "attachments": json.loads(row["attachments"]),
                    # Internal stable ID is used only by the host when creating
                    # a card; callers should strip it before returning to the model.
                    "source_id": row["id"],
                }
                for row in selected
            ],
        }
    finally:
        conn.close()


def list_memories(settings: Settings, persona_id: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
        statuses = ("active", "archived") if include_archived else ("active",)
        placeholders = ",".join("?" for _ in statuses)
        rows = conn.execute(
            f"SELECT id,persona_id,title,tier,memory_kind,status,current_revision_id,created_at,updated_at "
            f"FROM daily_memory_catalog WHERE persona_id=? AND status IN ({placeholders}) "
            "ORDER BY updated_at DESC,id DESC",
            (persona_id, *statuses),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def list_revisions(settings: Settings, kind: Literal["memory", "card"], entity_id: str) -> list[dict[str, Any]]:
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            f"SELECT id,{spec['parent_column']} AS entity_id,persona_id,revision_no,title,"
            "sha256,body_chars,state,created_at FROM " + spec["revision_table"] +
            f" WHERE {spec['parent_column']}=? ORDER BY revision_no DESC",
            (entity_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def read_revision(
    settings: Settings,
    kind: Literal["memory", "card"],
    entity_id: str,
    revision_id: str,
) -> dict[str, Any]:
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            f"SELECT 1 FROM {spec['revision_table']} "
            f"WHERE {spec['parent_column']}=? AND id=? AND state!='pending'",
            (entity_id, revision_id),
        ).fetchone()
        if row is None:
            raise NotFound("记忆版本不存在或尚未完成")
    finally:
        conn.close()
    return _get_revision(settings, kind, revision_id)


def read_emotion_card(settings: Settings, card_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT card.current_revision_id,revision.state AS revision_state "
            "FROM daily_emotion_cards card "
            "LEFT JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE card.id=? AND card.status IN ('active','archived')", (card_id,)
        ).fetchone()
        if row is None or row["current_revision_id"] is None:
            raise NotFound("心语卡片不存在")
        if row["revision_state"] != "current":
            raise ServiceUnavailable("心语卡片版本指针不一致；已保留现场")
        revision_id = str(row["current_revision_id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", revision_id)


def _readonly_connection(settings: Settings) -> sqlite3.Connection:
    """Open SQLite without the write-oriented WAL setup used by ``connect``."""
    conn = sqlite3.connect(f"{settings.db_path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _seal_deletion_impact(
    report: dict[str, Any], *, complete_media_references: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    snapshot = {key: value for key, value in report.items() if key != "operation"}
    if complete_media_references is not None:
        snapshot["media_references"] = complete_media_references
    report["plan_digest"] = canonical_digest(snapshot)
    return report


def deletion_impact(
    settings: Settings, kind: Literal["conversation", "memory", "card"], entity_id: str,
) -> dict[str, Any]:
    """Return dependencies for a future user-confirmed delete; never mutates data.

    Attachment values are opaque references as stored on original user messages. They are
    returned only in this authenticated, explicit preflight response so a caller can show
    exactly which media references would be affected.
    """
    conn = _readonly_connection(settings)
    try:
        if kind == "conversation":
            entity = conn.execute(
                "SELECT id,persona_id,title,archived_at FROM daily_conversations WHERE id=?",
                (entity_id,),
            ).fetchone()
            if entity is None:
                raise NotFound("会话不存在")
            user_rows = conn.execute(
                "SELECT id,attachments FROM daily_source_messages WHERE conversation_id=? ORDER BY created_at,id",
                (entity_id,),
            ).fetchall()
            assistant_rows = conn.execute(
                "SELECT id FROM daily_messages WHERE conversation_id=? ORDER BY created_at,id",
                (entity_id,),
            ).fetchall()
            memory_rows = conn.execute(
                "SELECT DISTINCT src.memory_id FROM daily_memory_sources src "
                "LEFT JOIN daily_source_messages u ON u.id=src.source_user_message_id "
                "LEFT JOIN daily_messages a ON a.id=src.source_assistant_message_id "
                "WHERE u.conversation_id=? OR a.conversation_id=? ORDER BY src.memory_id",
                (entity_id, entity_id),
            ).fetchall()
            card_rows = conn.execute(
                "SELECT DISTINCT src.card_id FROM daily_emotion_card_sources src "
                "LEFT JOIN daily_source_messages u ON u.id=src.source_user_message_id "
                "LEFT JOIN daily_messages a ON a.id=src.source_assistant_message_id "
                "WHERE u.conversation_id=? OR a.conversation_id=? ORDER BY src.card_id",
                (entity_id, entity_id),
            ).fetchall()
            memory_ids = [str(row["memory_id"]) for row in memory_rows]
            card_ids = {str(row["card_id"]) for row in card_rows}
            if memory_ids:
                placeholders = ",".join("?" for _ in memory_ids)
                card_ids.update(str(row[0]) for row in conn.execute(
                    f"SELECT DISTINCT card_id FROM daily_memory_emotion_cards WHERE memory_id IN ({placeholders})",
                    memory_ids,
                ).fetchall())
            attachment_refs: list[dict[str, str]] = []
            complete_attachment_refs: list[dict[str, str]] = []
            malformed_attachment_rows = 0
            total_attachment_refs = 0
            for row in user_rows:
                try:
                    values = json.loads(str(row["attachments"]))
                except (TypeError, json.JSONDecodeError):
                    malformed_attachment_rows += 1
                    continue
                if not isinstance(values, list):
                    malformed_attachment_rows += 1
                    continue
                for value in values:
                    if isinstance(value, str):
                        total_attachment_refs += 1
                        complete_attachment_refs.append({"source_message_id": str(row["id"]), "reference": value})
                        if len(attachment_refs) < 200:
                            attachment_refs.append({"source_message_id": str(row["id"]), "reference": value})
                    else:
                        malformed_attachment_rows += 1
            return _seal_deletion_impact({
                "kind": kind, "id": entity_id, "persona_id": str(entity["persona_id"]),
                "archived": entity["archived_at"] is not None,
                "user_message_count": len(user_rows), "assistant_message_count": len(assistant_rows),
                "source_message_ids": [str(row["id"]) for row in user_rows]
                    + [str(row["id"]) for row in assistant_rows],
                "memory_ids": memory_ids, "emotion_card_ids": sorted(card_ids),
                "media_reference_count": total_attachment_refs,
                "media_references": attachment_refs,
                "media_reference_list_truncated": total_attachment_refs > len(attachment_refs),
                "malformed_attachment_rows": malformed_attachment_rows,
                "operation": "read_only_delete_preflight",
            }, complete_media_references=complete_attachment_refs)

        spec = _ENTITY[kind]
        entity = conn.execute(
            f"SELECT id,persona_id,title,status,current_revision_id FROM {spec['table']} WHERE id=?",
            (entity_id,),
        ).fetchone()
        if entity is None:
            raise NotFound("记忆或心语卡片不存在")
        parent_column = spec["parent_column"]
        source_table = spec["source_table"]
        source_count = int(conn.execute(
            f"SELECT COUNT(*) FROM {source_table} WHERE {parent_column}=?", (entity_id,)
        ).fetchone()[0])
        user_attachment_rows = conn.execute(
            f"SELECT s.id,s.attachments,src.ordinal,src.source_user_message_id,src.source_assistant_message_id "
            f"FROM {source_table} src "
            "JOIN daily_source_messages s ON s.id=src.source_user_message_id "
            f"WHERE src.{parent_column}=?", (entity_id,),
        ).fetchall()
        media_refs: list[dict[str, str]] = []
        complete_media_refs: list[dict[str, str]] = []
        malformed_attachment_rows = 0
        total_media_refs = 0
        for row in user_attachment_rows:
            try:
                values = json.loads(str(row["attachments"]))
            except (TypeError, json.JSONDecodeError):
                malformed_attachment_rows += 1
                continue
            if not isinstance(values, list):
                malformed_attachment_rows += 1
                continue
            for value in values:
                if isinstance(value, str):
                    total_media_refs += 1
                    complete_media_refs.append({"source_message_id": str(row["id"]), "reference": value})
                    if len(media_refs) < 200:
                        media_refs.append({"source_message_id": str(row["id"]), "reference": value})
                else:
                    malformed_attachment_rows += 1

        if kind == "memory":
            related_cards = [dict(row) for row in conn.execute(
                "SELECT c.id,c.title,c.status,"
                "(SELECT COUNT(*) FROM daily_memory_emotion_cards other "
                " WHERE other.card_id=c.id AND other.memory_id<>l.memory_id) AS other_memory_count "
                "FROM daily_memory_emotion_cards l "
                "JOIN daily_emotion_cards c ON c.id=l.card_id WHERE l.memory_id=? ORDER BY c.id",
                (entity_id,),
            ).fetchall()]
            embedding_count = int(conn.execute(
                "SELECT COUNT(*) FROM daily_memory_embeddings WHERE memory_id=?", (entity_id,)
            ).fetchone()[0])
            recall_state_count = int(conn.execute(
                "SELECT COUNT(*) FROM daily_memory_recall_state WHERE memory_id=?", (entity_id,)
            ).fetchone()[0])
            self_awareness_records = [dict(row) for row in conn.execute(
                "SELECT entity.id,entity.title,entity.status,entity.current_revision_id,"
                "COUNT(DISTINCT source.revision_id) AS source_revision_count,"
                "MAX(CASE WHEN source.revision_id=entity.current_revision_id THEN 1 ELSE 0 END) "
                "AS current_revision_uses_t2 "
                "FROM daily_self_awareness_t2_sources source "
                "JOIN daily_self_awareness_revisions revision ON revision.id=source.revision_id "
                "JOIN daily_self_awareness entity ON entity.id=source.self_awareness_id "
                "WHERE source.memory_id=? AND revision.state IN ('current','superseded') "
                "GROUP BY entity.id ORDER BY entity.id",
                (entity_id,),
            ).fetchall()]
            table_names = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            core_memory_guard: dict[str, Any] = {
                "available": False,
                "blocking_references": [],
                "note": "当前数据库尚无 T4 核心记忆关系表",
            }
            required_core_tables = {
                "daily_core_memories", "daily_core_memory_t3_links",
                "daily_self_awareness", "daily_self_awareness_revisions",
                "daily_self_awareness_t2_sources",
            }
            if required_core_tables <= table_names:
                # Count the distinct live T1 memories reachable from each T4's
                # linked T3 current revisions. Deletion is blocked only when this
                # memory is the sole remaining T1 support for a non-deleted T4.
                blocked_core_rows = conn.execute(
                    "WITH t4_support AS ("
                    " SELECT DISTINCT core.id AS core_memory_id,core.persona_id,core.title,core.status,"
                    " memory.id AS memory_id"
                    " FROM daily_core_memories core"
                    " JOIN daily_core_memory_t3_links link ON link.core_memory_id=core.id "
                    "  AND link.persona_id=core.persona_id"
                    " JOIN daily_self_awareness t3 ON t3.id=link.t3_id "
                    "  AND t3.persona_id=link.persona_id AND t3.status<>'deleted'"
                    " JOIN daily_self_awareness_revisions t3_revision"
                    "  ON t3_revision.id=t3.current_revision_id"
                    "  AND t3_revision.self_awareness_id=t3.id AND t3_revision.state='current'"
                    " JOIN daily_self_awareness_t2_sources source"
                    "  ON source.self_awareness_id=t3.id AND source.revision_id=t3_revision.id"
                    " JOIN daily_memories memory ON memory.id=source.memory_id"
                    "  AND memory.persona_id=source.persona_id AND memory.status IN ('active','archived')"
                    " WHERE core.status<>'deleted'"
                    ")"
                    " SELECT core_memory_id,title,status,GROUP_CONCAT(memory_id) AS supporting_t1_ids"
                    " FROM t4_support GROUP BY core_memory_id,title,status"
                    " HAVING COUNT(DISTINCT memory_id)=1 AND MAX(memory_id)=?"
                    " ORDER BY core_memory_id",
                    (entity_id,),
                ).fetchall()
                core_memory_guard = {
                    "available": True,
                    "blocking_references": [
                        {
                            "id": str(row["core_memory_id"]),
                            "title": str(row["title"]),
                            "status": str(row["status"]),
                            "supporting_t1_ids": sorted(set(str(row["supporting_t1_ids"]).split(","))),
                        }
                        for row in blocked_core_rows
                    ],
                }
            dependencies: dict[str, Any] = {
                "emotion_cards": related_cards,
                "embedding_count": embedding_count, "recall_state_count": recall_state_count,
                "self_awareness_records": self_awareness_records,
                "core_memory_guard": core_memory_guard,
            }
        else:
            linked_memories = [dict(row) for row in conn.execute(
                "SELECT m.id,m.title,m.status FROM daily_memory_emotion_cards l "
                "JOIN daily_memories m ON m.id=l.memory_id WHERE l.card_id=? ORDER BY m.id",
                (entity_id,),
            ).fetchall()]
            dependencies = {"linked_memories": linked_memories}

        source_rows = conn.execute(
            f"SELECT ordinal,source_user_message_id,source_assistant_message_id "
            f"FROM {source_table} WHERE {parent_column}=? ORDER BY ordinal", (entity_id,),
        ).fetchall()
        return _seal_deletion_impact({
            "kind": kind, "id": entity_id, "persona_id": str(entity["persona_id"]),
            "title": str(entity["title"]), "status": str(entity["status"]),
            "current_revision_id": entity["current_revision_id"],
            "source_message_count": source_count,
            "media_reference_count": total_media_refs, "media_references": media_refs,
            "media_reference_list_truncated": total_media_refs > len(media_refs),
            "malformed_attachment_rows": malformed_attachment_rows,
            "source_message_ids": [
                str(row["source_user_message_id"] or row["source_assistant_message_id"])
                for row in source_rows
            ],
            "dependencies": dependencies,
            "operation": "read_only_delete_preflight",
        }, complete_media_references=complete_media_refs)
    finally:
        conn.close()


def inspect_store(settings: Settings) -> dict[str, Any]:
    """只读核对 SQL 版本与 Markdown 文件；不覆盖、不删除、不猜写正文。"""
    root = _memory_root(settings)
    conn = _readonly_connection(settings)
    try:
        rows = []
        for kind, spec in _ENTITY.items():
            rows.extend(
                (kind, row)
                for row in conn.execute(
                    f"SELECT r.id,r.{spec['parent_column']} AS entity_id,r.relative_path,r.sha256,r.state,"
                    f"e.status AS entity_status FROM {spec['revision_table']} r "
                    f"JOIN {spec['table']} e ON e.id=r.{spec['parent_column']} ORDER BY r.created_at,r.id"
                ).fetchall()
            )
        table_names = {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if "daily_self_awareness_revisions" in table_names:
            rows.extend(
                ("self_awareness", row)
                for row in conn.execute(
                    "SELECT r.id,r.self_awareness_id AS entity_id,r.relative_path,r.sha256,r.state,"
                    "e.status AS entity_status FROM daily_self_awareness_revisions r "
                    "JOIN daily_self_awareness e ON e.id=r.self_awareness_id ORDER BY r.created_at,r.id"
                ).fetchall()
            )
        if "daily_core_memory_revisions" in table_names:
            rows.extend(
                ("core_memory", row)
                for row in conn.execute(
                    "SELECT r.id,r.core_memory_id AS entity_id,r.relative_path,r.sha256,r.state,"
                    "e.status AS entity_status FROM daily_core_memory_revisions r "
                    "JOIN daily_core_memories e ON e.id=r.core_memory_id ORDER BY r.created_at,r.id"
                ).fetchall()
            )
    finally:
        conn.close()

    known: set[str] = set()
    issues: list[dict[str, Any]] = []
    for kind, row in rows:
        relative = str(row["relative_path"])
        known.add(relative)
        if row["entity_status"] == "deleted" and kind != "core_memory":
            continue
        if row["entity_status"] == "delete_pending":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "delete_pending_recovery"})
            continue
        try:
            path = _resolve_memory_path(root, relative)
            data = path.read_bytes()
        except (OSError, PathSecurityError):
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "missing_or_unsafe_file"})
            continue
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "hash_mismatch"})
        elif row["state"] == "pending":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "pending_recoverable"})
        elif row["state"] == "inconsistent":
            issues.append({"kind": kind, "id": row["entity_id"], "revision_id": row["id"], "state": "marked_inconsistent"})

    conn = _readonly_connection(settings)
    try:
        for row in conn.execute("PRAGMA foreign_key_check").fetchall():
            issues.append({
                "state": "foreign_key_violation",
                "table": row["table"],
                "rowid": row["rowid"],
                "parent": row["parent"],
                "fk_index": row["fkid"],
            })
        for kind, spec in _ENTITY.items():
            for entity in conn.execute(
                f"SELECT id,status,current_revision_id FROM {spec['table']}"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "archived"}:
                        issues.append({"kind": kind, "id": entity["id"], "state": "current_revision_missing"})
                    continue
                revision = next(
                    (row for row_kind, row in rows
                     if row_kind == kind and row["id"] == current_id and row["entity_id"] == entity["id"]),
                    None,
                )
                if entity["status"] != "deleted" and (revision is None or revision["state"] != "current"):
                    issues.append({"kind": kind, "id": entity["id"], "revision_id": current_id, "state": "current_pointer_mismatch"})
        if "daily_self_awareness" in {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}:
            self_awareness_revisions = {str(row["id"]): row for kind, row in rows if kind == "self_awareness"}
            for entity in conn.execute(
                "SELECT id,status,current_revision_id FROM daily_self_awareness"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "inactive"}:
                        issues.append({"kind": "self_awareness", "id": entity["id"], "state": "current_revision_missing"})
                    continue
                revision = self_awareness_revisions.get(str(current_id))
                if entity["status"] not in {"deleted", "delete_pending"} and (
                    revision is None or revision["state"] != "current"
                    or revision["entity_id"] != entity["id"]
                ):
                    issues.append({"kind": "self_awareness", "id": entity["id"],
                                   "revision_id": current_id, "state": "current_pointer_mismatch"})
        if "daily_core_memories" in {str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}:
            core_revisions = {str(row["id"]): row for kind, row in rows if kind == "core_memory"}
            for entity in conn.execute(
                "SELECT id,status,current_revision_id FROM daily_core_memories"
            ).fetchall():
                current_id = entity["current_revision_id"]
                if current_id is None:
                    if entity["status"] in {"active", "archived"}:
                        issues.append({"kind": "core_memory", "id": entity["id"],
                                       "state": "current_revision_missing"})
                    continue
                revision = core_revisions.get(str(current_id))
                if revision is None or revision["state"] != "current" or revision["entity_id"] != entity["id"]:
                    issues.append({"kind": "core_memory", "id": entity["id"],
                                   "revision_id": current_id, "state": "current_pointer_mismatch"})
    finally:
        conn.close()

    if root.is_symlink():
        issues.append({"state": "memory_root_is_symlink"})
    elif root.exists() and not root.is_dir():
        issues.append({"state": "memory_root_not_directory"})
    elif root.exists():
        for path in root.rglob("*"):
            if path.is_symlink():
                issues.append({"state": "unindexed_symlink", "relative_path": path.relative_to(root).as_posix()})
                continue
            if not path.is_file() or (path.suffix != ".md" and not path.name.startswith(".memory.")):
                continue
            try:
                rel = path.relative_to(root).as_posix()
                resolved = _resolve_memory_path(root, rel)
            except (OSError, ValueError, PathSecurityError):
                continue
            if resolved.is_file() and rel not in known:
                issue_state = "unindexed_temp_file" if path.name.startswith(".memory.") else "unindexed_markdown"
                issues.append({"state": issue_state, "relative_path": rel})
    return {"checked_revisions": len(rows), "issues": issues}


def _revision_files_for_delete(settings: Settings, kind: str, entity_id: str) -> list[dict[str, str]]:
    spec = _ENTITY[kind]
    conn = _readonly_connection(settings)
    try:
        rows = conn.execute(
            f"SELECT id,relative_path,sha256 FROM {spec['revision_table']} "
            f"WHERE {spec['parent_column']}=? ORDER BY revision_no,id", (entity_id,),
        ).fetchall()
    finally:
        conn.close()

    files: list[dict[str, str]] = []
    root = _memory_root(settings)
    for row in rows:
        try:
            path = _resolve_memory_path(root, str(row["relative_path"]))
            content = path.read_bytes()
        except (OSError, PathSecurityError) as exc:
            raise Conflict("记忆正文文件缺失或路径不安全；未执行删除") from exc
        if hashlib.sha256(content).hexdigest() != str(row["sha256"]):
            raise Conflict("记忆正文与索引校验值不一致；未执行删除")
        files.append({"revision_id": str(row["id"]), "relative_path": str(row["relative_path"]),
                      "sha256": str(row["sha256"])})
    if not files:
        raise Conflict("记忆没有可校验的正文版本；未执行删除")
    return files


def _finish_memory_delete(settings: Settings, memory_id: str) -> bool:
    """Finish an explicitly requested deletion; missing files mean a prior unlink succeeded."""
    conn = connect(settings.db_path)
    try:
        memory = conn.execute(
            "SELECT persona_id,status FROM daily_memories WHERE id=?", (memory_id,)
        ).fetchone()
        if memory is None or memory["status"] == "deleted":
            return True
        if memory["status"] != "delete_pending":
            return False
        persona_id = str(memory["persona_id"])
        card_ids = [str(row[0]) for row in conn.execute(
            "SELECT card_id FROM daily_memory_emotion_cards WHERE memory_id=? ORDER BY card_id",
            (memory_id,),
        ).fetchall()]
        targets: list[tuple[str, str, list[dict[str, str]]]] = []
        spec = _ENTITY["memory"]
        files = [dict(row) for row in conn.execute(
            f"SELECT id AS revision_id,relative_path,sha256 FROM {spec['revision_table']} "
            f"WHERE {spec['parent_column']}=? ORDER BY revision_no,id", (memory_id,),
        ).fetchall()]
        targets.append(("memory", memory_id, files))
        for card_id in card_ids:
            card = conn.execute(
                "SELECT status FROM daily_emotion_cards WHERE id=?", (card_id,)
            ).fetchone()
            if card is not None and card["status"] == "delete_pending":
                spec = _ENTITY["card"]
                files = [dict(row) for row in conn.execute(
                    f"SELECT id AS revision_id,relative_path,sha256 FROM {spec['revision_table']} "
                    "WHERE card_id=? ORDER BY revision_no,id", (card_id,),
                ).fetchall()]
                targets.append(("card", card_id, files))
    finally:
        conn.close()

    root = _memory_root(settings)
    try:
        for _kind, _entity_id, files in targets:
            for item in files:
                path = _resolve_memory_path(root, item["relative_path"])
                try:
                    content = path.read_bytes()
                except FileNotFoundError:
                    continue
                if hashlib.sha256(content).hexdigest() != item["sha256"]:
                    raise Conflict("删除期间正文发生变化；已保留现场")
                try:
                    path.unlink()
                except FileNotFoundError:
                    continue
    except (OSError, PathSecurityError, Conflict):
        return False

    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            current = conn.execute(
                "SELECT persona_id,status FROM daily_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if current is None or current["status"] == "deleted":
                return True
            if current["status"] != "delete_pending":
                return False

            # Remove only derived/search state. Immutable T0 source references
            # and memory/card source manifests remain.
            conn.execute("DELETE FROM daily_memory_embeddings WHERE memory_id=?", (memory_id,))
            conn.execute("DELETE FROM daily_memory_recall_state WHERE memory_id=?", (memory_id,))

            conn.execute(
                "UPDATE daily_memories SET status='deleted',deleted_at=?,updated_at=? WHERE id=?",
                (now, now, memory_id),
            )
            _event(conn, persona_id=persona_id, memory_id=memory_id,
                   event_type="daily.memory.deleted", payload={"source_records_retained": True})
            for card_id in card_ids:
                card = conn.execute(
                    "SELECT persona_id,status FROM daily_emotion_cards WHERE id=?", (card_id,)
                ).fetchone()
                if card is None or card["status"] not in {"delete_pending", "deleted"}:
                    continue
                conn.execute(
                    "UPDATE daily_emotion_cards SET status='deleted',deleted_at=?,updated_at=? WHERE id=?",
                    (now, now, card_id),
                )
                _event(conn, persona_id=str(card["persona_id"]), card_id=card_id,
                       event_type="daily.emotion_card.deleted",
                       payload={"cascade_from_memory_id": memory_id, "source_records_retained": True})
    finally:
        conn.close()
    return True


def delete_memory(settings: Settings, memory_id: str, plan_digest: str) -> dict[str, Any]:
    """Delete one T1 body and its attached emotion cards while retaining T0 sources."""
    conn = connect(settings.db_path)
    try:
        entity = conn.execute(
            "SELECT persona_id,status FROM daily_memories WHERE id=?", (memory_id,)
        ).fetchone()
        if entity is None:
            raise NotFound("正式记忆不存在")
        if entity["status"] == "deleted":
            return {"memory_id": memory_id, "status": "deleted", "already_deleted": True}
        if entity["status"] == "delete_pending":
            if not _finish_memory_delete(settings, memory_id):
                raise ServiceUnavailable("记忆删除仍待恢复；原文引用已保留")
            return {"memory_id": memory_id, "status": "deleted", "resumed": True}
        if entity["status"] not in {"active", "archived"}:
            raise Conflict("当前记忆状态不允许删除")
    finally:
        conn.close()

    report = deletion_impact(settings, "memory", memory_id)
    if not plan_digest or plan_digest != report["plan_digest"]:
        raise Conflict("删除依赖已变化，请重新检查后再确认", detail={"current_plan_digest": report["plan_digest"]})
    if report["dependencies"]["core_memory_guard"]["blocking_references"]:
        raise Conflict("核心记忆仍依赖此记忆；请先处理核心记忆")

    card_ids = [str(card["id"]) for card in report["dependencies"]["emotion_cards"]]
    self_awareness_ids = [str(item["id"]) for item in report["dependencies"].get("self_awareness_records", [])]
    # File validation is deliberately outside BEGIN IMMEDIATE; inside it we
    # compare immutable revision metadata again before registering deletion.
    memory_files = _revision_files_for_delete(settings, "memory", memory_id)
    card_files = {card_id: _revision_files_for_delete(settings, "card", card_id) for card_id in card_ids}
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            fresh_report = deletion_impact(settings, "memory", memory_id)
            if fresh_report["plan_digest"] != plan_digest:
                raise Conflict("删除依赖已变化，请重新检查后再确认",
                               detail={"current_plan_digest": fresh_report["plan_digest"]})
            for kind, entity_id, expected in [("memory", memory_id, memory_files)] + [
                    ("card", card_id, card_files[card_id]) for card_id in card_ids]:
                spec = _ENTITY[kind]
                current_files = [dict(row) for row in conn.execute(
                    f"SELECT id AS revision_id,relative_path,sha256 FROM {spec['revision_table']} "
                    f"WHERE {spec['parent_column']}=? ORDER BY revision_no,id", (entity_id,))]
                if current_files != expected:
                    raise Conflict("正文版本已变化，请重新检查删除依赖")
            current = conn.execute(
                "SELECT persona_id,status FROM daily_memories WHERE id=?", (memory_id,)
            ).fetchone()
            if current is None or current["status"] not in {"active", "archived"}:
                raise Conflict("记忆状态已变化，请重新检查删除依赖")
            conn.execute(
                "UPDATE daily_memories SET status='delete_pending',delete_requested_at=?,updated_at=? WHERE id=?",
                (now, now, memory_id),
            )
            _event(conn, persona_id=str(current["persona_id"]), memory_id=memory_id,
                   event_type="daily.memory.delete_requested",
                   payload={"plan_digest": plan_digest, "revision_count": len(memory_files),
                            "emotion_card_count": len(card_ids)})
            for card_id in card_ids:
                card = conn.execute(
                    "SELECT persona_id,status FROM daily_emotion_cards WHERE id=?", (card_id,)
                ).fetchone()
                if card is None or card["status"] not in {"active", "archived"}:
                    raise Conflict("关联心语卡状态已变化，请重新检查删除依赖")
                conn.execute(
                    "UPDATE daily_emotion_cards SET status='delete_pending',delete_requested_at=?,updated_at=? WHERE id=?",
                    (now, now, card_id),
                )
                _event(conn, persona_id=str(card["persona_id"]), card_id=card_id,
                       event_type="daily.emotion_card.delete_requested",
                       payload={"cascade_from_memory_id": memory_id,
                                "revision_count": len(card_files[card_id])})
    finally:
        conn.close()

    if not _finish_memory_delete(settings, memory_id):
        raise ServiceUnavailable("删除已登记，正文文件清理待恢复；原文引用保持不动")
    return {"memory_id": memory_id, "status": "deleted", "deleted_emotion_card_ids": card_ids,
            "source_records_retained": True,
            "retained_self_awareness_ids": self_awareness_ids}


def recover_pending_deletions(settings: Settings) -> dict[str, Any]:
    """Resume user-confirmed deletions; never delete files whose saved hash differs."""
    conn = connect(settings.db_path)
    try:
        pending = [str(row[0]) for row in conn.execute(
            "SELECT id FROM daily_memories WHERE status='delete_pending' ORDER BY delete_requested_at,id"
        ).fetchall()]
    finally:
        conn.close()
    completed: list[str] = []
    blocked: list[str] = []
    for memory_id in pending:
        if _finish_memory_delete(settings, memory_id):
            completed.append(memory_id)
        else:
            blocked.append(memory_id)
    return {"completed_memory_ids": completed, "blocked_memory_ids": blocked}


def recover_pending(settings: Settings) -> list[str]:
    """仅将 SHA-256 完全匹配的 pending 版本提交为当前版本；异常现场原样保留。"""
    conn = connect(settings.db_path)
    try:
        pending = []
        for kind, spec in _ENTITY.items():
            pending.extend(
                (kind, row)
                for row in conn.execute(
                    f"SELECT id,{spec['parent_column']} AS entity_id,relative_path,sha256 "
                    f"FROM {spec['revision_table']} WHERE state='pending' ORDER BY created_at,id"
                ).fetchall()
            )
    finally:
        conn.close()

    recovered: list[str] = []
    root = _memory_root(settings)
    for kind, row in pending:
        try:
            path = _resolve_memory_path(root, row["relative_path"])
            data = path.read_bytes()
        except (OSError, PathSecurityError):
            continue
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            continue
        spec = _ENTITY[kind]
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                _finalize(conn, kind, row["entity_id"], row["id"])
                entity_field = "memory_id" if kind == "memory" else "card_id"
                revision_field = "memory_revision_id" if kind == "memory" else "card_revision_id"
                entity = conn.execute(f"SELECT persona_id FROM {spec['table']} WHERE id=?", (row["entity_id"],)).fetchone()
                _event(
                    conn,
                    persona_id=entity["persona_id"],
                    event_type=f"{spec['event_prefix']}.recovered",
                    payload={"sha256_verified": True},
                    **{entity_field: row["entity_id"], revision_field: row["id"]},
                )
            recovered.append(str(row["id"]))
        finally:
            conn.close()
    return recovered


def read_revision_body(
    settings: Settings, persona_id: str, revision_id: str,
) -> dict[str, Any]:
    """读某个 revision 的正文（材料判定与只读面板用）。

    只返回「仍是该记忆当前版本」的正文：换版之后旧 revision 的文本已经不代表
    这条记忆，拿它判出来的归属会挂在一个过期版本上。要读历史版本请走
    ``read_memory_source_messages``（它显式允许 superseded，用于追溯 T0）。
    """
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT r.id,r.memory_id,r.state,r.relative_path,r.sha256,r.body_chars,"
            "m.status AS memory_status,m.current_revision_id,r.title AS title "
            "FROM daily_memory_revisions r "
            "JOIN daily_memories m ON m.id=r.memory_id AND m.persona_id=r.persona_id "
            "WHERE r.id=? AND r.persona_id=?",
            (revision_id, persona_id),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise NotFound("记忆版本不存在或不属于该人格")
    if str(row["memory_status"]) != "active":
        raise Conflict("记忆已不在有效状态；不能作为材料")
    if str(row["state"]) != "current" or str(row["current_revision_id"] or "") != revision_id:
        raise Conflict("该记忆版本已被新版本替代；不再参与判定")
    return {
        "revision_id": revision_id,
        "memory_id": str(row["memory_id"]),
        "title": str(row["title"]),
        "body": _read_revision_file(settings, row),
        "sha256": str(row["sha256"]),
        "body_chars": int(row["body_chars"]),
    }
