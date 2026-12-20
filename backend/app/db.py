"""SQLite连接、只读版本拒绝与显式事务边界。

连接使用自动提交模式，由BEGIN IMMEDIATE串行化写入，配WAL和busy_timeout。
空库按schema.sql创建完整基线；版本匹配时幂等重放声明，其他版本在只读
身份核验阶段拒绝，不把启动当作升级入口。

升级必须显式执行对应scripts/upgrade_v*.py。v132→v133采用已核范围的
一致性快照导入／重置并保留源库，见scripts/upgrade_v133.py及部署文档；
已发布迁移和冻结结构保持原文，恢复时须配对当时的代码与数据库版本。
"""

from __future__ import annotations

import sqlite3
import logging
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
# 当前完整基线；132→133显式快照导入，不自动改运行库。
SCHEMA_VERSION = "146"

BUSY_TIMEOUT_MS = 5000


def connect(db_path: Path) -> sqlite3.Connection:
    """打开一个配置好的连接。调用方负责 close。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,  # 手动事务
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务。异常回滚，正常提交。

    不可嵌套——SQLite 不支持嵌套事务，调用方若已在事务中应直接复用连接。
    """
    caller = traceback.extract_stack(limit=3)[0]
    started = time.monotonic()
    exec_started: float | None = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        exec_started = time.monotonic()
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        finished = time.monotonic()
        elapsed_ms = (finished - started) * 1000
        if exec_started is None:
            lock_wait_ms = elapsed_ms
            exec_ms = 0.0
        else:
            lock_wait_ms = (exec_started - started) * 1000
            exec_ms = (finished - exec_started) * 1000
        if elapsed_ms > 200:
            logging.getLogger("aevora.db").warning(
                "slow transaction %.1f ms (lock_wait=%.1f ms, exec=%.1f ms) at %s:%s (%s)",
                elapsed_ms, lock_wait_ms, exec_ms,
                caller.filename, caller.lineno, caller.name,
            )


def _reject_old_database(conn: sqlite3.Connection) -> None:
    """识别并拒绝版本不匹配的数据库，按"库旧"与"库新"两个方向给不同指引。"""
    tables = {
        str(row["name"]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "meta" in tables:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            raise RuntimeError(
                "数据库存在 meta 表但没有 schema_version 记录，无法识别其来源；"
                "拒绝自动初始化。请确认这是 Aevora 的数据库文件。"
            )
        version = str(row["value"])
        current = str(SCHEMA_VERSION)
        if version != current:
            # 版本号是纯数字序列，必须按数值比较：字符串比较会让 "99" > "122"。
            try:
                database_is_newer = int(version) > int(current)
            except ValueError:
                database_is_newer = False
            if database_is_newer:
                # 回退场景：库比程序新。此时照"用旧版本程序打开"的思路走会
                # 越走越远（old-memory-pipeline-final 停在 schema 22），必须先纠正方向。
                raise RuntimeError(
                    f"数据库 schema 是 v{version}，比当前程序支持的 v{current} 更新。"
                    "这说明代码被回退到了旧版本，而库已经迁移过。"
                    "请换回与库匹配的新版本代码；如果确实要回退，"
                    "须先恢复该版本对应的数据库备份再启动，"
                    "不要用旧程序直接打开已经迁移过的新库。"
                )
            raise RuntimeError(
                f"这是旧版 Aevora 数据库（schema v{version}），当前程序要求 v{current}。"
                "程序不会静默改写旧库结构：请先按部署文档完成对应迁移再启动。"
                "若这个库来自 2025 年的旧记忆生产链路（两阶段事件整理、暂存/补读、"
                "日结、日记、欲望账本等），那条链路已在当前版本整体移除，旧库不再受支持，"
                "请另用一个空目录/空文件启动新库，旧库改用旧版本程序"
                "（Git 标签 old-memory-pipeline-final）读取或导出需要保留的数据。"
            )
        return
    if tables - {"sqlite_sequence"}:
        raise RuntimeError(
            "目标数据库不是空的（已存在其他表），也不是 Aevora 的受支持版本；"
            "拒绝自动初始化。请指定一个新的空数据库路径。"
        )


def _open_readonly(db_path: Path) -> sqlite3.Connection | None:
    """只读打开现有库做身份核验；文件不存在或为零字节空文件则返回 None。

    关键约束：这个连接绝不写入库文件——不设 journal_mode、不碰任何 PRAGMA
    写操作。被拒绝的旧库必须保持原样（包括日志模式），"拒绝且不改写"
    才能成立。
    """
    if not db_path.exists() or db_path.stat().st_size == 0:
        return None
    uri = "file:" + quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    """幂等初始化：空库按基线建表；受支持的库重放基线；旧库明确拒绝。

    身份核验先行且只读：在确认数据库可用之前，绝不写入库文件（连
    journal_mode 都不动）。确认可用后才打开写连接；建表与版本标记在
    同一个事务内完成，中途失败整体回滚，不留半成品库。
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ro = _open_readonly(db_path)
    if ro is not None:
        try:
            _reject_old_database(ro)
        finally:
            ro.close()
    conn = connect(db_path)
    try:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        # 版本标记与建表同事务原子完成。SCHEMA_VERSION 是代码常量，可安全内插。
        version_stamp = (
            "INSERT INTO meta (key, value, updated_at) "
            f"VALUES ('schema_version', '{SCHEMA_VERSION}', datetime('now')) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at;"
        )
        try:
            conn.executescript(
                "BEGIN IMMEDIATE;\n" + schema_sql + "\n" + version_stamp + "\nCOMMIT;"
            )
        except BaseException:
            # executescript 不会替我们回滚：失败时事务仍处于打开状态，
            # 必须显式回滚，否则半成品表会残留在库文件里。
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])
