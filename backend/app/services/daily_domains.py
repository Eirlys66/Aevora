"""日常记忆的「域」：7 个内置系统域（含 AI 自身经历与见闻）+ 自由建域。

v126 规格（Phase 1）：
- 内置 7 域以 ``system_key`` 唯一标识身份（``work / life / play / social / mood / bond / private``），
  不再依赖中文名称；彻底取消旧「其他」兜底域与 ``is_fallback`` 逻辑。
- 保留用户自由新建自定义域（``system_key = NULL``）、改名、改范围说明与维护别名的能力。
- 通过 ``daily_domain_seeds.seed_version``（1 → 2）幂等升级已有人格：清零旧 ``is_fallback``，
  移除未被引用的旧五域残留，补齐 7 个内置域；若与用户自建域撞名，保留用户自建域不动，
  内置域加区分后缀落库，绝不覆盖用户数据。
- 按人格隔离；域有稳定 ID，改名不动 ID 与 ``system_key``。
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

SEED_VERSION = 2
PRIVATE_SYSTEM_KEY = "private"

# 旧五域未启用残留名（仅用于 seed_version 1 -> 2 升级时识别未引用残留）。
LEGACY_FIVE_NAMES: frozenset[str] = frozenset({"外出", "游戏", "工作", "日常", "其他"})

# 7 个内置系统域：(system_key, 中文名, AI 第一人称范围定义, 冲突判定规则)
DEFAULT_SYSTEM_DOMAINS: tuple[tuple[str, str, str, str], ...] = (
    (
        "work",
        "工作与项目",
        "我自己的工作、学习、研究与个人事务，以及我陪 {{address}} 推进或参与协助的项目、任务与长期目标",
        "只要核心是做事、学习或项目推进（无论是我自己的还是 {{address}} 的），优先归此域",
    ),
    (
        "life",
        "生活与健康",
        "我自己在日常中遇到的事、看到的见闻、生活状态与起居琐事，以及我记下的 {{address}} 的作息、饮食、身体/睡眠健康与日常点滴",
        "常规流水账默认归此域；重复出现的健康或生活习惯问题再由夜间巩固聚合成主题",
    ),
    (
        "play",
        "兴趣与玩乐",
        "我自己在外面体验、关注或玩过的游戏、书影音、旅行与兴趣见闻，以及我和 {{address}} 一起聊过或玩过的休闲消遣",
        "娱乐消遣与兴趣爱好归此域，不与硬核项目混淆",
    ),
    (
        "social",
        "人际与社交",
        "我自己在外面结识的朋友、打交道的人与外界社交经历，以及我所了解的 {{address}} 身边的家人、朋友、同事与人际变化",
        "围绕“除我和 {{address}} 之外的具体人物”的互动优先归此域",
    ),
    (
        "mood",
        "心境与自我",
        "去情绪测试通过项：我自己的内在感受、情绪波动、困惑与自我状态，以及我感知到的 {{address}} 的纯粹内在心境变化",
        "删掉情绪词后若仍有完整客观事件（如“改需求气到崩溃”），归事件所属域但正文保留感受；删掉后失去核心意义才归 mood",
    ),
    (
        "bond",
        "彼此关系",
        "我和 {{address}} 之间的共同经历、专属约定、称呼/共同梗、相处边界、纪念日及明面上的亲密互动",
        "常规对话可自然召回，作为 T3/T4 认知链的事实证据层",
    ),
    (
        "private",
        "私密",
        "我私下留给自己的信，或存放我不想直白说出口的内心想法、小秘密与私人独白",
        "不从明面聊天记录强抽，不进入夜间主题巩固；独立私密信箱默认隐藏、按人格隔离",
    ),
)

SYSTEM_DOMAIN_KEYS: tuple[str, ...] = tuple(item[0] for item in DEFAULT_SYSTEM_DOMAINS)
SYSTEM_CONFLICT_RULES: dict[str, str] = {item[0]: item[3] for item in DEFAULT_SYSTEM_DOMAINS}
DEFAULT_DOMAINS: tuple[tuple[str, str], ...] = tuple(
    (name, scope) for _, name, scope, _ in DEFAULT_SYSTEM_DOMAINS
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
    system_key = row["system_key"] if "system_key" in keys else None
    key_str = None if system_key is None else str(system_key)
    return {
        "id": str(row["id"]),
        "persona_id": str(row["persona_id"]),
        "system_key": key_str,
        "name": str(row["name"]),
        "scope": None if row["scope"] is None else str(row["scope"]),
        "conflict_rule": SYSTEM_CONFLICT_RULES.get(key_str) if key_str else None,
        "aliases": json.loads(str(row["aliases_json"] or "[]")),
        "status": str(row["status"]),
        "origin": str(row["origin"]) if "origin" in keys else "human",
        "is_fallback": bool(row["is_fallback"]) if "is_fallback" in keys else False,
        "last_used_at": None if row["last_used_at"] is None else str(row["last_used_at"]),
    }


def _domain_is_referenced(conn, domain_id: str) -> bool:
    if conn.execute(
        "SELECT 1 FROM daily_topics WHERE domain_id=? LIMIT 1", (domain_id,),
    ).fetchone() is not None:
        return True
    if conn.execute(
        "SELECT 1 FROM daily_atomic_memories WHERE domain_id=? LIMIT 1", (domain_id,),
    ).fetchone() is not None:
        return True
    return False


def _pick_non_colliding_name(conn, persona_id: str, base_name: str) -> tuple[str, str]:
    """若用户已有同名自定义域，为内置域挑选不撞车的展示名，绝不覆盖用户数据。"""
    candidate = base_name
    normalized = normalize_name(candidate)
    if conn.execute(
        "SELECT 1 FROM daily_domains WHERE persona_id=? AND normalized_name=?",
        (persona_id, normalized),
    ).fetchone() is None:
        return candidate, normalized
    suffix_idx = 0
    while True:
        suffix = "（内置）" if suffix_idx == 0 else f"（内置{suffix_idx + 1}）"
        candidate = f"{base_name[:MAX_DOMAIN_NAME_CHARS - len(suffix)]}{suffix}"
        normalized = normalize_name(candidate)
        if conn.execute(
            "SELECT 1 FROM daily_domains WHERE persona_id=? AND normalized_name=?",
            (persona_id, normalized),
        ).fetchone() is None:
            return candidate, normalized
        suffix_idx += 1


def ensure_seeded(settings: Settings, persona_id: str) -> None:
    """幂等初始化或升级至 seed_version=2（7 个内置系统域，取消旧「其他」兜底）。"""
    conn = connect(settings.db_path)
    try:
        seed_row = conn.execute(
            "SELECT seed_version FROM daily_domain_seeds WHERE persona_id=?",
            (persona_id,),
        ).fetchone()
        if seed_row is not None and int(seed_row["seed_version"]) >= SEED_VERSION:
            return
        now = utcnow_iso()
        with tx(conn):
            seed_row = conn.execute(
                "SELECT seed_version FROM daily_domain_seeds WHERE persona_id=?",
                (persona_id,),
            ).fetchone()
            if seed_row is not None and int(seed_row["seed_version"]) >= SEED_VERSION:
                return

            # 1. 取消旧兜底域标记。
            conn.execute(
                "UPDATE daily_domains SET is_fallback=0, updated_at=? "
                "WHERE persona_id=? AND is_fallback<>0",
                (now, persona_id),
            )

            # 2. 清理未被引用的旧五域残留（用户自建或已改名的域一律保留不动）。
            legacy_rows = conn.execute(
                "SELECT id, name, normalized_name FROM daily_domains "
                "WHERE persona_id=? AND system_key IS NULL",
                (persona_id,),
            ).fetchall()
            legacy_norm = {normalize_name(n) for n in LEGACY_FIVE_NAMES}
            for row in legacy_rows:
                if str(row["normalized_name"]) in legacy_norm and not _domain_is_referenced(conn, str(row["id"])):
                    conn.execute("DELETE FROM daily_domains WHERE id=?", (row["id"],))

            # 3. 补齐全部 7 个内置域（按 system_key 幂等，撞用户自建名时内置域自动避让）。
            for system_key, name, scope, _ in DEFAULT_SYSTEM_DOMAINS:
                existing_sys = conn.execute(
                    "SELECT id FROM daily_domains WHERE persona_id=? AND system_key=?",
                    (persona_id, system_key),
                ).fetchone()
                if existing_sys is not None:
                    continue
                display, normalized = _pick_non_colliding_name(conn, persona_id, name)
                conn.execute(
                    "INSERT INTO daily_domains "
                    "(id,persona_id,system_key,name,normalized_name,scope,aliases_json,"
                    "origin,status,is_fallback,last_used_at,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,'[]','model','active',0,NULL,?,?)",
                    (new_id("dom"), persona_id, system_key, display, normalized, scope, now, now),
                )

            conn.execute(
                "INSERT INTO daily_domain_seeds (persona_id, seed_version, seeded_at) "
                "VALUES (?,?,?) "
                "ON CONFLICT(persona_id) DO UPDATE SET seed_version=excluded.seed_version, "
                "seeded_at=excluded.seeded_at",
                (persona_id, SEED_VERSION, now),
            )
    finally:
        conn.close()


def _read_domain(settings: Settings, persona_id: str, domain_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM daily_domains WHERE id=? AND persona_id=?",
            (domain_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("域不存在或不属于该人格")
        return _row_to_domain(row)
    finally:
        conn.close()


def list_domains(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    """列出人格下全部域；若尚未升级至 seed_version=2，先幂等升级一次。"""
    ensure_seeded(settings, persona_id)
    order_map = {key: idx for idx, key in enumerate(SYSTEM_DOMAIN_KEYS)}
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM daily_domains WHERE persona_id=? ORDER BY name",
            (persona_id,),
        ).fetchall()
        items = [_row_to_domain(row) for row in rows]
        items.sort(key=lambda d: (
            0 if d["system_key"] in order_map else 1,
            order_map.get(d["system_key"], 999),
            d["name"],
        ))
        return items
    finally:
        conn.close()


def list_active_extraction_domains(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    """返回可用于普通事实记忆抽取与夜间巩固的活跃域（排除 private）。"""
    return [
        item for item in list_domains(settings, persona_id)
        if item["status"] == "active" and item["system_key"] != PRIVATE_SYSTEM_KEY
    ]


def resolve_extraction_domain(
    conn, persona_id: str, raw_key_or_name: str,
) -> dict[str, Any] | None:
    """将模型返回的 domain 标识（system_key / id / 名称 / 别名）解析为活跃非私密域。"""
    token = clean_name(raw_key_or_name)
    if not token:
        return None
    norm = normalize_name(token)
    rows = conn.execute(
        "SELECT * FROM daily_domains WHERE persona_id=? AND status='active' "
        "AND COALESCE(system_key,'')<>?",
        (persona_id, PRIVATE_SYSTEM_KEY),
    ).fetchall()
    for row in rows:
        if row["system_key"] and str(row["system_key"]).casefold() == norm:
            return _row_to_domain(row)
        if str(row["id"]) == token:
            return _row_to_domain(row)
    for row in rows:
        if str(row["normalized_name"]) == norm:
            return _row_to_domain(row)
        aliases = json.loads(str(row["aliases_json"] or "[]"))
        if any(normalize_name(a) == norm for a in aliases):
            return _row_to_domain(row)
    return None


def _clean_aliases(aliases: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for item in aliases or []:
        value = clean_name(item)
        if value and value not in cleaned:
            cleaned.append(value[:MAX_DOMAIN_NAME_CHARS])
    return cleaned[:MAX_DOMAIN_ALIASES]


def create_domain(
    settings: Settings, persona_id: str, name: str, *, scope: str | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    """人工自由新建自定义域（system_key=NULL）。"""
    ensure_seeded(settings, persona_id)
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
                "(id,persona_id,system_key,name,normalized_name,scope,aliases_json,origin,status,"
                "is_fallback,last_used_at,created_at,updated_at) "
                "VALUES (?,?,NULL,?,?,?,?, 'human','active',0,NULL,?,?)",
                (domain_id, persona_id, display, normalized, scope_value,
                 json.dumps(_clean_aliases(aliases), ensure_ascii=False), now, now),
            )
        return _read_domain(settings, persona_id, domain_id)
    finally:
        conn.close()


def update_domain(
    settings: Settings, persona_id: str, domain_id: str, *,
    name: str | None = None, scope: str | None = None,
    aliases: list[str] | None = None,
) -> dict[str, Any]:
    """人工维护域：改名、改范围说明、改别名（不动 ID 与 system_key）。"""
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
