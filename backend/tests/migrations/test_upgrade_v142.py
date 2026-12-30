import importlib.util
import sqlite3
from pathlib import Path
import pytest
from app.db import init_db
from test_upgrade_v141 import old139, upgrade140, mod as upgrade141

spec = importlib.util.spec_from_file_location("upgrade142", Path(__file__).parents[3]/"scripts/upgrade_v142.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_upgrade_messages(old139, tmp_path, monkeypatch):
    upgrade140.upgrade(old139)
    with pytest.raises(RuntimeError, match="跳版"):
        mod.upgrade(old139)
    upgrade141.upgrade(old139)
    with sqlite3.connect(old139) as c:
        before = list(c.iterdump())
    with monkeypatch.context() as m:
        m.setattr(mod, "_validate", lambda c: 1/0)
        with pytest.raises(ZeroDivisionError):
            mod.upgrade(old139)
    with sqlite3.connect(old139) as c:
        assert list(c.iterdump()) == before
    mod.upgrade(old139)
    mod.upgrade(old139)
    with pytest.raises(RuntimeError, match="v142"):
        init_db(old139)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old139)
    load_upgrade(144).upgrade(old139)
    load_upgrade(145).upgrade(old139)
    load_upgrade(146).upgrade(old139)
    load_upgrade(147).upgrade(old139)
    load_upgrade(148).upgrade(old139)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old139)
    init_db(old139)
    fresh = tmp_path / "fresh.db"
    init_db(fresh)
    with sqlite3.connect(old139) as c, sqlite3.connect(fresh) as f:
        for name in ("daily_message_quotes","daily_hidden_messages","daily_message_actions",
                     "daily_visible_inputs","daily_visible_replies","daily_visible_assets"):
            sql = "SELECT sql FROM sqlite_master WHERE name=?"
            assert c.execute(sql,(name,)).fetchone() == f.execute(sql,(name,)).fetchone()
