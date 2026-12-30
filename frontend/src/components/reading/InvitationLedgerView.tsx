import { useState } from "react";
import type { ReadingInvitation, ReadingInvitationStatus } from "../../api/readingInvitations";
import InvitationDetailDrawer from "./InvitationDetailDrawer";
import InvitationLedgerList from "./InvitationLedgerList";
import SendInvitationModal from "./SendInvitationModal";
import { useInvitationLedger } from "./useInvitationLedger";
import "./InvitationLedger.css";

export default function InvitationLedgerView({
  initialPersonaId,
  initialInvitationId,
  onOpenSpace,
  onError,
}: {
  initialPersonaId?: string;
  initialInvitationId?: string;
  onOpenSpace: (spaceId: string, bookId: string) => void;
  onError: (msg: string | null) => void;
}) {
  const ledger = useInvitationLedger({ initialPersonaId, initialInvitationId, onError });
  const [sendModal, setSendModal] = useState<{ bookId?: string; personaId?: string } | null>(null);

  function handleOpenBook(inv: ReadingInvitation) {
    if (inv.can_open_book && inv.space_id && inv.book_id) {
      onOpenSpace(inv.space_id, inv.book_id);
    }
  }

  function handleBackToChat(inv: ReadingInvitation) {
    if (!inv.chat_link_valid || !inv.conversation_id || !inv.chat_message_id) return;
    const qs = new URLSearchParams({ conversation: inv.conversation_id, message: inv.chat_message_id });
    window.location.hash = `/daily/${encodeURIComponent(inv.persona_id)}?${qs.toString()}`;
  }

  return (
    <div className="rr-scroll">
      <div className="il-wrap">
        <div className="il-toolbar">
          <div className="il-toolbar-row" style={{ justifyContent: "space-between" }}>
            <div>
              <h2 style={{ margin: 0, fontSize: 18 }}>共读邀请簿</h2>
              <p className="rr-muted" style={{ margin: "2px 0 0", fontSize: 12 }}>
                记录你与当前人格的每一次共读往来、回应与书目快照；聊天归档或通知已读不会清空这里。
              </p>
            </div>
            <div className="rr-row" style={{ flexWrap: "wrap", gap: 8 }}>
              <select
                className="rr-select"
                aria-label="选择往来人格"
                value={ledger.personaId}
                onChange={(e) => ledger.switchPersona(e.target.value)}
              >
                {ledger.personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
              </select>
              <button
                type="button"
                className="rr-btn is-primary"
                onClick={() => setSendModal({ personaId: ledger.personaId || undefined })}
              >
                发出共读邀请
              </button>
            </div>
          </div>

          <div className="il-toolbar-row" style={{ justifyContent: "space-between" }}>
            <div className="il-tabs" role="tablist" aria-label="邀请方向">
              {(["all", "received", "sent"] as const).map((dir) => (
                <button
                  key={dir}
                  type="button"
                  role="tab"
                  aria-selected={ledger.direction === dir}
                  className={`rr-btn${ledger.direction === dir ? " is-active" : ""}`}
                  onClick={() => ledger.setDirection(dir)}
                >
                  {dir === "all" ? `全部 (${ledger.counts.all})` : dir === "received" ? "收到的" : "发出的"}
                </button>
              ))}
            </div>
            <div className="il-filters">
              <select
                className="rr-select"
                aria-label="按状态筛选"
                value={ledger.status}
                onChange={(e) => ledger.setStatus(e.target.value as ReadingInvitationStatus | "")}
              >
                <option value="">全部状态</option>
                <option value="pending">待回应 ({ledger.counts.pending})</option>
                <option value="later">改天再读 ({ledger.counts.later})</option>
                <option value="accepted">已接受 ({ledger.counts.accepted})</option>
                <option value="declined">已婉拒 ({ledger.counts.declined})</option>
              </select>
              <input
                className="rr-input"
                type="search"
                aria-label="搜索邀请记录"
                value={ledger.query}
                onChange={(e) => ledger.setQuery(e.target.value)}
                placeholder="搜书名、作者或邀请语"
              />
            </div>
          </div>
        </div>

        <div className="il-layout">
          <InvitationLedgerList
            loading={ledger.loading}
            loadError={ledger.loadError}
            matchesPersona={ledger.matchesPersona}
            groups={ledger.groups}
            selectedId={ledger.selectedId}
            onSelect={ledger.setSelectedId}
            onRetry={() => void ledger.reloadList()}
            hasMore={ledger.hasMore}
            loadingMore={ledger.loadingMore}
            onLoadMore={() => void ledger.loadMore()}
          />

          <InvitationDetailDrawer
            detail={ledger.detail}
            onSelectHistory={ledger.setSelectedId}
            onUpdated={ledger.handleUpdated}
            onOpenBook={handleOpenBook}
            onReinvite={(bookId, pid) => setSendModal({ bookId, personaId: pid })}
            onBackToChat={handleBackToChat}
          />
        </div>
      </div>

      {sendModal && (
        <SendInvitationModal
          fixedBookId={sendModal.bookId}
          fixedPersonaId={sendModal.personaId}
          onClose={() => setSendModal(null)}
          onSent={(inv) => {
            ledger.setSelectedId(inv.id);
            void ledger.reloadList();
          }}
        />
      )}
    </div>
  );
}
