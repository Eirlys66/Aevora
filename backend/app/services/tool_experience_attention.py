"""工具经验按包聚合。仅为当前页解析跳转人格，不改变提案或工具状态。"""
from functools import partial
from urllib.parse import quote, urlencode


def _resolve_tool_exp_persona(conn, pkg_id: str, preferred_pid: str | None) -> tuple[str | None, str]:
    if preferred_pid:
        p_row = conn.execute(
            "SELECT id, label FROM daily_personas WHERE id=? AND status='active'",
            (preferred_pid,),
        ).fetchone()
        if p_row is not None:
            return str(p_row["id"]), str(p_row["label"] or p_row["id"])
    pref_row = conn.execute(
        "SELECT p.id, p.label FROM daily_persona_tool_preferences pr"
        " JOIN daily_personas p ON p.id = pr.persona_id"
        " WHERE pr.package_id=? AND pr.enabled=1 AND p.status='active'"
        " ORDER BY p.created_at ASC LIMIT 1",
        (pkg_id,),
    ).fetchone()
    if pref_row is not None:
        return str(pref_row["id"]), str(pref_row["label"] or pref_row["id"])
    fallback = conn.execute(
        "SELECT id, label FROM daily_personas WHERE status='active' ORDER BY created_at ASC LIMIT 1",
    ).fetchone()
    if fallback is not None:
        return str(fallback["id"]), str(fallback["label"] or fallback["id"])
    return None, "全局"


def _proposal_card(item_builder, conn, pr):
    pkg_id = str(pr["package_id"])
    pkg_name = str(pr["package_name"] or pkg_id)
    cnt = int(pr["cnt"] or 0)
    target_pid, target_pname = _resolve_tool_exp_persona(conn, pkg_id, pr["preferred_pid"])
    target_url = (
        f"/daily/{quote(target_pid, safe='')}?{urlencode({'panel': 'tools', 'package_id': pkg_id, 'section': 'experiences', 'exp_tab': 'proposed'})}"
        if target_pid else "/daily"
    )
    return item_builder(
        key=f"attention:tool_exp_proposal:{pkg_id}:{pr['latest_id']}",
        source_type="tool_experience",
        status="waiting_confirmation",
        severity="low",
        persona_id=target_pid,
        persona_name=target_pname,
        conversation_id=None,
        conversation_name=None,
        title=f"{pkg_name} 有 {cnt} 条待审核的共享工具经验",
        where=f"工具包 · {pkg_name}",
        what_failed=f"人格提议了 {cnt} 条可跨人格共享的工具经验，尚未审核发布。",
        preserved="未审核前不会对其他人格生效；原人格的个人经验不受影响。",
        next_step="前往工具包管理页的「使用经验 → 待审核」查看并决定是否发布共享。",
        user_action_needed=True,
        user_action_label="去审核",
        updated_at=pr["last_at"],
        read_at=None,
        target=target_url,
        target_label="前往工具经验",
        diagnostics={
            "error_code": "tool_experience_proposal_pending",
            "package_id": pkg_id,
            "pending_count": cnt,
            "updated_at": pr["last_at"],
        },
    )


def _stale_card(item_builder, conn, sr):
    pkg_id = str(sr["package_id"])
    pkg_name = str(sr["package_name"] or pkg_id)
    cnt = int(sr["cnt"] or 0)
    target_pid, target_pname = _resolve_tool_exp_persona(conn, pkg_id, sr["preferred_pid"])
    target_url = (
        f"/daily/{quote(target_pid, safe='')}?{urlencode({'panel': 'tools', 'package_id': pkg_id, 'section': 'experiences', 'exp_tab': 'inactive'})}"
        if target_pid else "/daily"
    )
    return item_builder(
        key=f"attention:tool_exp_stale:{pkg_id}:rev{sr['catalog_revision']}",
        source_type="tool_experience",
        status="degraded",
        severity="low",
        persona_id=target_pid,
        persona_name=target_pname,
        conversation_id=None,
        conversation_name=None,
        title=f"{pkg_name} 工具升级导致 {cnt} 条经验失效",
        where=f"工具包 · {pkg_name}",
        what_failed=f"工具定义已更新或退役，{cnt} 条旧工具经验已自动暂停提供。",
        preserved="历史经验已完整保留，未自动删除。",
        next_step="可前往工具包管理页的「使用经验 → 已失效/停用」修订或停用旧经验。",
        user_action_needed=True,
        user_action_label="去核对",
        updated_at=sr["last_at"],
        read_at=None,
        target=target_url,
        target_label="查看失效经验",
        diagnostics={
            "error_code": "tool_experience_stale",
            "package_id": pkg_id,
            "stale_count": cnt,
            "catalog_revision": int(sr["catalog_revision"] or 0),
            "updated_at": sr["last_at"],
        },
    )


def add_sources(conn, page, item_builder):
    # 7. Pending shared tool experience proposals (grouped per package to prevent duplicate spam).
    prop_rows = conn.execute(
        "SELECT e.package_id, p.name AS package_name, COUNT(*) AS cnt,"
        " MAX(e.id) AS latest_id, MAX(COALESCE(e.updated_at, e.created_at)) AS last_at,"
        " MAX(COALESCE(e.author_persona_id, e.persona_id)) AS preferred_pid"
        " FROM daily_tool_experiences e"
        " JOIN daily_tool_packages p ON p.id = e.package_id"
        " WHERE e.scope='shared' AND e.status='proposed' AND p.removed_at IS NULL"
        " GROUP BY e.package_id",
    ).fetchall()
    for pr in prop_rows:
        page.add(f"attention:tool_exp_proposal:{pr['package_id']}:{pr['latest_id']}", pr["last_at"],
                 partial(_proposal_card, item_builder, conn, pr), waiting=True)

    # 8. Stale tool experiences after package/tool upgrade (merged per package & catalog_revision).
    stale_rows = conn.execute(
        "SELECT e.package_id, p.name AS package_name, p.catalog_revision, COUNT(*) AS cnt,"
        " MAX(COALESCE(e.updated_at, e.created_at)) AS last_at,"
        " MAX(COALESCE(e.persona_id, e.author_persona_id)) AS preferred_pid"
        " FROM daily_tool_experiences e"
        " JOIN daily_tool_packages p ON p.id = e.package_id"
        " LEFT JOIN daily_package_tools t ON t.id = e.tool_id AND t.package_id = e.package_id"
        " WHERE e.status='published' AND e.tool_id IS NOT NULL AND p.removed_at IS NULL"
        " AND (t.id IS NULL OR t.retired_at IS NOT NULL OR e.applies_sha256 IS NULL OR e.applies_sha256 <> t.schema_sha256)"
        " GROUP BY e.package_id",
    ).fetchall()
    for sr in stale_rows:
        page.add(f"attention:tool_exp_stale:{sr['package_id']}:rev{sr['catalog_revision']}", sr["last_at"],
                 partial(_stale_card, item_builder, conn, sr))
