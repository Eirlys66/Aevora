"""日常记忆的「域」：人工维护的固定分类清单。

这一版的决定（2026-11-01，随旧记忆生产链路清理收紧）：

- 域是**人**维护的固定列表：由人在界面新增、改名、改范围说明。
- 初始五类由程序幂等补齐：外出 / 游戏 / 工作 / 日常 / 其他。重复初始化不会重复
  创建；已有人格若已有别的域，**不删除、不合并、不批量重分类**，留给人工整理。
- 域不再参与 T1 的自动标注、人工挂靠或卡片移动——那套 ``daily_memory_domains``
  挂靠结构已随旧整理管线移除。域后续只服务于长期摘要（TopicDigest），
  本轮不提前建立任何摘要关联表。
- 按人格隔离；域有稳定 ID，改名不动 ID。
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, NotFound
from ..ids import new_id

MAX_DOMAIN_NAME_CHARS = 24
MAX_DOMAIN_SCOPE_CHARS = 200
MAX_DOMAIN_ALIASES = 8

# 初始五类只在**建人格时**补一次（daily_domain_seeds 记账）。
# 补过之后就不再按名称重建：把「工作」改名成「事业」，不会又冒出一个「工作」。
FALLBACK_DOMAIN_NAME = "其他"
DEFAULT_DOMAINS: tuple[tuple[str, str], ...] = (
    ("外出", "出门、行程、交通、线下活动"),
    ("游戏", "游戏本身、对局、版本与新内容"),
    ("工作", "工作事务、项目推进、协作与交付"),
    ("日常", "普通生活琐事：吃饭、收拾、家务、作息"),
    ("其他", "现有分类都不合适，或暂时判断不出属于哪一类"),
)


def normalize_name(name: str) -> str:
    """仅做确定的规范化：全半角统一、空白折叠、大小写归一。"""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = " ".join(text.split())
    return text.casefold()


def clean_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name or ""))
    return " ".join(text.split())


def _row_to_domain(row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": str(row["id"]),
        "persona_id": str(row["persona_id"]),
        "name": str(row["name"]),
        "scope": None if row["scope"] is None else str(row["scope"]),
        "aliases": json.loads(str(row["aliases_json"] or "[]")),
        "status": str(row["status"]),
        "origin": str(row["origin"]) if "origin" in keys else "human",
        # 兜底身份跟着这一行走，不跟着名字走：改名之后它还是兜底域。
        "is_fallback": bool(row["is_fallback"]) if "is_fallback" in keys else False,
        "last_used_at": None if row["last_used_at"] is None else str(row["last_used_at"]),
    }


def ensure_seeded(settings: Settings, persona_id: str) -> None:
    """每个人格只初始化一次初始五类。

    账记在 ``daily_domain_seeds``：有这行就什么都不做。**读面板不该按默认
    名称建域**——那会把人工改过的名字当成"缺了一个"，于是改名之后旧名字
    又被补回来，五个变六个。

    建人格时走这里。只补缺失的同名域；不是五类的历史域不删不并——那是人的数据。
    """
    conn = connect(settings.db_path)
    try:
        if conn.execute(
            "SELECT 1 FROM daily_domain_seeds WHERE persona_id=?", (persona_id,),
        ).fetchone() is not None:
            return
        now = utcnow_iso()
        with tx(conn):
            # 同一个事务里再确认一次：并发打开面板不该插两遍。
            if conn.execute(
                "SELECT 1 FROM daily_domain_seeds WHERE persona_id=?", (persona_id,),
            ).fetchone() is not None:
                return
            for name, scope in DEFAULT_DOMAINS:
                conn.execute(
                    "INSERT INTO daily_domains "
                    "(id,persona_id,name,normalized_name,scope,aliases_json,origin,status,"
                    "is_fallback,last_used_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,'[]','human','active',0,NULL,?,?) "
                    "ON CONFLICT(persona_id, normalized_name) DO NOTHING",
                    (new_id("dom"), persona_id, name, normalize_name(name), scope, now, now),
                )
            # 兜底域：已经有标记的不动；没有标记就把这行「其他」标上。
            if conn.execute(
                "SELECT 1 FROM daily_domains WHERE persona_id=? AND is_fallback=1",
                (persona_id,),
            ).fetchone() is None:
                fallback = conn.execute(
                    "SELECT id FROM daily_domains WHERE persona_id=? AND normalized_name=?",
                    (persona_id, normalize_name(FALLBACK_DOMAIN_NAME)),
                ).fetchone()
                if fallback is not None:
                    conn.execute(
                        "UPDATE daily_domains SET is_fallback=1 WHERE id=?", (fallback["id"],),
                    )
            conn.execute(
                "INSERT OR IGNORE INTO daily_domain_seeds "
                "(persona_id, seed_version, seeded_at) VALUES (?,1,?)",
                (persona_id, now),
            )
    finally:
        conn.close()


def list_domains(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    """该人格的全部域。补齐只发生在人格第一次初始化时。"""
    ensure_seeded(settings, persona_id)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT d.id,d.name,d.scope,d.aliases_json,d.status,d.origin,d.is_fallback,"
            "d.last_used_at "
            "FROM daily_domains d WHERE d.persona_id=? ORDER BY d.name",
            (persona_id,),
        ).fetchall()
        return [
            {"id": str(row["id"]), "name": str(row["name"]),
             "scope": None if row["scope"] is None else str(row["scope"]),
             "aliases": json.loads(str(row["aliases_json"] or "[]")),
             "status": str(row["status"]), "origin": str(row["origin"]),
             "is_fallback": bool(row["is_fallback"]),
             "last_used_at": None if row["last_used_at"] is None else str(row["last_used_at"])}
            for row in rows
        ]
    finally:
        conn.close()


def _read_domain(settings: Settings, persona_id: str, domain_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT d.* FROM daily_domains d WHERE d.id=? AND d.persona_id=?",
            (domain_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("域不存在或不属于该人格")
        return _row_to_domain(row)
    finally:
        conn.close()


def create_domain(
    settings: Settings, persona_id: str, name: str,
    *, scope: str | None = None, aliases: list[str] | None = None,
) -> dict[str, Any]:
    """人工建域。撞名直接拒绝：不静默复用，也不悄悄并库。

    "我以为新建了一个"和"其实并进了旧的"是两种完全不同的结果，
    后者会让人以为新域没建成，然后反复重试。
    """
    display = clean_name(name)
    if not display:
        raise NotFound("域名称不能为空")
    if len(display) > MAX_DOMAIN_NAME_CHARS:
        raise NotFound(f"域名称不得超过 {MAX_DOMAIN_NAME_CHARS} 字")
    scope_value = clean_name(scope or "") or None
    if scope_value is not None and len(scope_value) > MAX_DOMAIN_SCOPE_CHARS:
        raise NotFound(f"域范围说明不得超过 {MAX_DOMAIN_SCOPE_CHARS} 字")
    normalized = normalize_name(display)
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            clash = conn.execute(
                "SELECT id,name FROM daily_domains WHERE persona_id=? AND normalized_name=?",
                (persona_id, normalized),
            ).fetchone()
            if clash is not None:
                raise Conflict(f"已有同名域「{clash['name']}」")
            domain_id = new_id("dom")
            conn.execute(
                "INSERT INTO daily_domains "
                "(id,persona_id,name,normalized_name,scope,aliases_json,origin,status,"
                "last_used_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,'human','active',NULL,?,?)",
                (domain_id, persona_id, display, normalized, scope_value,
                 json.dumps(_clean_aliases(aliases), ensure_ascii=False), now, now),
            )
        return _read_domain(settings, persona_id, domain_id)
    finally:
        conn.close()


def _clean_aliases(aliases: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for item in aliases or []:
        value = clean_name(item)
        if value and value not in cleaned:
            cleaned.append(value[:MAX_DOMAIN_NAME_CHARS])
    return cleaned[:MAX_DOMAIN_ALIASES]


def update_domain(
    settings: Settings, persona_id: str, domain_id: str, *,
    name: str | None = None, scope: str | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    """人工维护域：改名、改范围说明。

    改名只动 ``name`` / ``normalized_name``，**不动 ID**——域身份按 domain_id，
    所以改名不影响任何按 ID 引用域的地方。新名称与同人格其它域撞车时拒绝，
    不悄悄并库。

    兜底域也允许改名：``is_fallback`` 记在这一行上，改完它还是兜底域，
    含义不跟着名字走，也不会因此多出第二个「其他」。
    """
    display = clean_name(name) if name is not None else None
    if display is not None:
        if not display:
            raise NotFound("域名称不能为空")
        if len(display) > MAX_DOMAIN_NAME_CHARS:
            raise NotFound(f"域名称不得超过 {MAX_DOMAIN_NAME_CHARS} 字")
    normalized = None if display is None else normalize_name(display)
    set_scope = scope is not None
    scope_value = None
    if set_scope:
        scope_value = clean_name(scope) or None
        if scope_value is not None and len(scope_value) > MAX_DOMAIN_SCOPE_CHARS:
            raise NotFound(f"域范围说明不得超过 {MAX_DOMAIN_SCOPE_CHARS} 字")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_domains WHERE id=? AND persona_id=?", (domain_id, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("域不存在或不属于该人格")
            if normalized is not None and normalized != str(row["normalized_name"]):
                clash = conn.execute(
                    "SELECT id,name FROM daily_domains WHERE persona_id=? AND normalized_name=? "
                    "AND id<>?",
                    (persona_id, normalized, domain_id),
                ).fetchone()
                if clash is not None:
                    raise Conflict(f"已有同名域「{clash['name']}」")
                conn.execute(
                    "UPDATE daily_domains SET name=?,normalized_name=?,updated_at=? "
                    "WHERE id=? AND persona_id=?",
                    (display, normalized, now, domain_id, persona_id),
                )
            if set_scope:
                conn.execute(
                    "UPDATE daily_domains SET scope=?,updated_at=? WHERE id=? AND persona_id=?",
                    (scope_value, now, domain_id, persona_id),
                )
            if aliases is not None:
                conn.execute(
                    "UPDATE daily_domains SET aliases_json=?,updated_at=? WHERE id=? AND persona_id=?",
                    (json.dumps(_clean_aliases(aliases), ensure_ascii=False), now,
                     domain_id, persona_id),
                )
            conn.execute(
                "UPDATE daily_domains SET origin='human' WHERE id=? AND persona_id=? AND origin<>'human'",
                (domain_id, persona_id),
            )
        return _read_domain(settings, persona_id, domain_id)
    finally:
        conn.close()
