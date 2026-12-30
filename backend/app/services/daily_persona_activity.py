"""人格活动总开关。持久队列用领取事务，跨事务操作用进程退出自动释放的共享锁。"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import inspect
import os
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from datetime import timedelta
from functools import wraps
from pathlib import Path

from ..clock import iso_utc, utcnow
from ..db import connect, tx
from ..errors import Conflict, NotFound

PREFIX = "persona_paused:"
KINDS = {
    "chat": "对话或工具执行", "wake": "自主唤醒", "distill": "记忆整理",
    "night": "夜间巩固", "review": "认知整理", "reading": "读书室活动",
    "image": "图片生成", "approval": "工具确认", "index": "召回索引", "profile": "用户资料维护",
}
# 资料维护按来源人格归属，独立的全局初始化没有主人格。
PROFILE_OWNER = """COALESCE(
    (SELECT c.persona_id FROM daily_source_messages m JOIN daily_conversations c ON c.id=m.conversation_id
     WHERE m.id=j.source_id),
    (SELECT d.persona_id FROM daily_distillations d WHERE d.id=j.batch_id)
)"""
OWNER_SQL = {
    "conversation_id": "SELECT persona_id FROM daily_conversations WHERE id=?",
    "space_id": "SELECT persona_id FROM reading_spaces WHERE id=?",
    "highlight_id": "SELECT s.persona_id FROM reading_highlights h JOIN reading_spaces s ON s.id=h.space_id WHERE h.id=?",
    "approval_id": "SELECT persona_id FROM daily_tool_approvals WHERE id=?",
}


def enabled(conn, pid):
    return not conn.execute("SELECT 1 FROM meta WHERE key=?", (PREFIX + pid,)).fetchone()


def require_enabled(conn, pid):
    if not enabled(conn, pid):
        raise Conflict("该人格已暂停，请在聊天设置中恢复运行。", detail={"code_hint": "persona_paused"})


def _lock(stack, settings, pid, kind, exclusive):
    # API 和 Worker 使用同一数据库目录。锁文件永不替换或删除，避免出现两个锁 inode。
    db = Path(settings.db_path).resolve()
    key = hashlib.sha256(pid.encode()).hexdigest()
    path = db.with_name(f".{db.name}.activity-{key}-{kind}")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def register_tx(stack, conn, settings, pid, kind):
    """沿用领取事务的连接，不在领取和派发之间增加异步等待点。"""
    if kind not in KINDS:
        raise ValueError(kind)
    require_enabled(conn, pid)
    if not _lock(stack, settings, pid, kind, False):
        raise Conflict("人格正在切换运行状态，请稍后再试。")


@contextmanager
def activity(settings, pid, kind):
    """先持共享锁再读状态，覆盖整段操作；后台轮询遇到暂停直接跳过。"""
    if kind not in KINDS:
        raise ValueError(kind)
    with ExitStack() as stack:
        allowed = _lock(stack, settings, pid, kind, False)
        if allowed:
            with closing(connect(settings.db_path)) as conn:
                allowed = enabled(conn, pid)
        yield allowed


def _owner_id(settings, owner, value):
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute(OWNER_SQL[owner], (value,)).fetchone()
        return row[0] if row else None


def _require_active(settings, pid):
    with closing(connect(settings.db_path)) as conn:
        require_enabled(conn, pid)


@asynccontextmanager
async def async_activity(settings, pid, kind):
    """异步入口不在事件循环中读 SQLite。锁由调用方持有，取消也会释放。"""
    if kind not in KINDS:
        raise ValueError(kind)
    with ExitStack() as stack:
        if pid:
            if not _lock(stack, settings, pid, kind, False):
                raise Conflict("人格正在切换运行状态，请稍后再试。")
            await asyncio.to_thread(_require_active, settings, pid)
        yield


def guarded(kind, owner="persona_id"):
    """覆盖同步服务和异步回合。按具名入参解析归属，不依赖位置参数顺序。"""
    def decorate(fn):
        signature = inspect.signature(fn)
        if owner not in signature.parameters:
            raise ValueError(owner)

        def arguments(args, kwargs):
            params = signature.bind(*args, **kwargs).arguments
            return params["settings"], params[owner]

        @wraps(fn)
        def sync_call(*args, **kwargs):
            settings, value = arguments(args, kwargs)
            pid = value if owner == "persona_id" else _owner_id(settings, owner, value)
            if not pid:  # 个人独读空间或对象不存在，原入口继续校验权限和归属
                return fn(*args, **kwargs)
            with activity(settings, pid, kind) as allowed:
                if not allowed:
                    raise Conflict("该人格已暂停或正在切换状态，请在聊天设置中确认。",
                                   detail={"code_hint": "persona_paused"})
                return fn(*args, **kwargs)

        @wraps(fn)
        async def async_call(*args, **kwargs):
            settings, value = arguments(args, kwargs)
            pid = value if owner == "persona_id" else await asyncio.to_thread(_owner_id, settings, owner, value)
            async with async_activity(settings, pid, kind):
                return await fn(*args, **kwargs)

        return async_call if inspect.iscoroutinefunction(fn) else sync_call
    return decorate


def _busy(conn, stack, settings, pid):
    busy = {label for kind, label in KINDS.items() if not _lock(stack, settings, pid, kind, True)}
    if KINDS["reading"] not in busy:
        # 已取得阅读独占锁。即使 Worker 未运行，过期任务也不能永久阻塞暂停。
        from . import reading_organize_jobs as jobs
        jobs.recover_tx(conn, iso_utc(utcnow() - timedelta(seconds=jobs.LEASE_SECONDS)), persona_id=pid)
    queries = {
        "人格工作室": "SELECT 1 FROM studio_turns WHERE persona_id=? AND status IN ('queued','running')",
        "召回索引": "SELECT 1 FROM daily_recall_index_jobs WHERE persona_id=? AND status='running'",
        "用户资料维护": f"SELECT 1 FROM daily_user_profile_jobs j WHERE j.status='running' AND {PROFILE_OWNER}=?",
        "读书室活动": """SELECT 1 FROM reading_organize_jobs j JOIN reading_spaces s ON s.id=j.space_id
                         WHERE s.persona_id=? AND j.status='running'""",
        "对话或工具执行": """SELECT 1 FROM daily_turns t JOIN daily_conversations c ON c.id=t.conversation_id
                            WHERE c.persona_id=? AND t.status='pending'""",
    }
    for label, sql in queries.items():
        if conn.execute(sql + " LIMIT 1", (pid,)).fetchone():
            busy.add(label)
    return sorted(busy)


def _skip_overdue(conn, pid, now):
    from .daily_autonomy_wakeups import compute_next_wake_at
    stamp = iso_utc(now)
    rows = conn.execute("SELECT * FROM daily_self_wakeups WHERE persona_id=? AND status='scheduled' "
                        "AND next_wake_at<=?", (pid, stamp)).fetchall()
    for row in rows:
        if row["repeat_kind"] == "once":
            conn.execute("UPDATE daily_self_wakeups SET status='cancelled', cancelled_at=?, updated_at=? WHERE id=?",
                         (stamp, stamp, row["id"]))
        else:
            due = compute_next_wake_at(row["repeat_kind"], now=now, tz_name=row["timezone"],
                                       local_time=row["local_time"], weekday=row["weekday"])
            conn.execute("UPDATE daily_self_wakeups SET next_wake_at=?, updated_at=? WHERE id=?",
                         (iso_utc(due), stamp, row["id"]))


def set_enabled(settings, persona_id, active):
    # 独占锁持有至 COMMIT 之后。队列领取与暂停都在 BEGIN IMMEDIATE 中检查。
    with ExitStack() as stack, closing(connect(settings.db_path)) as conn, tx(conn):
        if not conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,)).fetchone():
            raise NotFound("未找到该人格")
        key = PREFIX + persona_id
        if active != enabled(conn, persona_id):
            now = utcnow()
            if active:
                _skip_overdue(conn, persona_id, now)
                conn.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                busy = _busy(conn, stack, settings, persona_id)
                if busy:
                    raise Conflict("暂时无法暂停，正在进行" + "、".join(busy) + "。请等活动结束后重试。",
                                   detail={"code_hint": "persona_busy", "activities": busy})
                conn.execute("INSERT INTO meta(key,value,updated_at) VALUES (?,'1',?)", (key, iso_utc(now)))
    return {"persona_id": persona_id, "activity_enabled": active}
