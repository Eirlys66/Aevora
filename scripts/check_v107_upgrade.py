#!/usr/bin/env python3
"""在一个隔离副本上跑 v107 迁移，并打印"升级前 / 升级后"的逐表对照。

只读 + 升级，不碰任何服务；副本由调用方先建好。
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

import upgrade_v107  # noqa: E402


def counts(db: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db))
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name LIKE 'daily_%' ORDER BY name"
        )]
        return {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in tables}
    finally:
        conn.close()


def main() -> int:
    db = Path(sys.argv[1]).expanduser().resolve()
    before = counts(db)
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        runs_print = upgrade_v107._fingerprint(
            conn, "daily_topic_synthesis_runs", upgrade_v107.RUNS_OLD_COLUMNS
        )
        rounds_print = upgrade_v107._fingerprint(
            conn, "daily_topic_rounds", upgrade_v107.ROUNDS_OLD_COLUMNS
        )
        runs_before = [dict(row) for row in conn.execute(
            "SELECT id,round_no,attempt_no,status,artifact_decision,"
            " length(artifact_body) AS body_chars, result_digest_revision_id"
            " FROM daily_topic_synthesis_runs ORDER BY started_at"
        )]
        rounds_before = [dict(row) for row in conn.execute(
            "SELECT round_no,close_reason,member_count,opened_op_id FROM daily_topic_rounds"
            " ORDER BY round_no"
        )]
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()

    print(f"库：{db}")
    print(f"升级前 schema：v{version}")
    print(f"升级前：runs {len(runs_before)} 行（产物正文合计 "
          f"{sum(row['body_chars'] or 0 for row in runs_before)} 字）、"
          f"rounds {len(rounds_before)} 行")
    for row in rounds_before:
        print(f"  第 {row['round_no']} 轮　{row['close_reason']}　成员 {row['member_count']}"
              f"　opened_op={row['opened_op_id']}")

    code = upgrade_v107.upgrade(db)
    print(f"upgrade 退出码：{code}")

    after = counts(db)
    changed = {name: (before[name], after.get(name)) for name in before
               if after.get(name) != before[name]}
    new_tables = sorted(set(after) - set(before))
    print("\n逐表行数：")
    for name in sorted(before):
        mark = "← 变了" if name in changed else ""
        print(f"  {name:36s} {before[name]:5d} → {after.get(name):5d} {mark}")
    if new_tables:
        print(f"新增表：{', '.join(new_tables)}（行数 "
              f"{', '.join(str(after[name]) for name in new_tables)}）")
    if changed:
        print(f"⚠️ 有表行数变化：{changed}")
        return 1

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        runs_after = upgrade_v107._fingerprint(
            conn, "daily_topic_synthesis_runs", upgrade_v107.RUNS_OLD_COLUMNS
        )
        rounds_after = upgrade_v107._fingerprint(
            conn, "daily_topic_rounds", upgrade_v107.ROUNDS_OLD_COLUMNS
        )
        print(f"\n原有列指纹：runs {'一致' if runs_after == runs_print else '不一致'}"
              f"　rounds {'一致' if rounds_after == rounds_print else '不一致'}")
        rows = [dict(row) for row in conn.execute(
            "SELECT id,kind,base_revision_id,status,artifact_decision,"
            " length(artifact_body) AS body_chars, result_digest_revision_id"
            " FROM daily_topic_synthesis_runs ORDER BY started_at"
        )]
        for row in rows:
            print(f"  run {row['id']}　kind={row['kind']}　{row['status']}　"
                  f"{row['artifact_decision']}　正文 {row['body_chars']} 字　"
                  f"base={row['base_revision_id']}")
        rounds = [dict(row) for row in conn.execute(
            "SELECT round_no,kind,close_reason,member_count,opened_op_id"
            " FROM daily_topic_rounds ORDER BY round_no"
        )]
        for row in rounds:
            print(f"  round {row['round_no']}　kind={row['kind']}　{row['close_reason']}"
                  f"　成员 {row['member_count']}　opened_op={row['opened_op_id']}")
        print(f"foreign_key_check：{conn.execute('PRAGMA foreign_key_check').fetchall()}")
        print(f"integrity_check：{conn.execute('PRAGMA integrity_check').fetchone()[0]}")
        now_version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
        print(f"version：v{now_version}")
        print(f"coverage 表："
              f"{conn.execute('SELECT COUNT(*) FROM daily_topic_coverage_checks').fetchone()[0]} / "
              f"{conn.execute('SELECT COUNT(*) FROM daily_topic_coverage_items').fetchone()[0]} 行")
    finally:
        conn.close()
    return 0 if (runs_after == runs_print and rounds_after == rounds_print and not changed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
