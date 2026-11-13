"""记忆工具的人格隔离：A 人格不得通过任何工具读到 B 人格的单人记忆。

这里锁的是「单人记忆」——目前 T1 记忆、T2 主题摘要、T3 认知、T4 核心记忆
都是 persona 作用域。未来的「群聊」「跨区公共记忆」是另一套共享作用域，
需要在实体上增加显式的可见性标记后另行放行；**不要靠删掉本文件的断言**
来实现共享，否则「忘记传 persona_id」会重新变成越权漏洞。
"""

from __future__ import annotations

import inspect

import pytest

from app.db import connect, tx
from app.errors import NotFound
from app.services import daily, daily_self_awareness


def _make_personas(settings) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for pid, label in (("pa", "人格甲"), ("pb", "人格乙")):
                conn.execute(
                    "INSERT INTO daily_personas (id,label,created_at,updated_at) "
                    "VALUES (?,?,datetime('now'),datetime('now'))",
                    (pid, label),
                )
    finally:
        conn.close()


def _make_t3(settings, persona_id: str, title: str, body: str, key: str) -> dict:
    return daily_self_awareness.create_self_awareness(
        settings, persona_id, title, body, [], key,
    )


@pytest.fixture()
def two_personas(settings, client):
    """client 夹具负责清库；这里建两个人格各一条 T3。"""
    _make_personas(settings)
    a = _make_t3(settings, "pa", "甲的自省", "这是甲一个人的记忆。", "iso-key-0001")
    b = _make_t3(settings, "pb", "乙的自省", "这是乙一个人的记忆。", "iso-key-0002")
    return a, b


def test_t3_read_is_scoped_to_own_persona(settings, two_personas):
    """甲读自己的 T3 成功；乙拿甲的 T3 id 去读必须 NotFound。"""
    a, _b = two_personas
    own = daily_self_awareness.read_self_awareness(settings, a["id"], persona_id="pa")
    assert "甲一个人的记忆" in own["markdown"]

    with pytest.raises(NotFound):
        daily_self_awareness.read_self_awareness(settings, a["id"], persona_id="pb")


def test_t3_t2_read_is_scoped_to_own_persona(settings, two_personas):
    """沿 T3 读 T2 时，T3 本身就要先过人格归属，不能靠 T2 的二次校验兜底。"""
    a, _b = two_personas
    with pytest.raises(NotFound):
        daily_self_awareness.read_self_awareness_t2(
            settings, a["id"], "mem_whatever", persona_id="pb",
        )


def test_t3_revisions_are_scoped_to_own_persona(settings, two_personas):
    a, _b = two_personas
    assert daily_self_awareness.list_self_awareness_revisions(
        settings, a["id"], persona_id="pa") != []
    with pytest.raises(NotFound):
        daily_self_awareness.list_self_awareness_revisions(
            settings, a["id"], persona_id="pb")


def test_t3_list_only_returns_own_persona(settings, two_personas):
    a, b = two_personas
    pa = daily_self_awareness.list_self_awareness(settings, "pa")
    pb = daily_self_awareness.list_self_awareness(settings, "pb")
    assert {row["id"] for row in pa["self_awareness"]} == {a["id"]}
    assert {row["id"] for row in pb["self_awareness"]} == {b["id"]}


def test_memory_tools_pass_persona_id_into_t3_reads():
    """防回归：工具分发若漏传 persona_id，_current_entity 会退化成不过滤。

    这不是单元测试的常规写法，但这一处漏过一次，值得用源码断言钉住。
    """
    source = inspect.getsource(daily._execute_memory_tool)
    assert "read_self_awareness(\n" in source
    assert source.count("persona_id=persona_id") >= 2, (
        "T3 的两个读取工具都必须显式传入 persona_id"
    )
