import { FormEvent, useEffect, useState } from "react";
import * as api from "../api";
import type { DailyToolPackage } from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };
type Preference = { enabled: boolean; fixed_injection: boolean; allowed_tools: string[] };

export default function ToolPackagesPanel({ personaId, onError }: Props) {
  const [packages, setPackages] = useState<DailyToolPackage[]>([]);
  const [preferences, setPreferences] = useState<Record<string, Preference>>({});
  const [form, setForm] = useState({ label: "", summary: "", instructions: "", endpoint: "", token: "" });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  async function refresh() {
    setLoading(true);
    try {
      const items = await api.listDailyToolPackages(personaId);
      setPackages(items);
      setPreferences(Object.fromEntries(items.map((item) => [item.id, {
        enabled: item.persona_enabled,
        fixed_injection: item.fixed_injection,
        allowed_tools: item.tools.filter((tool) => tool.allowed).map((tool) => tool.name),
      }])));
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取工具包目录失败");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { void refresh(); }, [personaId]);

  function update(id: string, delta: Partial<Preference>) {
    setPreferences((old) => ({ ...old, [id]: { ...old[id], ...delta } }));
  }

  async function save(item: DailyToolPackage) {
    const value = preferences[item.id];
    if (!value) return;
    setSaving(true); onError(null);
    try {
      const updated = await api.updateDailyToolPackage(personaId, item.id, value);
      setPackages((items) => items.map((current) => current.id === item.id ? updated : current));
    } catch (error) {
      onError(error instanceof Error ? error.message : "保存人格工具授权失败");
    } finally { setSaving(false); }
  }

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setSaving(true); onError(null);
    try {
      await api.createDailyToolPackage(form);
      setForm({ label: "", summary: "", instructions: "", endpoint: "", token: "" });
      await refresh();
    } catch (error) {
      onError(error instanceof Error ? error.message : "连接或添加工具包失败");
    } finally { setSaving(false); }
  }

  async function remove(item: DailyToolPackage) {
    if (!window.confirm(`移除“${item.label}”？所有人格的授权都会清除。`)) return;
    setSaving(true);
    try {
      await api.deleteDailyToolPackage(item.id);
      setPackages((items) => items.filter((current) => current.id !== item.id));
      setPreferences((items) => { const next = { ...items }; delete next[item.id]; return next; });
    }
    catch (error) { onError(error instanceof Error ? error.message : "移除工具包失败"); }
    finally { setSaving(false); }
  }

  // 目录更新是显式动作：刷新后重新读一次，拿回本人格的授权标记。
  async function refreshCatalog(item: DailyToolPackage) {
    setSaving(true); onError(null);
    try {
      const result = await api.refreshDailyToolPackage(item.id);
      await refresh();
      if (result.grants_carried === 0 && result.catalog_changed) {
        onError("目录已换版：参数结构变了的工具需要重新授权。");
      }
    } catch (error) {
      onError(error instanceof Error ? error.message : "刷新工具目录失败");
      await refresh();
    } finally { setSaving(false); }
  }

  return <div className="daily-form daily-tool-packages">
    <p className="daily-muted">只添加你信任的 HTTPS MCP 服务。授权并启用后，包内已授权工具会整包提供给聊天模型，无需再区分常用程度。工具过多或说明过长时仍受上下文容量限制。服务凭据只保存在服务器。</p>
    {loading ? <p className="daily-muted">正在刷新工具目录…</p> : packages.map((item) => {
      const pref = preferences[item.id] ?? { enabled: false, fixed_injection: false, allowed_tools: [] };
      return <section className="daily-profile-card" key={item.id}>
        <div className="daily-profile-head"><strong>{item.label}</strong><span>{item.endpoint_host}</span></div>
        <p>{item.summary}</p>
        {item.instructions && <p className="daily-muted">使用说明：{item.instructions}</p>}
        {item.last_error && <p className="daily-model-error" role="status">目录刷新失败，显示上次缓存：{item.last_error}</p>}
        <label className="daily-check"><input type="checkbox" checked={pref.enabled} onChange={(e) => update(item.id, { enabled: e.target.checked, fixed_injection: e.target.checked ? pref.fixed_injection : false })} />允许当前人格调用此工具包</label>
        <h4>可调用工具（逐项授权）</h4>
        {item.tools.map((tool) => <label className="daily-tool-option" key={tool.name}>
          <input type="checkbox" checked={pref.allowed_tools.includes(tool.name)} onChange={(e) => update(item.id, {
            allowed_tools: e.target.checked ? [...new Set([...pref.allowed_tools, tool.name])] : pref.allowed_tools.filter((name) => name !== tool.name),
          })} />
          <span><strong>{tool.title}</strong><small>{tool.name} · {tool.description || "没有说明"}</small></span>
        </label>)}
        <div className="daily-profile-actions"><button className="daily-primary" disabled={saving} onClick={() => void save(item)}>保存此人格设置</button><button className="daily-secondary" disabled={saving} onClick={() => void refreshCatalog(item)}>刷新目录</button><button className="daily-secondary" disabled={saving} onClick={() => void remove(item)}>移除工具包</button></div>
        <small className="daily-muted">最近刷新：{item.last_refreshed_at ?? "尚无"} · 凭据{item.credential_configured ? "已配置" : "未配置"}{item.status && item.status !== "ready" ? ` · 状态：${item.status}` : ""}</small>
        {!!item.restricted_tools?.length && <small className="daily-warn-text" role="status">工具可用性 warning：{item.restricted_tools.map((entry) => `${entry.name || "未具名"}（${entry.reason}）`).join("；")}</small>}
        {!!item.validation_warnings?.length && <small className="daily-warn-text" role="status">兼容模式 warning（工具仍可用）：{item.validation_warnings.map((entry) => `${entry.name || "未具名"}（${entry.reason}）`).join("；")}</small>}
      </section>;
    })}
    {!loading && !packages.length && <p className="daily-muted">尚未添加工具包。未提供可用工具的服务不会被保存。</p>}
    <form className="daily-profile-card" onSubmit={(event) => void add(event)}>
      <h3>添加远程 MCP 工具包</h3>
      <label>名称<input required maxLength={120} value={form.label} onChange={(e) => setForm({ ...form, label: e.target.value })} /></label>
      <label>用途说明<input required maxLength={500} value={form.summary} onChange={(e) => setForm({ ...form, summary: e.target.value })} /></label>
      <label>使用说明（给模型看的简短说明）<textarea maxLength={4000} rows={3} value={form.instructions} onChange={(e) => setForm({ ...form, instructions: e.target.value })} /></label>
      <label>MCP HTTPS 地址<input required type="url" placeholder="https://tools.example/mcp" value={form.endpoint} onChange={(e) => setForm({ ...form, endpoint: e.target.value })} /></label>
      <label>Bearer 凭据（如服务需要）<input type="password" autoComplete="new-password" value={form.token} onChange={(e) => setForm({ ...form, token: e.target.value })} /></label>
      <button className="daily-primary" disabled={saving || !form.label.trim() || !form.endpoint.trim()}>{saving ? "连接并读取目录…" : "连接并添加"}</button>
    </form>
  </div>;
}
