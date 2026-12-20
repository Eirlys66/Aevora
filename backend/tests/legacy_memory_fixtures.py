"""冻结的旧主题链路样本，仅供历史迁移测试使用。

DDL 和关联样本来自合成测试库，不导入现行 schema 或退役生产服务。
各迁移测试继续使用自己冻结的旧版 DDL，将样本转换为精确输入版本。
"""
from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

HISTORY = Path(__file__).with_name('fixtures') / 'legacy_topic_history.sql'


def load_legacy_topic_history(client, settings) -> dict:
    # Replacing an existing DB is restricted to the isolated pytest root.
    target = settings.db_path.resolve()
    test_root = settings.root.resolve()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if (not test_root.is_relative_to(temporary_root)
            or not test_root.name.startswith('aevora-test-')
            or not target.is_relative_to(test_root)):
        raise AssertionError('历史样本只能装入隔离 pytest 临时库')
    frozen = sqlite3.connect(':memory:')
    destination = None
    try:
        frozen.executescript(HISTORY.read_text(encoding='utf-8'))
        assert frozen.execute('PRAGMA foreign_key_check').fetchall() == []
        assert frozen.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        # The sample retains published output, frozen sources, two rounds,
        # a manual operation and the FK from a coverage check to the run.
        for table, expected in (
            ('daily_topic_synthesis_runs', 1), ('daily_topic_rounds', 2),
            ('daily_topic_digest_sources', 1), ('daily_topic_manual_ops', 1),
            ('daily_topic_coverage_checks', 1),
        ):
            assert frozen.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == expected
        destination = sqlite3.connect(target)
        frozen.backup(destination)
        destination.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        if destination is not None:
            destination.close()
        frozen.close()
    return {}
