"""SQLite 连接与事务。

关键决定：
1. ``isolation_level=None``（自动提交模式）+ 显式 ``BEGIN IMMEDIATE``。
   这样事务边界完全由我们控制，不会出现 sqlite3 模块的隐式事务把
   "读-判断-写"悄悄拆开的问题。
2. ``BEGIN IMMEDIATE`` 而非 ``BEGIN``：立即拿写锁，让并发的 API 请求与
   Worker 在事务开始时就串行化，避免升级锁时死等。
3. WAL + busy_timeout：多进程（API / Worker）共享同一库的前提。

Schema 基线（2026-11-01）：旧记忆生产链路移除后，``schema.sql`` 是一份
**完整、无迁移区段**的干净基线。本模块只负责"初始化"，不做就地升级：

- 空库 → 按基线建表，写入 ``schema_version``（见 ``SCHEMA_VERSION``）；
- 版本已等于 ``SCHEMA_VERSION`` → 幂等重放基线（``CREATE ... IF NOT EXISTS``），无副作用；
- 其他任何旧库（v1–v22 或无法识别）→ **明确拒绝打开**并说明原因，
  绝不静默改写。旧实现与旧库读法见 Git 标签 ``old-memory-pipeline-final``。

**升级不是本模块的职责**。相邻版本用独立脚本显式执行，各自核验来源版本、只追加
新结构、幂等可重放，失败整笔回滚：v102→v103 见 ``scripts/upgrade_v103.py``（只建
三张材料池新表），v103→v104 见 ``scripts/upgrade_v104.py``（只给
``daily_material_pool`` 追加 ``blocked_refs``），v104→v105 见
``scripts/upgrade_v105.py``（主题摘要与候选综合六张表 + ``daily_topics`` 三个受阻/恢复标记），
v105→v106 见 ``scripts/upgrade_v106.py``（轮次账本 ``daily_topic_rounds`` 与人工操作留痕
``daily_topic_manual_ops`` 两张表，无列变更、无回填），v106→v107 见
``scripts/upgrade_v107.py``（重建 ``daily_topic_synthesis_runs`` /
``daily_topic_rounds`` 放宽写死的 CHECK 并加 ``kind`` / ``base_revision_id``，
新增覆盖检查两张表，``daily_topic_digest_sources`` 加 ``carried_from_revision_id``），
v107→v108 见 ``scripts/upgrade_v108.py``（重建 ``daily_topic_synthesis_runs``：
``status`` 加 ``coverage_ready``、加 ``coverage_attempts``，并让"一个主题同时
只有一个活任务"的部分唯一索引把 ``coverage_ready`` 也管上），v108→v109 见
``scripts/upgrade_v109.py``（再重建一次同一张表：``status`` 加 ``synthesizing``、
加 ``synthesis_attempts``，部分唯一索引把 ``synthesizing`` 也管上）。
把升级塞进 ``init_db`` 会让"打开库"变成一件可能改结构的事，那样拒绝旧库的承诺就失效了。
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
# 干净基线版本。v101 起加入批次蒸馏（T0→批次 T1→上下文替换）；
# v102：蒸馏租约持有者身份（conversations.distill_owner / distillations.owner_token）、
# 批次 staged 可恢复状态、冻结范围含内容哈希。
# v103：主题材料池第一步——daily_topics / daily_material_pool /
# daily_material_judgements 三张表（只登记、判定、只读查看；无处理结果与摘要）。
# v104：材料池区分「尚未送出」与「容量阻塞」——daily_material_pool.blocked_refs。
# v105：第二步——主题摘要（digests / digest_revisions / digest_sources）、
# 按目标处理结果（dispositions）、综合运行（synthesis_runs）、轮次成员
# （round_materials），另给 daily_topics 加 synthesis_blocked_at / _reason / _resumed_at。
# 与旧版 v1–v22 序列断开：见到旧值一律拒绝，不做就地升级。
# 从 v102 升到 v103 用 ``scripts/upgrade_v103.py``，v103 升到 v104 用
# ``scripts/upgrade_v104.py``，v104 升到 v105 用 ``scripts/upgrade_v105.py``，
# v105 升到 v106 用 ``scripts/upgrade_v106.py``（各自显式、幂等、只追加）。
# v107：已有摘要的增量更新——重建 runs / rounds 两张表（CHECK 写死取值，只能重建）
# 加 `kind` 与 `base_revision_id`，新增覆盖检查两张表，来源表加沿革列。
# 这一版起"重建"成为升级手段，所以迁移验收不比对 DDL 文本，改验数据保全 /
# 结构约束一致 / 失败回滚 / 重复执行幂等。
# v108：更新任务领取与覆盖检查——runs.status 加 `coverage_ready`（覆盖跑完、
# 等综合接手），加 `coverage_attempts`，部分唯一索引把 `coverage_ready` 一并管上。
# 加取值只能重建（SQLite 改不了 CHECK），做法与 v107 同。
# v109：综合与提交——runs.status 再加 `synthesizing`（覆盖证据已核过、正在调大模型，
# 与"覆盖跑完等接手"分开），加 `synthesis_attempts`（综合失败单独数，不与覆盖混）。
# v110：召回底座（docs/26）——纯加表：四张索引表（段落 / 向量 / 任务 /
# 同轮预留状态），权威数据零改动。v109→v110 见 ``scripts/upgrade_v110.py``。
# v111：认知层批次一——心语卡挂靠重定义（card_type / 主题挂靠）、T3 加 origin /
# review_miss_count / resolved_*、chat 渠道对话原文出处、T3↔T3 连线表。
# v112：月度认知整理——批次 run / 决策 items / 到期状态三张表（纯增量）。
# v110→v111 见 ``scripts/upgrade_v111.py``，v111→v112 见 ``scripts/upgrade_v112.py``。
# v116：上下文组合批次一——日常区四张新表（附件资源 / 消息附件关联 /
# 回合执行尝试 / 回合上下文记录），纯增量。v115→v116 见 ``scripts/upgrade_v116.py``。
# v117：上下文组合批次二——daily_turns 加 topic_ids（@主题显式选择）。
# v116→v117 见 ``scripts/upgrade_v117.py``。
# v119：阶段三前置修正 v2——daily_conversations / daily_distillations 的
# retain_count CHECK 上限 100 → 500（两表重建，列不变）。v118→v119 见
# ``scripts/upgrade_v119.py``。
# v120：作业逐次领取 lease_token 与租约到期索引；显式升级见 scripts/upgrade_v120.py。
# v121：stdio runtime_manifest 只保存 env_ref/env_keys；显式迁移见 upgrade_v121.py。
# v122：日常聊天专用流快照／事件；显式升级见 scripts/upgrade_v122.py。
# v123：全局记忆提示词的当前版与上一版；显式升级见 scripts/upgrade_v123.py。
# v124: owner notification inbox; explicit v123 -> v124 migration, no historical reply backfill.
SCHEMA_VERSION = "124"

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
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        elapsed_ms = (time.monotonic() - started) * 1000
        if elapsed_ms > 200:
            logging.getLogger("aevora.db").warning(
                "slow transaction %.1f ms at %s:%s (%s)", elapsed_ms,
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
