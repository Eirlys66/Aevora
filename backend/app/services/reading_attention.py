"""星核的读书室来源。计数覆盖全部待查看事件，详情只为候选页读取。"""
from urllib.parse import quote

from .attention_page import Source
from .reading_invitations_shared import pending_invitation_card


_NOTICES = """
    SELECT n.id,n.kind,n.book_id,n.space_id,n.persona_id,n.highlight_id,n.bookmark_id,n.updated_at,n.event_count,
           n.preview_hidden,b.title AS book_title,b.deleted_at AS book_deleted_at,p.label AS persona_label,
           'attention:reading:' || n.id || COALESCE(':' || v.value,'') AS attention_key
    FROM reading_notifications n
    LEFT JOIN meta v ON v.key='reading_event:' || n.id
    LEFT JOIN reading_books b ON b.id=n.book_id
    LEFT JOIN daily_personas p ON p.id=n.persona_id
    WHERE n.status='unread'
"""
_INVITATIONS = """
    SELECT i.id,i.persona_id,i.book_id,i.book_snapshot_json,i.updated_at,
           p.label AS persona_label,b.deleted_at AS book_deleted_at,
           'attention:reading_inv:' || i.id AS attention_key
    FROM reading_invitations i
    LEFT JOIN daily_personas p ON p.id=i.persona_id
    LEFT JOIN reading_books b ON b.id=i.book_id
    WHERE i.sender_kind='persona' AND i.status='pending'
"""


def add_sources(page, item_builder):
    page.source(Source(_NOTICES, lambda row: _notice(row, item_builder), waiting=True))
    page.source(Source(_INVITATIONS, lambda row: pending_invitation_card(row, item_builder), waiting=True))


def _notice(r, item_builder):
    akey = r["attention_key"]
    title_book = str(r["book_title"] or "共读书籍")
    is_invalid = r["book_deleted_at"] is not None or bool(r["preview_hidden"])
    if r["kind"] == "bookmark_arrived":
        title = f"《{title_book}》等待书签已到达"
        what = "共读伙伴已停在约定的等待书签前。"
        q_target = f"/reading?space={quote(str(r['space_id']))}&book={quote(str(r['book_id']))}&bookmark={quote(str(r['bookmark_id'] or ''))}&notice={quote(str(r['id']))}"
    elif r["kind"] == "note":
        cnt = int(r["event_count"] or 1)
        title = f"《{title_book}》有 {cnt} 条共读新批注"
        what = "共读伙伴在书页旁留下了新批注，点击后回到书中原句查看。"
        q_target = f"/reading?space={quote(str(r['space_id']))}&book={quote(str(r['book_id']))}&highlight={quote(str(r['highlight_id'] or ''))}&notice={quote(str(r['id']))}"
    else:
        cnt = int(r["event_count"] or 1)
        title = f"《{title_book}》有 {cnt} 条共读新回复"
        what = "该通知已按讨论串合并，点击后回到书中原句查看。"
        q_target = f"/reading?space={quote(str(r['space_id']))}&book={quote(str(r['book_id']))}&highlight={quote(str(r['highlight_id'] or ''))}&notice={quote(str(r['id']))}"
    if is_invalid:
        what = "该书已在回收站或授权变更，预览已隐藏。"
    return item_builder(
        key=akey,
        source_type="reading_coread",
        status="waiting_confirmation",
        severity="medium",
        persona_id=r["persona_id"],
        persona_name=str(r["persona_label"] or "共读伙伴"),
        conversation_id=None,
        conversation_name=None,
        title=title,
        where="列车读书室",
        what_failed=what,
        preserved="原句与讨论已保留在书内。",
        next_step="打开读书室查看并确认。",
        user_action_needed=True,
        user_action_label="去看看",
        updated_at=str(r["updated_at"] or ""),
        read_at=None,
        target=q_target,
        target_label="回到书中原句",
        diagnostics={"kind": r["kind"], "event_count": int(r["event_count"] or 1)},
    )
