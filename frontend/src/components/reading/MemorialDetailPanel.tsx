import { useRef, useState } from "react";
import {
  deleteReadingMemorialItem,
  markReadingCompleted,
  setReadingMemorialItemHidden,
  type ReadingMemorialPageResponse,
} from "../../api/readingMemorial";
import { errorMessage } from "../../format";
import MemorialItemComposer, { KIND_LABELS } from "./MemorialItemComposer";
import { PartnerReadingTracesCard } from "./PartnerReadingTracesCard";

export default function MemorialDetailPanel({
  page,
  loading,
  includeHidden,
  onToggleIncludeHidden,
  onOpenInvitations,
  onOpenReader,
  onReload,
  onError,
}: {
  page: ReadingMemorialPageResponse | null;
  loading?: boolean;
  includeHidden: boolean;
  onToggleIncludeHidden: (next: boolean) => void;
  onOpenInvitations: (personaId: string, invitationId?: string) => void;
  onOpenReader: (spaceId: string, bookId: string) => void;
  onReload: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  const spaceIdRef = useRef<string | null>(page?.space_id ?? null);
  spaceIdRef.current = page?.space_id ?? null;

  if (!page) {
    return (
      <aside className="mem-detail">
        <p className="rr-muted" style={{ margin: 0 }}>
          {loading ? "正在加载这本书的纪念页…" : "选择左侧一本书，查看你们的共同纪念页、阅读日历与书评。"}
        </p>
      </aside>
    );
  }

  async function handleMarkDone() {
    if (!page) return;
    const reqSpaceId = page.space_id;
    setBusy(true);
    try {
      await markReadingCompleted(reqSpaceId, "我已读完这一轮");
      if (spaceIdRef.current === reqSpaceId) await onReload();
    } catch (e) {
      if (spaceIdRef.current === reqSpaceId) onError(errorMessage(e));
    } finally {
      if (spaceIdRef.current === reqSpaceId) setBusy(false);
    }
  }

  const c = page.completion;
  const isRereadingCompleted = Boolean(c.joint_completed && c.current_round && c.current_round > 1 && !c.current_round_joint_completed);

  return (
    <aside className="mem-detail" aria-label="我们读过的书详情">
      <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
        <div>
          <h3 style={{ margin: 0 }}>《{page.book.title}》</h3>
          <div className="rr-muted" style={{ fontSize: 12 }}>
            {page.book.author || "佚名"} · 与 {page.persona_label} 共读
          </div>
        </div>
        <div className="rr-row" style={{ flexWrap: "wrap", gap: 6 }}>
          {page.is_first_joint_book && <span className="rr-badge is-brass">第一本共同读完的书</span>}
          {c.joint_completed ? (
            <span className="rr-badge is-brass">共同读完 · {c.joint_completed_at?.slice(0, 10)}</span>
          ) : (
            <span className="rr-badge">
              {c.user_completed_at ? "我已读完，待对方完成" : c.persona_completed_at ? "对方已读完，待我完成" : "共读进行中"}
            </span>
          )}
          {isRereadingCompleted && <span className="rr-badge">第 {c.current_round} 轮重读中</span>}
        </div>
      </div>

      <div className="rr-row" style={{ flexWrap: "wrap", gap: 8 }}>
        <button type="button" className="rr-btn is-primary" onClick={() => onOpenReader(page.space_id, page.book.id)}>打开这本书</button>
        {!c.user_completed_at && (
          <button type="button" className="rr-btn" disabled={busy} onClick={() => void handleMarkDone()}>
            {isRereadingCompleted ? "标记本轮我已读完" : "标记我已读完"}
          </button>
        )}
        {page.persona_id && page.invitations.length > 0 && (
          <button
            type="button"
            className="rr-btn"
            onClick={() => onOpenInvitations(page.persona_id!, page.invitations[page.invitations.length - 1]?.id)}
          >
            查看这本书的往来邀请（{page.invitations.length}）
          </button>
        )}
      </div>

      {page.partner_traces && <PartnerReadingTracesCard traces={page.partner_traces} />}

      {page.calendar_days.length > 0 && (
        <section>
          <h4 style={{ margin: "0 0 6px", fontSize: 13 }}>共同阅读日历</h4>
          <div className="mem-cal-list">
            {page.calendar_days.slice(0, 14).map((d) => (
              <div key={d.date} className={`mem-cal-chip${d.is_joint_day ? " is-joint" : ""}`}>
                <strong>{d.date}</strong> · {d.is_joint_day ? "共同阅读" : d.user_active_seconds > 0 ? "我阅读" : "对方阅读"}
              </div>
            ))}
          </div>
        </section>
      )}

      <MemorialItemComposer
        spaceId={page.space_id}
        includeHidden={includeHidden}
        onToggleIncludeHidden={onToggleIncludeHidden}
        onAdded={onReload}
        onError={onError}
      />

      <section style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        {page.items.length === 0 && <p className="rr-muted" style={{ margin: 0, fontSize: 13 }}>还没有纪念条目。</p>}
        {page.items.map((item) => (
          <div key={item.id} className={`mem-entry${item.is_hidden ? " is-hidden" : ""}`}>
            <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
              <div className="rr-row" style={{ gap: 6, flexWrap: "wrap" }}>
                <span className="rr-badge">{KIND_LABELS[item.kind] || item.kind}</span>
                {item.title && <strong>{item.title}</strong>}
                <span className="rr-muted" style={{ fontSize: 11 }}>{item.author_label}</span>
              </div>
              <div className="rr-row" style={{ gap: 6 }}>
                <button type="button" className="rr-btn" style={{ padding: "2px 8px", fontSize: 11 }} onClick={() => void setReadingMemorialItemHidden(item.id, !item.is_hidden).then(onReload).catch((e) => onError(errorMessage(e)))}>
                  {item.is_hidden ? "恢复显示" : "隐藏"}
                </button>
                <button type="button" className="rr-btn is-danger" style={{ padding: "2px 8px", fontSize: 11 }} onClick={() => void deleteReadingMemorialItem(item.id).then(onReload).catch((e) => onError(errorMessage(e)))}>
                  移除
                </button>
              </div>
            </div>
            <div style={{ fontSize: 13, whiteSpace: "pre-wrap" }}>{item.body}</div>
            {item.source_valid && item.source_route && (
              <button type="button" className="rr-btn" style={{ alignSelf: "flex-start", fontSize: 11, padding: "2px 8px" }} onClick={() => { window.location.hash = item.source_route.replace(/^#/, ""); }}>
                回到来源
              </button>
            )}
            {!item.source_valid && item.source_unavailable_reason && (
              <span className="rr-muted" style={{ fontSize: 11 }}>{item.source_unavailable_reason}</span>
            )}
          </div>
        ))}
      </section>
    </aside>
  );
}
