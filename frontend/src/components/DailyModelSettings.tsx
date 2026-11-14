import type { DailyModelProfile } from "../api";
import AevoraDialog from "../ui/AevoraDialog";
import "./DailyModelSettings.css";

export type ModelDraft = {
  base_url: string; model: string; api_key: string; clear_credential: boolean;
  max_input_tokens: string | number; hard_input_tokens: string | number;
};
export type ModelNotice = { kind: "success" | "error"; message: string };
type Props = {
  profiles: DailyModelProfile[];
  drafts: Record<string, ModelDraft>;
  availableModels: Record<string, string[]>;
  notices: Record<string, ModelNotice>;
  fetchingRole: string;
  savingRole: string;
  onChange: (role: string, patch: Partial<ModelDraft>) => void;
  onFetch: (role: string) => void;
  onSave: (role: string) => void;
  onClose: () => void;
};

export default function DailyModelSettings({ profiles, drafts, availableModels, notices, fetchingRole, savingRole, onChange, onFetch, onSave, onClose }: Props) {
  const busy = Boolean(fetchingRole || savingRole);
  return <AevoraDialog title="模型配置" eyebrow="DAILY · MODEL SETTINGS"
    description="为日常对话与后台任务配置模型，各项配置独立保存。" onClose={onClose}>
    <div className="aevora-model-settings">
      <p className="aevora-model-note"><span aria-hidden="true">◇</span>使用 OpenAI 兼容接口。密钥仅保存在服务器私有配置中，读取时不会返回。</p>
      {profiles.map((profile, index) => {
        const value = drafts[profile.role];
        if (!value) return null;
        const models = availableModels[profile.role] ?? [];
        const notice = notices[profile.role];
        const headingId = `model-profile-${profile.role}`;
        return <section key={profile.role} className="aevora-panel aevora-model-card" aria-labelledby={headingId}>
          <div className="aevora-model-card-heading">
            <span className="aevora-model-symbol" aria-hidden="true">✧</span>
            <div><span className="aevora-eyebrow">MODEL {String(index + 1).padStart(2, "0")}</span><h3 id={headingId}>{profile.title}</h3></div>
            <span className={`aevora-badge ${profile.used_in_daily_chat ? "is-current" : ""}`}>{profile.used_in_daily_chat ? "日常聊天使用中" : "预留配置"}</span>
          </div>
          <fieldset className="aevora-model-fields" disabled={busy}>
            <legend className="aevora-visually-hidden">{profile.title}配置项</legend>
            <label className="aevora-field">接口地址<input value={value.base_url} onChange={(e) => onChange(profile.role, { base_url: e.target.value })} placeholder="https://provider.example/v1" autoCapitalize="none" spellCheck={false} /></label>
            <label className="aevora-field">模型名称<span className="aevora-select-wrap"><select aria-label="模型名称" value={value.model} onChange={(e) => onChange(profile.role, { model: e.target.value })}>
              <option value="">先拉取模型列表并选择</option>
              {value.model && !models.includes(value.model) && <option value={value.model}>{value.model}（当前配置）</option>}
              {models.map((model) => <option key={model} value={model}>{model}</option>)}
            </select><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 10 5 5 5-5" /></svg></span></label>
            <label className="aevora-field">API 密钥<input type="password" autoComplete="new-password" value={value.api_key} onChange={(e) => onChange(profile.role, { api_key: e.target.value })} placeholder={profile.credential_configured ? "已配置；留空则保持不变" : "输入 API 密钥"} /></label>
            {profile.credential_configured && <label className="aevora-check"><input type="checkbox" checked={value.clear_credential} onChange={(e) => onChange(profile.role, { clear_credential: e.target.checked })} />清除已保存密钥</label>}
            <div className="aevora-model-capacity">
              <label className="aevora-field">工作窗口 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.max_input_tokens} onChange={(e) => onChange(profile.role, { max_input_tokens: e.target.value })} placeholder="缺省 200000" /><small>保留模式使用此窗口</small></label>
              <label className="aevora-field">输入硬墙 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.hard_input_tokens} onChange={(e) => onChange(profile.role, { hard_input_tokens: e.target.value })} placeholder="缺省 900000" /><small>须低于模型实际窗口减输出预留</small></label>
            </div>
          </fieldset>
          <div className="aevora-model-actions">
            <button type="button" className="aevora-button is-secondary" disabled={busy} onClick={() => onFetch(profile.role)}>{fetchingRole === profile.role ? "正在读取…" : "保存接口并拉取模型"}</button>
            <button type="button" className="aevora-button is-primary" disabled={busy || !value.model} onClick={() => onSave(profile.role)}>{savingRole === profile.role ? "正在保存…" : "保存模型配置"}</button>
          </div>
          <div className="aevora-model-feedback" aria-live="polite" aria-atomic="true">
            {fetchingRole === profile.role || savingRole === profile.role ? <p className="aevora-notice">{fetchingRole === profile.role ? "正在保存接口并读取可用模型…" : "正在保存本项配置…"}</p>
              : notice && <p className={`aevora-notice is-${notice.kind}`} role={notice.kind === "error" ? "alert" : undefined}>{notice.message}</p>}
          </div>
        </section>;
      })}
      {profiles.length === 0 && <p className="aevora-notice">暂时没有可配置的模型。</p>}
      <p className="aevora-model-footer">每项单独保存 · 关闭窗口不会提交未保存的修改</p>
    </div>
  </AevoraDialog>;
}
