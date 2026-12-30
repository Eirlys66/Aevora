import type { ReadingAutonomyPolicy } from "../../api/readingAutonomy";

export default function ReadingAutonomyQuotaForm({
  draft,
  saving,
  notice,
  onChange,
  onSave,
}: {
  draft: ReadingAutonomyPolicy;
  saving: boolean;
  notice: string | null;
  onChange: (next: ReadingAutonomyPolicy) => void;
  onSave: () => void;
}) {
  return (
    <>
      <label className="rr-row" style={{ fontSize: 14 }}>
        <input
          type="checkbox"
          checked={draft.enabled}
          onChange={(e) => onChange({ ...draft, enabled: e.target.checked })}
        />
        允许该人格在自然唤醒时自主阅读（默认关闭）
      </label>
      <div className="rr-row" style={{ flexWrap: "wrap", gap: 12, fontSize: 13 }}>
        <label className="rr-row"><input type="checkbox" checked={draft.allow_auto_note} onChange={(e) => onChange({ ...draft, allow_auto_note: e.target.checked })} />允许主动批注/手记</label>
        <label className="rr-row"><input type="checkbox" checked={draft.allow_auto_reply} onChange={(e) => onChange({ ...draft, allow_auto_reply: e.target.checked })} />允许主动回复留言</label>
        <label className="rr-row"><input type="checkbox" checked={draft.allow_daily_mention} onChange={(e) => onChange({ ...draft, allow_daily_mention: e.target.checked })} />允许日常聊天提及</label>
        <label className="rr-row"><input type="checkbox" checked={draft.quiet_hours_respect} onChange={(e) => onChange({ ...draft, quiet_hours_respect: e.target.checked })} />遵循夜间静默时段</label>
      </div>
      <div className="rr-row" style={{ flexWrap: "wrap", gap: 10, fontSize: 13 }}>
        <label className="rr-row"><input type="checkbox" checked={draft.allowed_window_enabled} onChange={(e) => onChange({ ...draft, allowed_window_enabled: e.target.checked })} />限定允许时段</label>
        {draft.allowed_window_enabled && (
          <>
            <input className="rr-input" style={{ width: 92 }} value={draft.allowed_window_start} onChange={(e) => onChange({ ...draft, allowed_window_start: e.target.value })} aria-label="允许开始时间" />
            <span>至</span>
            <input className="rr-input" style={{ width: 92 }} value={draft.allowed_window_end} onChange={(e) => onChange({ ...draft, allowed_window_end: e.target.value })} aria-label="允许结束时间" />
          </>
        )}
      </div>
      <div className="rr-row" style={{ flexWrap: "wrap", gap: 12 }}>
        <label className="rr-field">每日会话上限<input className="rr-input" type="number" min={0} style={{ width: 100 }} value={draft.daily_session_limit} onChange={(e) => onChange({ ...draft, daily_session_limit: Number(e.target.value) })} /></label>
        <label className="rr-field">单次正文字数上限<input className="rr-input" type="number" min={0} style={{ width: 120 }} value={draft.per_session_char_limit} onChange={(e) => onChange({ ...draft, per_session_char_limit: Number(e.target.value) })} /></label>
        <label className="rr-field">每日正文字数上限<input className="rr-input" type="number" min={0} style={{ width: 120 }} value={draft.daily_char_limit} onChange={(e) => onChange({ ...draft, daily_char_limit: Number(e.target.value) })} /></label>
      </div>
      <small className="rr-muted">当前按每日会话次数与实际阅读正文字数上限控量；手记与回复不挤占正文阅读额度。按美元金额计费上限暂未启用。</small>
      <div className="rr-actions">
        <button type="button" className="rr-btn is-primary" disabled={saving} onClick={onSave}>{saving ? "保存中…" : "保存自主阅读设置"}</button>
        {notice && <span className="rr-muted" style={{ fontSize: 12 }}>{notice}</span>}
      </div>
    </>
  );
}
