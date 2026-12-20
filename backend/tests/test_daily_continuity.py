"""域清单维护（人工管理）。

旧记忆生产链路（两阶段整理、Track、暂存/补读、日结、日记）已移除，
相关用例随功能一起退出；本文件只保留仍然存在的域清单管理行为：
按人格隔离、一次性初始化、改名不换 ID、兜底身份跟行不跟名。
"""

from __future__ import annotations

from app.db import connect


def test_domains_are_isolated_per_persona(client, settings):
    """人格隔离：同名域在两个维度各有一份，改一个人的域不影响另一个人。"""
    first = client.post("/api/daily/personas", json={"label": "甲", "ai_persona": "准确"}).json()
    second = client.post("/api/daily/personas", json={"label": "乙", "ai_persona": "准确"}).json()
    a = client.post(f"/api/daily/personas/{first['id']}/domains", json={"name": "健身"}).json()
    b = client.post(f"/api/daily/personas/{second['id']}/domains", json={"name": "健身"}).json()
    assert a["id"] != b["id"]

    client.patch(f"/api/daily/personas/{first['id']}/domains/{a['id']}", json={"name": "健身与康复"})
    listed_a = {item["name"] for item in client.get(
        f"/api/daily/personas/{first['id']}/domains"
    ).json()["domains"]}
    listed_b = {item["name"] for item in client.get(
        f"/api/daily/personas/{second['id']}/domains"
    ).json()["domains"]}
    assert "健身与康复" in listed_a and "健身" not in listed_a
    assert "健身" in listed_b and "健身与康复" not in listed_b, "不能跨人格复用或改名"

    # 改别人家的域必须 404，而不是悄悄生效。
    wrong = client.patch(
        f"/api/daily/personas/{second['id']}/domains/{a['id']}", json={"name": "乱改"},
    )
    assert wrong.status_code == 404


def test_renaming_a_default_domain_never_resurrects_the_old_name(client, settings):
    """默认域只初始化一次：改名之后反复读面板，旧名字都不能复活。

    旧实现按名称 ON CONFLICT DO NOTHING：把「工作」改名成「事业」之后，
    名称对不上，下一次读面板又补了一条「工作」，五个域变六个。
    """
    from app.services import daily_domains

    persona = client.post("/api/daily/personas", json={"label": "甲", "ai_persona": "准确"}).json()
    seeded = {item["name"]: item["id"] for item in daily_domains.list_domains(settings, persona["id"])}
    assert {
        "工作与项目", "生活与健康", "兴趣与玩乐", "人际与社交",
        "心境与自我", "彼此关系", "私密",
    } == set(seeded), "初始七类内置域"
    work_id = seeded["工作与项目"]

    renamed = client.patch(
        f"/api/daily/personas/{persona['id']}/domains/{work_id}",
        json={"name": "事业", "scope": "工作事务、项目推进"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["id"] == work_id, "改名不换 ID"
    assert renamed.json()["system_key"] == "work", "改名不换 system_key"

    # 反复读面板：数量与 ID 都不能变。
    for _ in range(3):
        listed = {item["name"]: item["id"] for item in daily_domains.list_domains(
            settings, persona["id"])}
        assert len(listed) == 7, f"域数量必须还是 7，实际 {len(listed)}：{sorted(listed)}"
        assert "工作与项目" not in listed, "改名之后旧名字不许被重新补回来"
        assert listed["事业"] == work_id

    # 初始化账本只记一次，不能靠"再补一遍"维持。
    conn = connect(settings.db_path)
    try:
        marks = conn.execute(
            "SELECT COUNT(*) FROM daily_domain_seeds WHERE persona_id=?", (persona["id"],),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT COUNT(*) FROM daily_domains WHERE persona_id=?", (persona["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert marks == 1, "每个人格只应有一条初始化记录"
    assert rows == 7


def test_fallback_identity_follows_the_row_not_the_name(client, settings):
    """v126 取消旧「其他」兜底域：初始七域均无 is_fallback，改名保持 system_key。"""
    from app.services import daily_domains

    persona = client.post("/api/daily/personas", json={"label": "乙", "ai_persona": "准确"}).json()
    listed = daily_domains.list_domains(settings, persona["id"])
    assert all(not item["is_fallback"] for item in listed), "不应存在兜底域"
    assert all(item["name"] != "其他" for item in listed), "不应存在旧「其他」域"
    life = next(item for item in listed if item["system_key"] == "life")

    renamed = client.patch(
        f"/api/daily/personas/{persona['id']}/domains/{life['id']}", json={"name": "起居日常"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["system_key"] == "life"
    assert renamed.json()["is_fallback"] is False


def test_legacy_persona_without_seed_row_is_initialised_once(client, settings):
    """没有初始化记录的人格（历史数据）只补一次，之后读面板不再建域。"""
    from app.services import daily_domains

    persona = client.post("/api/daily/personas", json={"label": "丙", "ai_persona": "准确"}).json()
    conn = connect(settings.db_path)
    try:
        # 模拟初始化之前的人格：没有记录（连接是自动提交模式）。
        conn.execute("DELETE FROM daily_domain_seeds WHERE persona_id=?", (persona["id"],))
    finally:
        conn.close()

    first = {item["name"]: item["id"] for item in daily_domains.list_domains(settings, persona["id"])}
    assert len(first) == 7, "没有记录时才补一次"
    second = {item["name"]: item["id"] for item in daily_domains.list_domains(settings, persona["id"])}
    assert second == first, "补过之后不再重建"

    conn = connect(settings.db_path)
    try:
        marks = conn.execute(
            "SELECT COUNT(*) FROM daily_domain_seeds WHERE persona_id=?", (persona["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert marks == 1
