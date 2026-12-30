import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { ChatGPTAccount, DailyModelPreset, DailyModelProfile, DailyPersona } from "../api";
import SearchApiCard from "./SearchApiCard";
import ChatGPTConnections from "./ChatGPTConnections";
import AevoraDialog from "../ui/AevoraDialog";
import "./DailyModelSettings.css";

export type ModelDraft = {
  temperature?: string | number;
  reasoning_effort?:string; background_reasoning_effort?:string;
  provider?: string; account_id?: string; model_context_tokens: string | number;
  base_url: string; model: string; api_key: string; preset_id?: string; clear_credential: boolean;
  max_input_tokens: string | number; hard_input_tokens: string | number;
  /** 精排协议（仅 reranker）：聊天模型打分，或专用 rerank 接口。 */
  protocol: "chat" | "api";
  /** 精排阈值（0–1，仅 reranker）：两种协议尺度不同，各自校准。 */
  threshold: string | number;
};
export type ModelNotice = { kind: "success" | "error"; message: string };
type Props = {
  profiles: DailyModelProfile[];
  presets?: DailyModelPreset[];
  drafts: Record<string, ModelDraft>;
  availableModels: Record<string, string[]>;
  notices: Record<string, ModelNotice>;
  fetchingRole: string;
  savingRole: string;
  onChange: (role: string, patch: Partial<ModelDraft>) => void;
  onFetch: (role: string) => void;
  onSave: (role: string) => void;
  onDeletePreset?: (presetId: string) => void;
  onClose: () => void;
};

function ReasoningControl({value,onChange,label="思考设置"}:{value:ModelDraft;onChange:(patch:Partial<ModelDraft>)=>void;label?:string}) {
  const [options,setOptions]=useState<string[]>(['default']);
  const [error,setError]=useState(false);
  useEffect(()=>{ const controller=new AbortController();setError(false);
    api.getReasoningOptions(value.model,value.provider??'openai_compatible',controller.signal)
      .then(data=>{if(!controller.signal.aborted)setOptions(data.options);})
      .catch(()=>{if(!controller.signal.aborted)setError(true);});
    return()=>controller.abort();
  },[value.model,value.provider]);
  const labels:Record<string,string>={default:'跟随平台',enabled:'开启思考',disabled:'关闭思考',low:'low',medium:'medium',high:'high',xhigh:'xhigh',max:'max'};
  return <label className="aevora-field">{label}<select aria-label={label} value={value.reasoning_effort??'default'} onChange={e=>onChange({reasoning_effort:e.target.value})}>
    {[...new Set([...options,value.reasoning_effort??'default'])].map(v=><option key={v} value={v}>{labels[v]??v}{!options.includes(v)?'（请重新确认）':''}</option>)}
  </select><small>{error?'暂时无法读取可用设置，保存时会再次校验。':options.length===1?'当前模型暂未接入手动调节，保持平台默认。':'保存后下一轮生效；同轮工具续答沿用此设置。'}思考内容的展开显示单独控制。</small></label>;
}

export default function DailyModelSettings({ profiles, presets = [], drafts, availableModels, notices, fetchingRole, savingRole, onChange, onFetch, onSave, onDeletePreset, onClose }: Props) {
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
  const [personas, setPersonas] = useState<DailyPersona[]>([]);
  const [bindingId, setBindingId] = useState("");
  const [bindingNotice, setBindingNotice] = useState<Record<string, string>>({});
  const hasChatRoles = profiles.some(profile => ["assistant_primary", "assistant_secondary"].includes(profile.role));
  useEffect(() => {
    if (!hasChatRoles) return;
    let alive = true;
    api.listDailyPersonas().then(list => { if (alive) setPersonas(list); }).catch(() => {});
    return () => { alive = false; };
  }, [hasChatRoles]);
  async function bindPersonaRole(personaId: string, role: "assistant_primary" | "assistant_secondary") {
    setBindingId(personaId);
    setBindingNotice(old => ({ ...old, [personaId]: "" }));
    try {
      await api.setDailyPersonaChatModelRole(personaId, role);
      setPersonas(old => old.map(p => p.id === personaId ? { ...p, chat_model_role: role } : p));
      setBindingNotice(old => ({ ...old, [personaId]: "已切换，下一轮生效" }));
    } catch (err) {
      setBindingNotice(old => ({ ...old, [personaId]: err instanceof Error ? err.message : "切换失败" }));
    } finally {
      setBindingId("");
    }
  }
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
      {hasChatRoles && <ChatGPTConnections onAccounts={setAccounts} onCatalog={acceptCatalog} />}
      {hasChatRoles && personas.length > 0 && (
        <section className="aevora-panel aevora-model-card" aria-label="按人格绑定聊天模型">
          <div className="aevora-model-card-heading">
            <span className="aevora-model-symbol" aria-hidden="true">✦</span>
            <div><span className="aevora-eyebrow">PERSONA ROUTING</span><h3>按人格绑定聊天模型</h3></div>
            <span className="aevora-badge is-current">立即生效</span>
          </div>
          <p className="aevora-notice">为每个人格单独指定使用「主聊天模型」或「第二聊天模型」；未配置第二聊天模型时不会静默回退到主模型。</p>
          <div className="aevora-model-fields">
            {personas.map(p => {
              const primaryModel = profiles.find(x => x.role === "assistant_primary")?.model;
              const secondaryModel = profiles.find(x => x.role === "assistant_secondary")?.model;
              return (
                <label key={p.id} className="aevora-field">
                  {p.label}
                  <select
                    aria-label={`${p.label} 聊天模型`}
                    value={p.chat_model_role || "assistant_primary"}
                    disabled={bindingId === p.id}
                    onChange={e => void bindPersonaRole(p.id, e.target.value as "assistant_primary" | "assistant_secondary")}
                  >
                    <option value="assistant_primary">主聊天模型{primaryModel ? `（${primaryModel}）` : ""}</option>
                    <option value="assistant_secondary">第二聊天模型{secondaryModel ? `（${secondaryModel}）` : "（尚未配置）"}</option>
                  </select>
                  {bindingNotice[p.id] && <small>{bindingNotice[p.id]}</small>}
                </label>
              );
            })}
          </div>
        </section>
      )}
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
            <span className={`aevora-badge ${profile.used_in_daily_chat ? "is-current" : ""}`}>{profile.role === "cognition_processing" ? "认知整理专用" : profile.role === "user_profile" ? "用户近况专用" : profile.role === "reading_processing" ? "阅读整理专用" : profile.role === "nightly_processing" ? "夜间整理专用" : profile.role === "assistant_secondary" ? "可按人格绑定" : profile.used_in_daily_chat ? "日常聊天使用中" : "预留配置"}</span>
          </div>
          {profile.role === "cognition_processing" && <p className="aevora-notice">用于反思心语卡整理、月度认知整理规划／正文生成与核心记忆常驻评估；未配置时不会借用主聊天模型。</p>}
          {profile.role === "user_profile" && <p className="aevora-notice">用于共享用户近况的逐消息维护与手动七日初始化；未配置时不会借用主聊天模型。自动维护还需在用户近况页开启。</p>}
          {profile.role === "nightly_processing" && <p className="aevora-notice">用于夜间主题规划、覆盖核对和摘要生成。接口、密钥、温度与思考设置独立保存；未配置时不会借用主聊天模型。</p>}
          {profile.role === "reading_processing" && <p className="aevora-notice">用于列车读书室的章节摘要、阶段摘要、事实版本整理与批注摘要。接口、密钥、温度与思考设置独立保存；未配置时不会借用主聊天模型，也不会改写日常长期记忆。</p>}
          <fieldset className="aevora-model-fields" disabled={busy}>
            <legend className="aevora-visually-hidden">{profile.title}配置项</legend>
            {chatRole && <label className="aevora-field">接入方式<select aria-label="接入方式" value={value.provider ?? "openai_compatible"} onChange={e => {
              const provider = e.target.value;
              const choice = profile.connections?.[provider === "chatgpt_subscription" ? "chatgpt_subscription" : "openai_compatible"];
              setChecks(old => ({ ...old, [profile.role]: "" }));
              onChange(profile.role, { provider, base_url: choice?.base_url ?? (provider === "chatgpt_subscription" ? "https://api.openai.com/v1" : profile.provider !== "chatgpt_subscription" ? profile.base_url : ""),
                reasoning_effort: choice?.reasoning_effort ?? "default", background_reasoning_effort:choice?.background_reasoning_effort??"default",
                temperature: provider === "chatgpt_subscription" ? "" : choice?.temperature ?? "",
                model: choice?.model ?? (provider === profile.provider ? profile.model : ""), account_id: choice?.account_id ?? (provider === "chatgpt_subscription" ? accounts.find(account => account.connected && account.plan_enabled)?.id ?? "" : ""), api_key: "", clear_credential: false,
                model_context_tokens: choice?.model_context_tokens ?? "",
                max_input_tokens: choice?.max_input_tokens ?? (provider === "chatgpt_subscription" ? 110000 : ""), hard_input_tokens: choice?.hard_input_tokens ?? (provider === "chatgpt_subscription" ? 110000 : "") });
            }}><option value="openai_compatible">API · OpenAI 兼容接口</option><option value="chatgpt_subscription">ChatGPT 订阅</option></select><small>切换后需要保存才会生效，原有 API 配置会保留。</small></label>}
            {subscription && <label className="aevora-field">ChatGPT 账号<select aria-label="ChatGPT 账号" value={value.account_id ?? ""} onChange={e => { onChange(profile.role, { account_id: e.target.value, model: "", reasoning_effort:"default",background_reasoning_effort:"default" }); setChecks(old => ({ ...old, [profile.role]: "" })); }}><option value="">请选择已连接的账号</option>{accounts.map(account => <option key={account.id} value={account.id} disabled={!account.connected || !account.plan_enabled}>{account.label} · {account.id.slice(0, 6)}{!account.connected ? "（需重新连接）" : !account.plan_enabled ? "（未允许使用订阅）" : ""}</option>)}</select></label>}
            {!subscription && presets.length > 0 && <label className="aevora-field">复用已保存连接<div style={{ display: "flex", gap: "8px", alignItems: "center" }}><select aria-label="复用已保存连接" style={{ flex: 1, minWidth: 0 }} value={value.preset_id ?? ""} onChange={(e) => {
              const pid = e.target.value;
              const picked = presets.find((p) => p.id === pid);
              if (!picked) { onChange(profile.role, { preset_id: "" }); return; }
              onChange(profile.role, { preset_id: picked.id, base_url: picked.base_url, api_key: "", clear_credential: false, model: "", reasoning_effort: "default", background_reasoning_effort: "default", temperature: "" });
            }}><option value="">从已保存的 URL 与密钥快速填入…</option>{presets.map((p) => <option key={p.id} value={p.id}>{p.label}（{p.key_hint}）</option>)}</select>{value.preset_id && onDeletePreset && <button type="button" className="aevora-button is-secondary" onClick={() => onDeletePreset(value.preset_id!)}>移除</button>}</div><small>选中后会自动带上对应地址与服务端保存的密钥，直接点击下方「保存接口并拉取模型」即可。</small></label>}
            {!subscription && <label className="aevora-field">接口地址<input value={value.base_url} onChange={(e) => onChange(profile.role, { base_url: e.target.value, preset_id: "", reasoning_effort:"default",background_reasoning_effort:"default",temperature:"" })} placeholder="https://provider.example/v1" autoCapitalize="none" spellCheck={false} /></label>}
            <label className="aevora-field">模型名称<span className="aevora-select-wrap"><select aria-label="模型名称" value={value.model} onChange={(e) => onChange(profile.role, { model: e.target.value, reasoning_effort:"default",background_reasoning_effort:"default",temperature:"" })}>
              <option value="">先拉取模型列表并选择</option>
              {value.model && !models.includes(value.model) && <option value={value.model}>{value.model}（当前配置）</option>}
              {models.map((model) => <option key={model} value={model}>{model}</option>)}
            </select><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m7 10 5 5 5-5" /></svg></span></label>
            {!["embedding","reranker"].includes(profile.role) && <ReasoningControl value={value} onChange={patch=>onChange(profile.role,patch)} />}
            {!subscription && !["embedding","reranker"].includes(profile.role) && <label className="aevora-field">温度<input aria-label="温度" type="number" inputMode="decimal" min="0" max="2" step="0.1" value={value.temperature ?? ""} onChange={e=>onChange(profile.role,{temperature:e.target.value})} placeholder="跟随平台默认" /><small>留空不传温度；可填 0–2，具体支持范围由模型接口决定。不支持时请留空。保存后下一轮生效，同轮工具续答沿用原值。{chatRole ? "复用此连接的后台任务不继承聊天温度。" : "仅用于此模型角色。"}</small></label>}
            {subscription && <p className="aevora-notice">当前订阅连接的温度跟随平台。</p>}
            {chatRole&&<ReasoningControl label="后台思考设置" value={{...value,reasoning_effort:value.background_reasoning_effort??"default"}} onChange={patch=>onChange(profile.role,{background_reasoning_effort:patch.reasoning_effort})}/>}
            {!subscription && <label className="aevora-field">API 密钥<input type="password" autoComplete="new-password" value={value.api_key} onChange={(e) => onChange(profile.role, { api_key: e.target.value, preset_id: "" })} placeholder={value.preset_id ? `已选用已保存连接密钥（${presets.find((p) => p.id === value.preset_id)?.key_hint ?? "已保存"}），无需重填` : (profile.connections?.openai_compatible.credential_configured ?? profile.credential_configured) ? "已配置；留空则保持不变" : "输入 API 密钥"} /></label>}
            {!subscription && (profile.connections?.openai_compatible.credential_configured ?? profile.credential_configured) && <label className="aevora-check"><input type="checkbox" checked={value.clear_credential} onChange={(e) => onChange(profile.role, { clear_credential: e.target.checked })} />清除已保存密钥</label>}
            {subscription && <label className="aevora-field">模型上下文窗口 <span className="aevora-field-unit">tokens · 可选</span><input inputMode="numeric" value={value.model_context_tokens} onChange={e => onChange(profile.role, { model_context_tokens: e.target.value })} placeholder="按模型官方规格填写" /><small>订阅模型列表可能不提供容量。起始输入限制为 110000 tokens，请按实际模型调整；容量未知时会明确提示。</small></label>}
            {profile.role === "reranker" && <div className="aevora-model-capacity">
              <label className="aevora-field">精排协议<select aria-label="精排协议" value={value.protocol} onChange={(e) => onChange(profile.role, { protocol: e.target.value as "chat" | "api" })}>
                <option value="api">专用 rerank 接口（推荐）</option>
                <option value="chat">聊天模型打分（兼容）</option>
              </select><small>专用接口失败时不会退回聊天打分，本轮改用保守检索。</small></label>
              <label className="aevora-field">精排阈值 <span className="aevora-field-unit">0–1 · 可选</span><input inputMode="decimal" value={value.threshold} onChange={(e) => onChange(profile.role, { threshold: e.target.value })} placeholder={value.protocol === "api" ? "缺省 0.40（专用接口校准值）" : "缺省 0.65"} /><small>两种协议的分数不可换算，换协议要重新校准。</small></label>
            </div>}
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
      <SearchApiCard />
      <p className="aevora-model-footer">每项单独保存 · 关闭窗口不会提交未保存的修改</p>
    </div>
  </AevoraDialog>;
}
