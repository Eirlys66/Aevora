"""在冻结 v139 经 v140→v142 迁移的真实结构上验证认知内省 v143 增量。"""
import importlib.util
import sqlite3
from pathlib import Path

import pytest
from app.db import init_db
from test_upgrade_v141 import mod as upgrade141
from test_upgrade_v142 import old139, upgrade140, mod as upgrade142

spec = importlib.util.spec_from_file_location('upgrade143', Path(__file__).parents[3]/'scripts/upgrade_v143.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_cognition_introspect_upgrade(old139, tmp_path):
    with pytest.raises(RuntimeError, match="仅支持从 v142"):
        mod.upgrade(old139)
    upgrade140.upgrade(old139)
    upgrade141.upgrade(old139)
    upgrade142.upgrade(old139)
    with pytest.raises(RuntimeError, match="v142"):
        init_db(old139)
    assert mod.upgrade(old139) == "upgraded"
    fresh = tmp_path / "fresh.db"
    init_db(fresh)
    names = ("daily_cognition_introspect_runs", "daily_cognition_screened_atoms",
             "daily_self_awareness_atomic_sources")
    with sqlite3.connect(old139) as c, sqlite3.connect(fresh) as n:
        sql = "SELECT sql FROM sqlite_master WHERE name=?"
        for name in names:
            assert c.execute(sql, (name,)).fetchone() == n.execute(sql, (name,)).fetchone()
        before = list(c.iterdump())
    assert mod.upgrade(old139) == "already_v143"
    with sqlite3.connect(old139) as c:
        assert list(c.iterdump()) == before
    with pytest.raises(RuntimeError, match="v143"):
        init_db(old139)
    from test_upgrade_v144 import mod as upgrade144
    upgrade144.upgrade(old139)
    from migration_fixtures import load_upgrade as _lu145; _lu145(145).upgrade(old139); _lu145(146).upgrade(old139); _lu145(147).upgrade(old139); _lu145(148).upgrade(old139)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old139)
    init_db(old139)
