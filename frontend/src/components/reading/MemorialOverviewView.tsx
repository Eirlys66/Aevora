import MemorialDetailPanel from "./MemorialDetailPanel";
import ReadingExportBackupPanel from "./ReadingExportBackupPanel";
import ReadingStatsPanel from "./ReadingStatsPanel";
import { useMemorialOverview } from "./useMemorialOverview";
import "./MemorialView.css";

export default function MemorialOverviewView({
  initialPersonaId,
  initialSpaceId,
  onOpenSpace,
  onOpenInvitations,
  onError,
}: {
  initialPersonaId?: string;
  initialSpaceId?: string;
  onOpenSpace: (spaceId: string, bookId: string) => void;
  onOpenInvitations: (personaId: string, invitationId?: string) => void;
  onError: (msg: string | null) => void;
}) {
  const m = useMemorialOverview({ initialPersonaId, initialSpaceId, onError });

  return (
    <div className="rr-scroll">
      <div className="mem-wrap">
        <div className="rr-panel-card" style={{ padding: 14 }}>
          <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <div>
              <h2 style={{ margin: 0, fontSize: 18 }}>我们读过的书</h2>
              <p className="rr-muted" style={{ margin: "2px 0 0", fontSize: 12 }}>
                安静记录共同读完的书、阅读日历与显式纪念条目，无排名、无打卡要求。
              </p>
            </div>
            <select
              className="rr-select"
              aria-label="选择共读人格"
              value={m.personaId}
              onChange={(e) => m.selectPersona(e.target.value)}
            >
              {m.personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
            </select>
          </div>

          <div className="mem-tabs" role="tablist" aria-label="纪念与统计分页">
            <button type="button" role="tab" aria-selected={m.tab === "memorial"} className={`rr-btn${m.tab === "memorial" ? " is-active" : ""}`} onClick={() => m.setTab("memorial")}>纪念页</button>
            <button type="button" role="tab" aria-selected={m.tab === "stats"} className={`rr-btn${m.tab === "stats" ? " is-active" : ""}`} onClick={() => m.setTab("stats")}>统计与日历</button>
            <button type="button" role="tab" aria-selected={m.tab === "export"} className={`rr-btn${m.tab === "export" ? " is-active" : ""}`} onClick={() => m.setTab("export")}>导出与备份</button>
          </div>
        </div>

        {m.tab === "memorial" ? (
          <div className="mem-grid">
            <div className="mem-card-list">
              {m.books.length === 0 && (
                <div className="rr-panel-card"><p className="rr-muted" style={{ margin: 0 }}>当前人格还没有活跃的共读空间。</p></div>
              )}
              {m.books.map((b) => (
                <button
                  key={b.space_id}
                  type="button"
                  className={`mem-book-item${m.selectedSpaceId === b.space_id ? " is-selected" : ""}`}
                  onClick={() => m.selectSpace(b.space_id)}
                >
                  <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 6 }}>
                    <strong>《{b.title}》</strong>
                    {b.is_first_joint_book ? (
                      <span className="rr-badge is-brass">第一本共同读完</span>
                    ) : b.joint_completed ? (
                      <span className="rr-badge is-brass">已共同读完</span>
                    ) : (
                      <span className="rr-badge">共读中</span>
                    )}
                  </div>
                  <div className="rr-muted" style={{ fontSize: 12 }}>
                    {b.author || "佚名"} · 纪念 {b.memorial_count} 条 · 往来邀请 {b.invitation_count} 封
                  </div>
                </button>
              ))}
            </div>

            <MemorialDetailPanel
              key={m.detail?.space_id || m.selectedSpaceId || "empty"}
              page={m.detail}
              loading={m.loadingDetail}
              includeHidden={m.includeHidden}
              onToggleIncludeHidden={m.setIncludeHidden}
              onOpenInvitations={onOpenInvitations}
              onOpenReader={onOpenSpace}
              onReload={m.reloadBoth}
              onError={onError}
            />
          </div>
        ) : m.tab === "stats" ? (
          <ReadingStatsPanel personaId={m.personaId} onError={onError} />
        ) : (
          <ReadingExportBackupPanel personaId={m.personaId} onError={onError} />
        )}
      </div>
    </div>
  );
}
