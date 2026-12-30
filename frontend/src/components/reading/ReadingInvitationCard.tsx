import { useEffect, useRef, useState } from "react";
import {
  respondReadingInvitation,
  type ReadingInvitation,
  type ReadingInvitationAction,
} from "../../api/readingInvitations";
import { errorMessage } from "../../format";
import { useReadingObjectUrl } from "./AuthMedia";
import "./ReadingInvitationCard.css";

export const INVITATION_STATUS_LABELS: Record<string, string> = {
  pending: "待回应",
  later: "改天再读",
  accepted: "已接受",
  declined: "已婉拒",
};

function shortDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const m = iso.match(/^(\d{4}-\d{2}-\d{2})/);
  return m ? m[1] : iso.slice(0, 10);
}

export default function ReadingInvitationCard({
  invitation,
  onUpdated,
  onOpenLedger,
  onOpenBook,
  onQuote,
  compact = false,
  hideLedgerLink = false,
}: {
  invitation: ReadingInvitation;
  onUpdated?: (next: ReadingInvitation) => void;
  onOpenLedger?: (inv: ReadingInvitation) => void;
  onOpenBook?: (inv: ReadingInvitation) => void;
  onQuote?: () => void;
  compact?: boolean;
  hideLedgerLink?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const [infoOpen, setInfoOpen] = useState(false);
  const [replyNote, setReplyNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const activeIdRef = useRef(invitation.id);
  activeIdRef.current = invitation.id;
  // P4C-03: 切换邀请时清空回应草稿与局部 UI 状态，防止串写
  useEffect(() => {
    setReplyNote("");
    setExpanded(false);
    setInfoOpen(false);
    setErr(null);
    setBusy(false);
  }, [invitation.id]);
  const coverUrl = useReadingObjectUrl(invitation.book_snapshot.has_cover && invitation.book_id && invitation.can_preview_book ? `/reading/books/${encodeURIComponent(invitation.book_id)}/cover` : null);

  const isReceivedByUser = invitation.recipient_kind === "user";
  const canRespond = isReceivedByUser && (invitation.status === "pending" || invitation.status === "later");
  const isLong = Array.from(invitation.invitation_text).length > 140;
  const shownText = isLong && !expanded
    ? `${Array.from(invitation.invitation_text).slice(0, 140).join("")}…`
    : invitation.invitation_text;

  const statusText = invitation.status === "accepted" && invitation.accepted_at
    ? `已接受 · ${shortDate(invitation.accepted_at)}`
    : INVITATION_STATUS_LABELS[invitation.status] || invitation.status;

  async function handleRespond(action: ReadingInvitationAction) {
    const reqId = invitation.id;
    const noteText = replyNote.trim();
    setBusy(true);
    setErr(null);
    try {
      const res = await respondReadingInvitation(reqId, action, noteText);
      if (activeIdRef.current === reqId) setReplyNote("");
      onUpdated?.(res.invitation);
    } catch (e) {
      if (activeIdRef.current === reqId) setErr(errorMessage(e));
    } finally {
      if (activeIdRef.current === reqId) setBusy(false);
    }
  }

  function openLedger() {
    if (onOpenLedger) {
      onOpenLedger(invitation);
      return;
    }
    const sp = new URLSearchParams({
      persona: invitation.persona_id,
      view: "invitations",
      invitation: invitation.id,
    });
    window.location.hash = `/reading?${sp.toString()}`;
  }

  function openBook() {
    if (!invitation.can_open_book || !invitation.space_id || !invitation.book_id) return;
    if (onOpenBook) {
      onOpenBook(invitation);
      return;
    }
    const sp = new URLSearchParams({
      persona: invitation.persona_id,
      space: invitation.space_id,
      book: invitation.book_id,
    });
    window.location.hash = `/reading?${sp.toString()}`;
  }

  const snap = invitation.book_snapshot;
  const directionLabel = invitation.sender_kind === "user"
    ? `寄给 ${invitation.persona_label}`
    : `${invitation.persona_label} 寄来`;

  return (
    <article className="ric-card" data-invitation-id={invitation.id} data-invitation-status={invitation.status}>
      <div className="ric-head">
        <div className="ric-stamp-group">
          <span className="ric-postmark">沿途</span>
          <span className="ric-direction">{directionLabel}</span>
        </div>
        <time className="ric-date" dateTime={invitation.created_at}>{shortDate(invitation.created_at)}</time>
      </div>

      <div className="ric-book-row">
        <div className="ric-cover">
          {coverUrl ? (
            <img src={coverUrl} alt={`${snap.title}封面`} />
          ) : (
            <span>{Array.from(snap.title || "书").slice(0, 6).join("")}</span>
          )}
        </div>
        <div className="ric-book-meta">
          <h4 className="ric-book-title">《{snap.title || "未命名书目"}》</h4>
          <div className="ric-book-sub">
            {snap.author || "佚名"} · 第 {snap.version_number || 1} 版
          </div>
          <div className="ric-status-row">
            <span className={`ric-status is-${invitation.status}`}>{statusText}</span>
            {invitation.book_state === "trashed" && <span className="ric-status is-declined">已在回收站</span>}
            {invitation.book_state === "deleted" && <span className="ric-status is-declined">书籍已删除</span>}
            {invitation.version_changed && <span className="ric-status is-pending">版本已更新 · 现第 {invitation.current_version_number} 版</span>}
          </div>
        </div>
      </div>

      <div className="ric-letter">
        {shownText}
        {isLong && (
          <button type="button" className="ric-letter-toggle" onClick={() => setExpanded((v) => !v)}>
            {expanded ? "收起" : "展开全文"}
          </button>
        )}
      </div>

      <div className="ric-signature">
        <span>—— {invitation.sender_label}</span>
        {invitation.event_count > 1 && <span>往来 {invitation.event_count} 条记录</span>}
      </div>

      {invitation.latest_response_note && (
        <div className="ric-reply-note">
          <strong>{invitation.latest_response_actor_label}回应：</strong>
          {invitation.latest_response_note}
        </div>
      )}

      {invitation.version_changed && invitation.version_change_notice && (
        <div className="ric-reply-note">{invitation.version_change_notice}</div>
      )}
      {invitation.book_unavailable_reason && (
        <div className="ric-unavailable">{invitation.book_unavailable_reason}</div>
      )}

      {err && <div className="ric-unavailable" role="alert">{err}</div>}

      <hr className="ric-divider" />

      {!compact && canRespond && (
        <input
          className="ric-note-input"
          value={replyNote}
          onChange={(e) => setReplyNote(e.target.value)}
          placeholder="可选：附一句回应的话…"
          maxLength={300}
          aria-label="回应留言"
          disabled={busy}
        />
      )}

      <div className="ric-actions">
        {canRespond && (
          <>
            <button
              type="button"
              className="ric-btn is-primary"
              disabled={busy || (invitation.can_accept === false || !invitation.book_accessible)}
              title={invitation.can_accept !== false && invitation.book_accessible ? "接受邀请并打开共读空间" : invitation.book_unavailable_reason}
              onClick={() => void handleRespond("accepted")}
            >
              一起读吧
            </button>
            {invitation.status === "pending" && (
              <button type="button" className="ric-btn" disabled={busy} onClick={() => void handleRespond("later")}>
                改天再读
              </button>
            )}
            <button type="button" className="ric-btn" disabled={busy} onClick={() => void handleRespond("declined")}>
              婉拒
            </button>
          </>
        )}

        {invitation.status === "accepted" && (
          <button
            type="button"
            className="ric-btn is-primary"
            disabled={!invitation.can_open_book}
            title={invitation.can_open_book ? "进入共读空间" : invitation.book_unavailable_reason}
            onClick={openBook}
          >
            {invitation.version_changed ? "打开当前版本" : "打开这本书"}
          </button>
        )}

        <button
          type="button"
          className="ric-btn"
          disabled={!invitation.can_preview_book}
          title={invitation.can_preview_book ? "查看允许分享的书目信息" : invitation.book_unavailable_reason}
          onClick={() => setInfoOpen((v) => !v)}
        >
          书籍信息
        </button>

        {onQuote && (
          <button type="button" className="ric-btn" onClick={onQuote}>引用聊聊</button>
        )}

        {!hideLedgerLink && (
          <button type="button" className="ric-btn is-link" onClick={openLedger}>
            查看邀请簿
          </button>
        )}
      </div>

      {infoOpen && invitation.can_preview_book && (
        <div className="ric-info-drawer">
          <div>书名：《{snap.title}》</div>
          <div>作者：{snap.author || "佚名"}</div>
          <div>版本：第 {snap.version_number || 1} 版（{(snap.source_format || "TEXT").toUpperCase()}）· {snap.chapter_count || 0} 章</div>
          <div>说明：仅展示可分享书目信息，发送邀请本身不会授予正文阅读权限。</div>
        </div>
      )}
    </article>
  );
}
