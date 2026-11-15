import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { ChatGPTAccount, DailyModelProfile } from "../api";
import ChatGPTConnections from "./ChatGPTConnections";
import AevoraDialog from "../ui/AevoraDialog";
import "./DailyModelSettings.css";

export type ModelDraft = {
  provider?: string; account_id?: string; model_context_tokens: string | number;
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
  const [accounts, setAccounts] = useState<ChatGPTAccount[]>([]);
  const [catalogs, setCatalogs] = useState<Record<string, string[]>>({});
  const [catalogMessages, setCatalogMessages] = useState<Record<string, string>>({});
  const [catalogRole, setCatalogRole] = useState("");
  const acceptCatalog = useCallback((id: string, models: string[]) => setCatalogs(old => ({ ...old, [id]: models })), []);
  const selectedAccounts = JSON.stringify([...new Set(Object.values(drafts).filter(value => value.provider === "chatgpt_subscription" && value.account_id).map(value => value.account_id!))].sort());
  useEffect(() => {
    const controller = new AbortController();
    for (const id of JSON.parse(selectedAccounts) as string[]) {
      api.listChatGPTModels(id, controller.signal).then(models => { if (!controller.signal.aborted) acceptCatalog(id, models.map(item => item.id)); }).catch(() => { /* The explicit read button offers retry and an error message. */ });
    }
    return () => controller.abort();
  }, [selectedAccounts, acceptCatalog]);
  async function readModels(role: string) {
    const value = drafts[role];
    if (value.provider !== "chatgpt_subscription") { onFetch(role); return; }
    if (!value.account_id) { setCatalogMessages(old => ({ ...old, [role]: "请先选择已连接的账号。" })); return; }
    setCatalogRole(role); setCatalogMessages(old => ({ ...old, [role]: "正在读取订阅模型…" }));
    try { const models = await api.listChatGPTModels(value.account_id); acceptCatalog(value.account_id, models.map(item => item.id)); setCatalogMessages(old => ({ ...old, [role]: models.length ? `已读取 ${models.length} 个可用模型。` : "此账号暂未返回可用模型。" })); }
    catch (error) { setCatalogMessages(old => ({ ...old, [role]: error instanceof Error ? error.message : "模型读取失败，请重试。" })); }
    finally { setCatalogRole(""); }
  }
  const [checking, setChecking] = useState("");
  const [checks, setChecks] = useState<Record<string, string>>({});
  const busy = Boolean(fetchingRole || savingRole || checking || catalogRole);
  async function check(role: string, value: ModelDraft) {
    setChecking(role); setChecks(old => ({ ...old, [role]: "正在发送一条简短的测试请求…" }));
    try { const result = await api.checkChatGPT(value.account_id ?? "", value.model); setChecks(old => ({ ...old, [role]: result.message })); }
    catch (error) { setChecks(old => ({ ...old, [role]: error instanceof Error ? error.message : "订阅连接测试未完成。" })); }
    finally { setChecking(""); }
  }
  return <AevoraDialog title="模型配置" eyebrow="DAILY · MODEL SETTINGS"
    description="为日常对话与后台任务配置模型，各项配置独立保存。" onClose={onClose}>
    <div className="aevora-model-settings">
      <p className="aevora-model-note"><span aria-hidden="true">◇</span>API 连接与 ChatGPT 订阅独立保存。密钥和授权凭据仅保存在服务器私有目录中。</p>
      {profiles.some(profile => ["assistant_primary", "assistant_secondary"].includes(profile.role)) && <ChatGPTConnections onAccounts={setAccounts} onCatalog={acceptCatalog} />}
      {profiles.map((profile, index) => {
        const value = drafts[profile.role];
        if (!value) return null;
        const subscription = value.provider === "chatgpt_subscription";
        const chatRole = ["assistant_primary", "assistant_secondary"].includes(profile.role);
        const models = subscription ? catalogs[value.account_id ?? ""] ?? [] : availableModels[profile.role] ?? [];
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
            {chatRole && <label className="aevora-field">接入方式<select aria-label="接入方式" value={value.provider ?? "openai_compatible"} onChange={e => {
              const provider = e.target.value;
              const choice = profile.connections?.[provider === "chatgpt_subscription" ? "chatgpt_subscription" : "openai_compatible"];
              setChecks(old => ({ ...old, [profile.role]: "" }));
              onChange(profile.role, { provider, base_url: choice?.base_url ?? (provider === "chatgpt_subscription" ? "https://api.openai.com/v1" : profile.provider !== "chatgpt_subscription" ? profile.base_url : ""),
                model: choice?.model ?? (provider === profile.provider ? profile.model : ""), account_id: choice?.account_id ?? (provider === "chatgpt_subscription" ? accounts.find(account => account.connected && account.plan_enabled)?.id ?? "" : ""), api_key: "", clear_credential: false,
                model_context_tokens: choice?.model_context_tokens ?? "",
                max_input_tokens: choice?.max_input_tokens ?? (provider === "chatgpt_subscription" ? 110000 : ""), hard_input_tokens: choice?.hard_input_tokens ?? (provider === "chatgpt_subscription" ? 110000 : "") });
            }}><option value="openai_compatible">API · OpenAI 兼容接口</option><option value="chatgpt_subscription">ChatGPT 订阅</option></select><small>切换后需要保存才会生效，原有 API 配置会保留。</small></label>}
            {subscription && <label className="aevora-field">ChatGPT 账号<select aria-label="ChatGPT 账号" value={value.account_id ?? ""} onChange={e => { onChange(profile.role, { account_id: e.target.value, model: "" }); setChecks(old => ({ ...old, [profile.role]: "" })); }}><option value="">请选择已连接的账号</option>{accounts.map(account => <option key={account.id} value={account.id} disabled={!account.connected || !account.plan_enabled}>{account.label} · {account.id.slice(0, 6)}{!account.connected ? "（需重新连接）" : !account.plan_enabled ? "（未允许使用订阅）" : ""}</option>)}</select></label>}
            {!subscription && <label className="aevora-field">接口地址<input value={value.base_url} onChange={(e) => onChange(profile.role, { base_url: e.target.value })} placeholder="https://provider.example/v1" autoCapitalize="none" spellCheck={false} /></label>}
            <label className="aevora-field">模型名称<span className="aevora-select-wrap"><select aria-label="模型名称" value={value.model} onChange={(e) => onChange(profile.role, { model: e.target.value })}>
              <option value="">先拉取模型列表并选择</option>
              {value.model && !models.includes(value.model) && <option value={value.model}>{value.model}（当前配置）</option>}
              {models.map((model) => <option key={model} value={model}>{model}</option>)}
            </select><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 10 5 5 5-5" /></svg></span></label>
            {!subscription && <label className="aevora-field">API 密钥<input type="password" autoComplete="new-password" value={value.api_key} onChange={(e) => onChange(profile.role, { api_key: e.target.value })} placeholder={(profile.connections?.openai_compatible.credential_configured ?? profile.credential_configured) ? "已配置；留空则保持不变" : "输入 API 密钥"} /></label>}
            {!subscription && (profile.connections?.openai_compatible.credential_configured ?? profile.credential_configured) && <label className="aevora-check"><input type="checkbox" checked={value.clear_credential} onChange={(e) => onChange(profile.role, { clear_credential: e.target.checked })} />清除已保存密钥</label>}
            {subscription && <label className="aevora-field">模型上下文窗口 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.model_context_tokens} onChange={e => onChange(profile.role, { model_context_tokens: e.target.value })} placeholder="按模型官方规格填写" /><small>订阅模型列表可能不提供容量。起始输入限制为 110000 tokens，请按实际模型调整；容量未知时会明确提示。</small></label>}
            <div className="aevora-model-capacity">
              <label className="aevora-field">工作窗口 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.max_input_tokens} onChange={(e) => onChange(profile.role, { max_input_tokens: e.target.value })} placeholder="缺省 200000" /><small>保留模式使用此窗口</small></label>
              <label className="aevora-field">输入硬墙 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.hard_input_tokens} onChange={(e) => onChange(profile.role, { hard_input_tokens: e.target.value })} placeholder="缺省 900000" /><small>须低于模型实际窗口减输出预留</small></label>
            </div>
          </fieldset>
          <div className="aevora-model-actions">
            <button type="button" className="aevora-button is-secondary" disabled={busy} onClick={() => void readModels(profile.role)}>{fetchingRole === profile.role || catalogRole === profile.role ? "正在读取…" : subscription ? "读取订阅模型" : "保存接口并拉取模型"}</button>
            <button type="button" className="aevora-button is-primary" disabled={busy || !value.model} onClick={() => onSave(profile.role)}>{savingRole === profile.role ? "正在保存…" : "保存模型配置"}</button>
          </div>
          {subscription && catalogMessages[profile.role] && <p className="aevora-notice" role="status">{catalogMessages[profile.role]}</p>}
          {subscription && <div className="aevora-subscription-check"><button className="aevora-button is-secondary" disabled={busy || !value.account_id || !value.model} onClick={() => void check(profile.role, value)}>{checking === profile.role ? "正在测试…" : "测试订阅连接"}</button><small>发送一条简短请求，会使用少量订阅额度。</small>{checks[profile.role] && <p role="status">{checks[profile.role]}</p>}</div>}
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
