import { useEffect, useState } from "react";
import { getSearchApi, saveSearchApi, type SearchApiSettings } from "../api";

function draftOf(value: SearchApiSettings) {
  return {
    mode: value.mode ?? "deepseek", source: value.source ?? "tavily",
    base_url: value.base_url, searxng_url: value.searxng_url ?? "", count: String(value.count),
    api_key: "", tavily_key: "", clear_credential: false, clear_tavily: false,
  };
}

export default function SearchApiCard() {
  const [saved, setSaved] = useState<SearchApiSettings>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let alive = true;
    setError("");
    void getSearchApi().then(value => { if (alive) setSaved(value); })
      .catch(() => { if (alive) setError("读取搜索设置失败"); });
    return () => { alive = false; };
  }, [retry]);
  if (error) return <p role="alert">{error} <button type="button" onClick={() => setRetry(n => n + 1)}>重试</button></p>;
  return saved ? <SearchForm initial={saved} /> : null;
}

function SearchForm({ initial }: { initial: SearchApiSettings }) {
  const [saved, setSaved] = useState(initial);
  const [draft, setDraft] = useState(() => draftOf(initial));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const alternative = draft.mode !== "deepseek";
  const deepseek = draft.mode !== "alternative";
  const tavily = alternative && draft.source === "tavily";
  const update = (patch: Partial<typeof draft>) => {
    setDraft(old => ({ ...old, ...patch })); setError(""); setNotice("");
  };

  async function save() {
    const count = Number(draft.count.trim() || saved.count);
    if (!Number.isInteger(count) || count < 1 || count > 50) {
      setError("默认结果条数必须是 1 到 50 之间的整数。"); return;
    }
    setBusy(true); setError(""); setNotice("");
    try {
      const value = await saveSearchApi({
        mode: draft.mode, source: draft.source, count,
        ...(alternative && !tavily ? { searxng_url: draft.searxng_url.trim() } : {}),
        ...(tavily ? { tavily_key: draft.tavily_key.trim() || undefined, clear_tavily: draft.clear_tavily } : {}),
        ...(deepseek ? { base_url: draft.base_url.trim(), api_key: draft.api_key.trim() || undefined,
          clear_credential: draft.clear_credential } : {}),
      });
      setSaved(value); setDraft(draftOf(value));
      setNotice(!value.configured ? "已保存。首选来源配置不完整，网页工具已停用。"
        : value.mode === "hybrid" && !value.credential_configured ? "已保存。未配置 DeepSeek 密钥，无法补查。"
        : "已保存，下一轮对话生效。");
    } catch (e) { setError(e instanceof Error ? e.message : "搜索设置保存失败"); }
    finally { setBusy(false); }
  }

  function credential(isTavily: boolean) {
    const key = isTavily ? "tavily_key" : "api_key";
    const clear = isTavily ? "clear_tavily" : "clear_credential";
    const name = isTavily ? "Tavily" : "DeepSeek";
    const configured = isTavily ? saved.tavily_configured : saved.credential_configured;
    return <>
      <label className="aevora-field">{name} 密钥<input type="password" autoComplete="new-password"
        value={draft[key]} disabled={draft[clear]} placeholder={configured ? "已配置，留空保持不变" : "输入 API 密钥"}
        onChange={e => update({ [key]: e.target.value })} /></label>
      {configured && <label className="aevora-check"><input type="checkbox" checked={draft[clear]}
        onChange={e => update({ [clear]: e.target.checked, [key]: "" })} />清除 {name} 密钥</label>}
    </>;
  }

  return <section className="aevora-panel aevora-model-card" aria-labelledby="search-api-heading">
    <div className="aevora-model-card-heading">
      <span className="aevora-model-symbol" aria-hidden="true">W</span>
      <div><span className="aevora-eyebrow">WEB ACCESS</span><h3 id="search-api-heading">搜索 API</h3></div>
      <span className="aevora-badge">{!saved.configured ? "未配置" : saved.can_fetch === false ? "仅搜索" : "搜索与正文"}</span>
    </div>
    <fieldset className="aevora-model-fields" disabled={busy}>
      <legend className="aevora-visually-hidden">搜索 API 配置项</legend>
      <label className="aevora-field">搜索模式<select value={draft.mode}
        onChange={e => update({ mode: e.target.value as typeof draft.mode })}>
        <option value="deepseek">仅用 DeepSeek</option>
        <option value="hybrid">优先其他来源，可用 DeepSeek 补查</option>
        <option value="alternative">仅用其他来源</option>
      </select></label>
      {alternative && <label className="aevora-field">首选来源<select value={draft.source}
        onChange={e => update({ source: e.target.value as typeof draft.source })}>
        <option value="tavily">Tavily Basic</option><option value="searxng">私有 SearXNG</option>
      </select></label>}
      {tavily && credential(true)}
      {alternative && !tavily && <label className="aevora-field">SearXNG 服务根地址
        <input value={draft.searxng_url} placeholder="http://127.0.0.1:8080" spellCheck={false}
          onChange={e => update({ searxng_url: e.target.value })} />
        <small>使用已开启 JSON 的私有实例。仅支持搜索，查询可能转交多个引擎。</small></label>}
      {deepseek && <>
        <label className="aevora-field">DeepSeek 接口地址<input value={draft.base_url} spellCheck={false}
          placeholder={saved.default_base_url} onChange={e => update({ base_url: e.target.value })} />
          <small>更换地址须重填或清除密钥。非本机地址须用 HTTPS。</small></label>
        {credential(false)}
      </>}
      <label className="aevora-field">默认结果条数<input type="number" min={1} max={50}
        value={draft.count} onChange={e => update({ count: e.target.value })} />
        <small>1–50 条，实际数量取决于来源。</small></label>
    </fieldset>
    <p className="aevora-notice">
      {tavily && "Tavily 搜索与正文提取都会消耗额度。仅使用免费额度时，请确认服务商未开启超额计费。"}
      {draft.mode === "hybrid" && "查询或网址可能交给两家。结果不足或失败时可补查一次，不支持的条件或正文读取可直接使用 DeepSeek。"}
      {deepseek ? "DeepSeek 可能产生费用。" : "搜索和读取都不会调用 DeepSeek。"}
    </p>
    <div className="aevora-model-actions">
      <button type="button" className="aevora-button is-primary" disabled={busy} onClick={() => void save()}>
        {busy ? "正在保存…" : "保存搜索 API"}</button>
    </div>
    {error && <p role="alert" className="aevora-notice is-error">{error}</p>}
    {notice && <p role="status" className="aevora-notice">{notice}</p>}
  </section>;
}
