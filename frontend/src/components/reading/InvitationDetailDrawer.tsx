import type { ReadingInvitation, ReadingInvitationDetailResponse } from "../../api/readingInvitations";
import ReadingInvitationCard, { INVITATION_STATUS_LABELS } from "./ReadingInvitationCard";

const ACTION_LABELS: Record<string, string> = {
  sent: "发出邀请",
  accepted: "接受共读",
  later: "改天再读",
  declined: "婉拒邀请",
};

function fmtTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
  return d.toLocaleString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

export default function InvitationDetailDrawer({
  detail,
  onSelectHistory,
  onUpdated,
  onOpenBook,
  onReinvite,
  onBackToChat,
}: {
  detail: ReadingInvitationDetailResponse | null;
  onSelectHistory: (invId: string) => void;
  onUpdated: (next: ReadingInvitation) => void;
  onOpenBook: (inv: ReadingInvitation) => void;
  onReinvite: (bookId: string, personaId: string) => void;
  onBackToChat: (inv: ReadingInvitation) => void;
}) {
  if (!detail) {
    return (
      <aside className="il-detail-col">
        <p className="rr-muted" style={{ margin: 0 }}>选择左侧任意一封邀请笺，查看完整原话、回应时间线与这本书的历次往来。</p>
      </aside>
    );
  }

  const { invitation, book_history, book_completed } = detail;
  const events = invitation.events || [];

  return (
    <aside className="il-detail-col" aria-label="共读邀请详情">
      <ReadingInvitationCard
        key={invitation.id}
        invitation={invitation}
        onUpdated={onUpdated}
        onOpenBook={onOpenBook}
        hideLedgerLink={true}
      />

      <div className="rr-row" style={{ flexWrap: "wrap", gap: 8 }}>
        <button
          type="button"
          className="rr-btn"
          disabled={!invitation.chat_link_valid}
          title={invitation.chat_link_valid ? "定位到当时的聊天消息" : invitation.chat_link_reason}
          onClick={() => onBackToChat(invitation)}
        >
          回到当时的聊天
        </button>
        {invitation.book_id && invitation.book_state === "active" && (
          <button
            type="button"
            className="rr-btn"
            onClick={() => onReinvite(invitation.book_id!, invitation.persona_id)}
          >
            再次邀请
          </button>
        )}
        {book_completed && (
          <button type="button" className="rr-btn is-primary" onClick={() => {
            const sp = new URLSearchParams({ persona: invitation.persona_id, view: "memorial" });
            if (invitation.space_id) sp.set("space", invitation.space_id);
            window.location.hash = `/reading?${sp.toString()}`;
          }}>我们读过的书 · 已共同读完</button>
        )}
      </div>

      {!invitation.chat_link_valid && (
        <p className="rr-muted" style={{ margin: 0, fontSize: 12 }}>{invitation.chat_link_reason}</p>
      )}

      <section>
        <h3 style={{ margin: "0 0 8px", fontSize: 14 }}>回应时间线</h3>
        <div className="il-timeline">
          {events.map((ev) => (
            <div key={ev.id} className="il-event">
              <div>
                <strong>{ev.actor_label}</strong> · {ACTION_LABELS[ev.action] || ev.action}{" "}
                <span className="rr-muted">{fmtTime(ev.created_at)}</span>
              </div>
              {ev.note && <div className="rr-muted" style={{ whiteSpace: "pre-wrap" }}>{ev.note}</div>}
            </div>
          ))}
        </div>
      </section>

      <section>
        <h3 style={{ margin: "0 0 8px", fontSize: 14 }}>这本书的往来（{book_history.length} 封）</h3>
        <div className="il-history-list">
          {book_history.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`il-history-item${item.id === invitation.id ? " is-current" : ""}`}
              onClick={() => onSelectHistory(item.id)}
            >
              <div>
                {item.sender_kind === "user" ? `你 → ${item.persona_label}` : `${item.persona_label} → 你`} ·{" "}
                {INVITATION_STATUS_LABELS[item.status] || item.status}
              </div>
              <div className="rr-muted" style={{ fontSize: 11 }}>{fmtTime(item.created_at)}</div>
            </button>
          ))}
        </div>
      </section>
    </aside>
  );
}
