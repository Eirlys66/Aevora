import { FormEvent, useEffect, useState } from "react";
import * as api from "../api";
import type { DailyToolPackage } from "../api";
import { ToolExperiencesSection } from "./ToolExperiencesSection";
import "./ToolPackagesPanel.css";

type Props = {
  personaId: string;
  initialPackageId?: string;
  initialSection?: "experiences";
  initialExpTab?: "personal" | "shared" | "proposed" | "inactive";
  onError: (message: string | null) => void;
};
type Preference = { enabled: boolean; fixed_injection: boolean; on_demand: boolean; allowed_tools: string[] };

const AUTO_COLLAPSE_THRESHOLD = 6;

function isPackageDirty(item: DailyToolPackage, pref: Preference): boolean {
  if (pref.enabled !== item.persona_enabled) return true;
  if (pref.fixed_injection !== item.fixed_injection) return true;
  if (pref.on_demand !== Boolean(item.on_demand)) return true;
  const orig = item.tools.filter((t) => t.allowed).map((t) => t.name).sort();
  const next = [...pref.allowed_tools].sort();
  if (orig.length !== next.length) return true;
  return orig.some((name, idx) => name !== next[idx]);
}

export default function ToolPackagesPanel({
  personaId,
  initialPackageId,
  initialSection,
  initialExpTab,
  onError,
}: Props) {
  const [packages, setPackages] = useState<DailyToolPackage[]>([]);
  const [preferences, setPreferences] = useState<Record<string, Preference>>({});
  const [expandedTools, setExpandedTools] = useState<Record<string, boolean>>({});
  const [searchByPkg, setSearchByPkg] = useState<Record<string, string>>({});
  const [addOpen, setAddOpen] = useState(false);
  const [savedPkgId, setSavedPkgId] = useState<string | null>(null);
  const [form, setForm] = useState({ label: "", summary: "", instructions: "", endpoint: "", token: "" });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const missingTargetNotice =
    !loading && Boolean(initialPackageId) && !packages.some((item) => item.id === initialPackageId);

  async function refresh() {
    setLoading(true);
    try {
      const items = await api.listDailyToolPackages(personaId);
      setPackages(items);
      setPreferences(Object.fromEntries(items.map((item) => [item.id, {
        enabled: item.persona_enabled,
        fixed_injection: item.fixed_injection,
        on_demand: Boolean(item.on_demand),
        allowed_tools: item.tools.filter((tool) => tool.allowed).map((tool) => tool.name),
      }])));
      setExpandedTools((prev) => {
        const next: Record<string, boolean> = {};
        for (const item of items) {
          next[item.id] = prev[item.id] ?? (item.tools.length <= AUTO_COLLAPSE_THRESHOLD);
        }
        return next;
      });
      if (items.length === 0) setAddOpen(true);
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取工具包目录失败");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    setSavedPkgId(null);
    void refresh();
  }, [personaId]);

  function update(id: string, delta: Partial<Preference>) {
    setSavedPkgId((prev) => (prev === id ? null : prev));
    setPreferences((old) => ({ ...old, [id]: { ...old[id], ...delta } }));
  }

  async function save(item: DailyToolPackage) {
    const value = preferences[item.id];
    if (!value) return;
    setSaving(true); onError(null);
    try {
      const updated = await api.updateDailyToolPackage(personaId, item.id, value);
      setPackages((items) => items.map((current) => current.id === item.id ? updated : current));
      setPreferences((old) => ({
        ...old,
        [item.id]: {
          enabled: updated.persona_enabled,
          fixed_injection: updated.fixed_injection,
          on_demand: Boolean(updated.on_demand),
          allowed_tools: updated.tools.filter((tool) => tool.allowed).map((tool) => tool.name),
        },
      }));
      setSavedPkgId(item.id);
    } catch (error) {
      onError(error instanceof Error ? error.message : "保存人格工具授权失败");
    } finally { setSaving(false); }
  }

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setSaving(true); onError(null);
    try {
      await api.createDailyToolPackage(form);
      setForm({ label: "", summary: "", instructions: "", endpoint: "", token: "" });
      setAddOpen(false);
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

  return (
    <div className="daily-form daily-tool-packages tp-panel">
      <div className="tp-intro-bar">
        <p className="tp-intro-text">
          只添加你信任的 HTTPS MCP 服务。授权并启用后，包内已勾选工具将提供给当前人格；凭据仅保存在服务器。
        </p>
        <button
          type="button"
          className={`tp-btn ${addOpen ? "tp-btn--ghost" : "tp-btn--primary"}`}
          aria-expanded={addOpen}
          onClick={() => setAddOpen((v) => !v)}
        >
          {addOpen ? "收起添加表单" : "+ 添加工具包"}
        </button>
      </div>

      {addOpen && (
        <form className="tp-card tp-add-form" onSubmit={(event) => void add(event)}>
          <div className="tp-card-head">
            <h3>添加远程 MCP 工具包</h3>
          </div>
          <label className="tp-field">
            <span>名称</span>
            <input required maxLength={120} value={form.label} onChange={(e) => setForm({ ...form, label: e.target.value })} placeholder="例如：Notion / 日历服务" />
          </label>
          <label className="tp-field">
            <span>用途说明</span>
            <input required maxLength={500} value={form.summary} onChange={(e) => setForm({ ...form, summary: e.target.value })} placeholder="简短描述这个工具包做什么" />
          </label>
          <label className="tp-field">
            <span>使用说明（给模型看的简短说明）</span>
            <textarea maxLength={4000} rows={3} value={form.instructions} onChange={(e) => setForm({ ...form, instructions: e.target.value })} placeholder="可选：调用时机或注意事项" />
          </label>
          <label className="tp-field">
            <span>MCP HTTPS 地址</span>
            <input required type="url" placeholder="https://tools.example/mcp" value={form.endpoint} onChange={(e) => setForm({ ...form, endpoint: e.target.value })} />
          </label>
          <label className="tp-field">
            <span>Bearer 凭据（如服务需要）</span>
            <input type="password" autoComplete="new-password" value={form.token} onChange={(e) => setForm({ ...form, token: e.target.value })} />
          </label>
          <div className="tp-actions">
            <button type="submit" className="tp-btn tp-btn--primary" disabled={saving || !form.label.trim() || !form.endpoint.trim()}>
              {saving ? "连接并读取目录…" : "连接并添加"}
            </button>
            {packages.length > 0 && (
              <button type="button" className="tp-btn tp-btn--ghost" disabled={saving} onClick={() => setAddOpen(false)}>
                取消
              </button>
            )}
          </div>
        </form>
      )}

      {missingTargetNotice && (
        <p className="daily-model-error tp-alert" role="status">
          通知指向的工具包已不存在或当前不可用，已为您展示当前可用工具包。
        </p>
      )}

      {loading ? (
        <div className="tp-empty">正在刷新工具目录…</div>
      ) : !packages.length ? (
        <div className="tp-empty">尚未添加工具包。未提供可用工具的服务不会被保存。</div>
      ) : (
        <div className="tp-list">
          {packages.map((item) => {
            const pref = preferences[item.id] ?? { enabled: false, fixed_injection: false, on_demand: false, allowed_tools: [] };
            const allowedSet = new Set(pref.allowed_tools);
            const selectedCount = item.tools.filter((t) => allowedSet.has(t.name)).length;
            const totalCount = item.tools.length;
            const isExpanded = expandedTools[item.id] ?? (totalCount <= AUTO_COLLAPSE_THRESHOLD);
            const query = (searchByPkg[item.id] ?? "").trim().toLowerCase();
            const visibleTools = query
              ? item.tools.filter((t) =>
                  t.title.toLowerCase().includes(query)
                  || t.name.toLowerCase().includes(query)
                  || (t.description ?? "").toLowerCase().includes(query),
                )
              : item.tools;
            const dirty = isPackageDirty(item, pref);
            const selectedPreview = item.tools
              .filter((t) => allowedSet.has(t.name))
              .slice(0, 3)
              .map((t) => t.title || t.name);

            return (
              <section className={`tp-card${pref.enabled ? " tp-card--enabled" : ""}`} key={item.id}>
                <div className="tp-card-head">
                  <div className="tp-card-title-group">
                    <strong>{item.label}</strong>
                    <span className={`tp-pill ${pref.enabled ? "tp-pill--on" : "tp-pill--off"}`}>
                      {pref.enabled ? (pref.on_demand ? "按需加载" : "常驻启用") : "未启用"}
                    </span>
                    <span className="tp-pill tp-pill--count">
                      已选 {selectedCount} / {totalCount}
                    </span>
                  </div>
                  <span className="tp-host">{item.endpoint_host}</span>
                </div>

                {item.summary && <p className="tp-summary">{item.summary}</p>}
                {item.instructions && <p className="tp-instructions">使用说明：{item.instructions}</p>}
                {item.last_error && (
                  <p className="daily-model-error tp-alert" role="status">
                    目录刷新失败，显示上次缓存：{item.last_error}
                  </p>
                )}

                <label className="tp-enable-row">
                  <input
                    type="checkbox"
                    checked={pref.enabled}
                    onChange={(e) => update(item.id, {
                      enabled: e.target.checked,
                      fixed_injection: e.target.checked ? pref.fixed_injection : false,
                      on_demand: e.target.checked ? pref.on_demand : false,
                    })}
                  />
                  <span>允许当前人格调用此工具包</span>
                </label>

                {pref.enabled && (
                  <label className="tp-enable-row">
                    <input
                      type="checkbox"
                      checked={pref.on_demand}
                      onChange={(e) => update(item.id, { on_demand: e.target.checked })}
                    />
                    <span>收进按需目录（只在目录展示 1 行简介，不展开进工具列表、不破坏缓存前缀；需要时按需查参数或直接通过 call_package_tool 调用）</span>
                  </label>
                )}

                <div className="tp-tools-box">
                  <div className="tp-tools-head">
                    <h4>可调用工具（已授权 {selectedCount} / {totalCount}）</h4>
                    <button
                      type="button"
                      className="tp-toggle-btn"
                      aria-expanded={isExpanded}
                      onClick={() => setExpandedTools((prev) => ({ ...prev, [item.id]: !isExpanded }))}
                    >
                      {isExpanded ? "收起列表" : `展开勾选 (${totalCount})`}
                    </button>
                  </div>

                  {!isExpanded ? (
                    <div className="tp-collapsed-summary">
                      {selectedCount === 0
                        ? "当前未勾选任何工具，点击右侧「展开勾选」选择。"
                        : `已勾选：${selectedPreview.join("、")}${selectedCount > selectedPreview.length ? ` 等 ${selectedCount} 项` : ""}`}
                    </div>
                  ) : (
                    <>
                      <div className="tp-tools-controls">
                        {totalCount > AUTO_COLLAPSE_THRESHOLD && (
                          <input
                            type="search"
                            className="tp-search"
                            aria-label={`筛选 ${item.label} 工具`}
                            placeholder="筛选工具名称或说明…"
                            value={searchByPkg[item.id] ?? ""}
                            onChange={(e) => setSearchByPkg((prev) => ({ ...prev, [item.id]: e.target.value }))}
                          />
                        )}
                        <div className="tp-batch-btns">
                          <button
                            type="button"
                            className="tp-mini-btn"
                            onClick={() => {
                              const next = new Set(pref.allowed_tools);
                              visibleTools.forEach((t) => next.add(t.name));
                              update(item.id, { allowed_tools: Array.from(next) });
                            }}
                          >
                            {query ? `全选匹配 (${visibleTools.length})` : "全选"}
                          </button>
                          <button
                            type="button"
                            className="tp-mini-btn"
                            disabled={selectedCount === 0}
                            onClick={() => {
                              if (!query) {
                                update(item.id, { allowed_tools: [] });
                              } else {
                                const removeSet = new Set(visibleTools.map((t) => t.name));
                                update(item.id, { allowed_tools: pref.allowed_tools.filter((n) => !removeSet.has(n)) });
                              }
                            }}
                          >
                            {query ? "清空匹配" : "清空"}
                          </button>
                        </div>
                      </div>

                      <div className="tp-tools-scroll">
                        {visibleTools.length === 0 ? (
                          <div className="tp-tools-empty">没有匹配“{searchByPkg[item.id]}”的工具</div>
                        ) : (
                          visibleTools.map((tool) => {
                            const checked = allowedSet.has(tool.name);
                            return (
                              <label className={`daily-tool-option tp-tool-row${checked ? " tp-tool-row--checked" : ""}`} key={tool.name}>
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  onChange={(e) => update(item.id, {
                                    allowed_tools: e.target.checked
                                      ? [...new Set([...pref.allowed_tools, tool.name])]
                                      : pref.allowed_tools.filter((name) => name !== tool.name),
                                  })}
                                />
                                <span className="tp-tool-body">
                                  <span className="tp-tool-title-line">
                                    <strong>{tool.title || tool.name}</strong>
                                    <code>{tool.name}</code>
                                  </span>
                                  <small title={tool.description || "没有说明"}>
                                    {tool.description || "没有说明"}
                                  </small>
                                </span>
                              </label>
                            );
                          })
                        )}
                      </div>
                    </>
                  )}
                </div>

                <ToolExperiencesSection
                  personaId={personaId}
                  packageId={item.id}
                  packageLabel={item.label}
                  tools={item.tools}
                  initialOpen={initialSection === "experiences" && initialPackageId === item.id}
                  initialTab={initialPackageId === item.id && initialExpTab ? initialExpTab : "personal"}
                />

                <div className="tp-actions">
                  <button
                    type="button"
                    className="tp-btn tp-btn--primary"
                    disabled={saving}
                    onClick={() => void save(item)}
                  >
                    {dirty ? "保存更改" : "保存此人格设置"}
                  </button>
                  <button type="button" className="tp-btn" disabled={saving} onClick={() => void refreshCatalog(item)}>
                    刷新目录
                  </button>
                  <button type="button" className="tp-btn tp-btn--danger" disabled={saving} onClick={() => void remove(item)}>
                    移除
                  </button>
                  {savedPkgId === item.id && !dirty && <span className="tp-saved-tag" role="status">已保存</span>}
                  {dirty && <span className="tp-dirty-tag">未保存</span>}
                </div>

                <small className="tp-meta">
                  最近刷新：{item.last_refreshed_at ?? "尚无"} · 凭据{item.credential_configured ? "已配置" : "未配置"}
                  {item.status && item.status !== "ready" ? ` · 状态：${item.status}` : ""}
                </small>
                {!!item.restricted_tools?.length && (
                  <small className="daily-warn-text tp-warn" role="status">
                    工具可用性 warning：{item.restricted_tools.map((entry) => `${entry.name || "未具名"}（${entry.reason}）`).join("；")}
                  </small>
                )}
                {!!item.validation_warnings?.length && (
                  <small className="daily-warn-text tp-warn" role="status">
                    兼容模式 warning（工具仍可用）：{item.validation_warnings.map((entry) => `${entry.name || "未具名"}（${entry.reason}）`).join("；")}
                  </small>
                )}
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}
