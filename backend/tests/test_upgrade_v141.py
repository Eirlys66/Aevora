"""在冻结 v139 经已发布 v140 迁移的真实结构上验证回顾增量。"""
import importlib.util
import sqlite3
from pathlib import Path

import pytest
from app.db import init_db
from test_upgrade_v140 import old139, mod as upgrade140

spec = importlib.util.spec_from_file_location('upgrade141', Path(__file__).parents[2]/'scripts/upgrade_v141.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_review_upgrade(old139, tmp_path):
    with pytest.raises(RuntimeError, match="跳版"):
        mod.upgrade(old139)
    upgrade140.upgrade(old139)
    with pytest.raises(RuntimeError, match="v140"):
        init_db(old139)
    mod.upgrade(old139)
    fresh = tmp_path / "fresh.db"
    init_db(fresh)
    structure = "SELECT sql FROM sqlite_master WHERE name='daily_topic_reviews'"
    with sqlite3.connect(old139) as c, sqlite3.connect(fresh) as n:
        assert c.execute(structure).fetchone() == n.execute(structure).fetchone()
        assert c.execute("SELECT value FROM meta WHERE key='keep'").fetchone()[0] == '原样保全'
        before = list(c.iterdump())
    mod.upgrade(old139)
    with sqlite3.connect(old139) as c:
        assert list(c.iterdump()) == before
    with pytest.raises(RuntimeError, match="v141"):
        init_db(old139)


def test_review_upgrade_atomic_failure(old139, monkeypatch):
    upgrade140.upgrade(old139)
    with sqlite3.connect(old139) as c:
        before = list(c.iterdump())
    monkeypatch.setattr(mod, "_validate", lambda c: (_ for _ in ()).throw(RuntimeError("injected")))
    with pytest.raises(RuntimeError, match="injected"):
        mod.upgrade(old139)
    with sqlite3.connect(old139) as c:
        assert list(c.iterdump()) == before
