import type { ReadingInvitation } from "../../api/readingInvitations";
import { ReadingCover } from "./AuthMedia";
import { INVITATION_STATUS_LABELS } from "./ReadingInvitationCard";

export default function InvitationLedgerList({
  loading,
  loadError,
  matchesPersona,
  groups,
  selectedId,
  onSelect,
  onRetry,
  hasMore = false,
  loadingMore = false,
  onLoadMore,
}: {
  loading: boolean;
  loadError: string | null;
  matchesPersona: boolean;
  groups: Array<{ label: string; rows: ReadingInvitation[] }>;
  selectedId: string | null;
  onSelect: (id: string) => void;
  onRetry: () => void;
  hasMore?: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
}) {
  if (loading && groups.length === 0) {
    return (
      <div className="il-list-col">
        <div className="il-empty">正在读取共读邀请簿…</div>
      </div>
    );
  }
  if (loadError && !loading) {
    return (
      <div className="il-list-col">
        <div className="il-empty" role="alert">
          <div>无法加载当前人格的邀请记录：{loadError}</div>
          <button type="button" className="rr-btn" style={{ marginTop: 10 }} onClick={onRetry}>重试</button>
        </div>
      </div>
    );
  }
  if (!matchesPersona || groups.length === 0) {
    return (
      <div className="il-list-col">
        <div className="il-empty">还没有符合条件的共读邀请。即使没有正在共读的书，这里也会安静保留往来信笺。</div>
      </div>
    );
  }
  return (
    <div className="il-list-col">
      {groups.map((grp) => (
        <section key={grp.label} className="il-month-group">
          <h3 className="il-month-heading">{grp.label}</h3>
          {grp.rows.map((inv) => (
            <button
              key={inv.id}
              type="button"
              className={`il-item${selectedId === inv.id ? " is-selected" : ""}`}
              onClick={() => onSelect(inv.id)}
            >
              <div className="il-item-cover">
                {inv.book_snapshot.has_cover && inv.book_id && inv.can_preview_book ? (
                  <ReadingCover bookId={inv.book_id} hasCover={true} title={inv.book_snapshot.title} />
                ) : (
                  <span>{Array.from(inv.book_snapshot.title || "书").slice(0, 4).join("")}</span>
                )}
              </div>
              <div className="il-item-body">
                <div className="il-item-top">
                  <strong>《{inv.book_snapshot.title}》</strong>
                  <span className={`ric-status is-${inv.status}`}>{INVITATION_STATUS_LABELS[inv.status] || inv.status}</span>
                </div>
                <div className="rr-muted" style={{ fontSize: 11 }}>
                  {inv.sender_kind === "user" ? `寄给 ${inv.persona_label}` : `${inv.persona_label} 寄来`} · {inv.created_at.slice(0, 10)}
                </div>
                <div className="il-item-excerpt">{inv.invitation_text}</div>
              </div>
            </button>
          ))}
        </section>
      ))}
      {hasMore && onLoadMore && (
        <button type="button" className="rr-btn" disabled={loadingMore} onClick={onLoadMore}>
          {loadingMore ? "加载中…" : "加载更多"}
        </button>
      )}
    </div>
  );
}
