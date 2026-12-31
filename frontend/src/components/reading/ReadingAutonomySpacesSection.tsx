import type { ReadingAutonomySpaceItem } from "../../api/readingAutonomy";

const WILLINGNESS_LABELS: Record<string, string> = {
  active: "在读",
  paused_by_persona: "他暂搁",
  shelved_by_persona: "他已搁置",
};

export default function ReadingAutonomySpacesSection({
  spaces,
  workerEnabled,
  onToggleSpace,
  onToggleWorker,
}: {
  spaces: ReadingAutonomySpaceItem[];
  workerEnabled: boolean;
  onToggleSpace: (sp: ReadingAutonomySpaceItem, field: "free_reading_enabled" | "allow_auto_note" | "allow_auto_reply") => void;
  onToggleWorker: (checked: boolean) => void;
}) {
  return (
    <>
      <section className="rr-panel-card">
        <h3>单书自由阅读与意愿</h3>
        {spaces.length === 0 && <p className="rr-muted">暂无活跃共读空间。</p>}
        {spaces.map((sp) => (
          <div key={sp.space_id} className="rr-list-item" style={{ gap: 6 }}>
            <div className="rr-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
              <strong>《{sp.title}》</strong>
              <span className="rr-badge">{WILLINGNESS_LABELS[sp.persona_reading_state] || "在读"}</span>
            </div>
            <div className="rr-row" style={{ flexWrap: "wrap", gap: 12, fontSize: 13 }}>
              <label className="rr-row"><input type="checkbox" checked={sp.free_reading_enabled} onChange={() => onToggleSpace(sp, "free_reading_enabled")} />自由阅读许可</label>
              <label className="rr-row"><input type="checkbox" checked={sp.allow_auto_note} onChange={() => onToggleSpace(sp, "allow_auto_note")} />允许主动批注/手记</label>
              <label className="rr-row"><input type="checkbox" checked={sp.allow_auto_reply} onChange={() => onToggleSpace(sp, "allow_auto_reply")} />允许主动回复</label>
            </div>
          </div>
        ))}
      </section>

      <section className="rr-panel-card">
        <h3>自动处理待整理章节</h3>
        <label className="rr-row" style={{ fontSize: 13 }}>
          <input type="checkbox" checked={workerEnabled} onChange={(e) => onToggleWorker(e.target.checked)} />
          开启后自动处理已授权空间里的待整理章节（默认关闭，会调用已有整理模型并可能产生费用，不会额外唤醒他）
        </label>
      </section>
    </>
  );
}
