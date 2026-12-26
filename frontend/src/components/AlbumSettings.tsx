import { useState } from "react";
import { request } from "../api/client";

type Preview = { backup?: boolean; image?: string; error?: string; elapsed_ms: number; provider: string };
type Config = {
  preview_token: string;
  backup_enabled: boolean; backup_limit: number; backup_used: number; codex_reset_at: number | null;
  album: boolean; generate: boolean; wake: boolean; provider: "codex" | "images";
  daily_limit: number; used_today?: number; base_url: string; model: string;
  has_key: boolean; cli_ready: boolean; cli_issue?: string;
};

export default function AlbumSettings({ personaId }: { personaId: string }) {
  const [cfg, set] = useState<Config | null>(null);
  const [secret, setSecret] = useState("");
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [drawing, setDrawing] = useState(false);
  const [image, setImage] = useState("");
  const [notice, setNotice] = useState("");
  const path = "/daily/personas/" + encodeURIComponent(personaId) + "/image-settings";

  async function sync(save: boolean) {
    setBusy(true);
    setImage("");
    setNotice("");
    try {
      let options: RequestInit | undefined;
      if (save && cfg) {
        const { preview_token, backup_used, codex_reset_at, cli_ready, cli_issue, has_key, used_today, ...values } = cfg;
        options = { method: "PUT", body: JSON.stringify({
          ...values, ...(clear || secret ? { api_key: clear ? "" : secret } : {}),
        }) };
      }
      set(await request<Config>(path, options));
      setDirty(false);
      setSecret("");
      setClear(false);
      if (save) setNotice("已保存，下轮生效");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "图片设置暂时不可用");
    } finally { setBusy(false); }
  }

  const ready = cfg && (cfg.provider === "codex" ? cfg.cli_ready : cfg.has_key && cfg.base_url && cfg.model);
  async function preview() {
    if (!cfg || busy || dirty || !ready) return;
    const source = cfg.provider === "codex" ? "Codex CLI" : cfg.model;
    const backup = cfg.provider === "codex" && cfg.backup_enabled ? "额度用完将把画面描述发给备用 API，可能额外收费。" : "";
    if (!window.confirm(`用 ${source} 试画一张蓝色圆形？将使用今日 1 次，可能产生费用。失败或超时也计次。${backup}`)) return;
    setBusy(true);
    setDrawing(true);
    setNotice("");
    setImage("");
    try {
      const result = await request<Preview>(path + "/preview", {
        method: "POST", body: JSON.stringify({ preview_token: cfg.preview_token }),
      });
      if (result.image) setImage("data:image/jpeg;base64," + result.image);
      setNotice(`${result.backup ? "备用 API · " : ""}${result.error || "试画成功"}（${(result.elapsed_ms / 1000).toFixed(1)} 秒）`);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "未确认出图，请先核对用量");
    } finally {
      try { set(await request<Config>(path, { cache: "no-store" })); }
      catch { setDirty(true); setNotice(msg => msg + " 次数未刷新，请重新打开相册核实。"); }
      setBusy(false);
      setDrawing(false);
    }
  }

  return <details className="album-options" onToggle={e => {
    if (e.currentTarget.open && !cfg && !busy) void sync(false);
  }}>
    <summary>
      <span>人格回看与生图</span>
      {cfg && <span className="album-options-quota">今日 {cfg.used_today ?? 0} / {cfg.daily_limit}</span>}
    </summary>
    {cfg && <fieldset disabled={busy} onChange={() => { setDirty(true); setImage(""); setNotice(""); }}>
      <label className="album-check"><input type="checkbox" checked={cfg.album} onChange={e => set({ ...cfg, album: e.target.checked })} />
        <span>允许人格回看自己的相册和随图原文</span></label>
      <small>包括其他未归档会话。选中的照片可随请求发送给支持看图的聊天模型。</small>
      <label className="album-check"><input type="checkbox" checked={cfg.generate} onChange={e => set({ ...cfg, generate: e.target.checked })} />
        <span>允许人格自主生成并发送图片</span></label>
      <label>生图来源<select value={cfg.provider} onChange={e => set({ ...cfg, provider: e.target.value as Config["provider"], backup_enabled: false, backup_limit: cfg.backup_limit || 3 })}>
        <option value="codex">Codex CLI</option><option value="images">通用 Images API</option>
      </select></label>
      {cfg.provider === "codex" && <>
        <small className={cfg.cli_ready ? "album-cli-ok" : "album-cli-warn"}>
        {cfg.cli_ready ? "已检测到 Codex 登录文件，实际额度以账户为准。" : (cfg.cli_issue || "服务器尚未配置 Codex CLI 登录，暂时无法开启此来源。")}
        </small>
        {cfg.codex_reset_at && cfg.codex_reset_at * 1000 > Date.now() && <small>
          Codex 额度预计在 {new Date(cfg.codex_reset_at * 1000).toLocaleString()} 恢复。
        </small>}
        <label className="album-check"><input type="checkbox" checked={!!cfg.backup_enabled}
          onChange={e => set({ ...cfg, backup_enabled: e.target.checked, backup_limit: cfg.backup_limit || 3 })} />
          <span>Codex 额度用完后自动使用备用 API</span></label>
        {cfg.backup_enabled && <>
          <small>仅在明确耗尽额度时切换。画面描述会发送至下方接口，可能额外收费。试画和已允许的自主唤醒也适用。</small>
          <label>备用 API 每日上限<input type="number" min={1} max={99} value={cfg.backup_limit || ""}
            onChange={e => set({ ...cfg, backup_limit: Number(e.target.value) })} /></label>
        </>}
      </>}
      {(cfg.provider === "images" || cfg.backup_enabled) && <>
        <label>接口根地址<input type="url" value={cfg.base_url} placeholder="https://example.com/v1"
          onChange={e => set({ ...cfg, base_url: e.target.value })} /></label>
        <label>生图模型<input value={cfg.model} onChange={e => set({ ...cfg, model: e.target.value })} /></label>
        <label>API 密钥<input type="password" autoComplete="new-password" value={secret} disabled={clear}
          placeholder={cfg.has_key ? "已保存，换地址需重新输入" : "请输入密钥"} onChange={e => setSecret(e.target.value)} /></label>
        {cfg.has_key && <label className="album-check"><input type="checkbox" checked={clear} onChange={e => setClear(e.target.checked)} /><span>清除已保存密钥</span></label>}
      </>}
      <label className="album-check"><input type="checkbox" disabled={!cfg.generate} checked={cfg.wake}
        onChange={e => set({ ...cfg, wake: e.target.checked })} /><span>也允许自主唤醒时生图</span></label>
      <label>每日请求上限<input type="number" min={1} max={99} value={cfg.daily_limit || ""}
        onChange={e => set({ ...cfg, daily_limit: Number(e.target.value) })} /></label>
      <small>今日已用 {cfg.used_today ?? 0} / {cfg.daily_limit} 次，其中备用 API {cfg.backup_used ?? 0} 次。切换不重复占用总次数。生图可能收费，每轮最多一张；失败和超时也计入次数，每天 UTC 零点重置。</small>
      <div className="album-options-foot">
        <button className="daily-primary" onClick={() => void sync(true)} type="button">保存图片设置</button>
        <button className="album-preview" type="button" onClick={() => void preview()}
          disabled={!ready || dirty || !cfg.preview_token || (cfg.used_today ?? 0) >= cfg.daily_limit}>
          {drawing ? "正在试画…" : "试画一张"}
        </button>
      </div>
      <small>{dirty ? "请先保存设置。" : ""}无需开启自主生图。试画只发送蓝色圆形的描述，计入今日次数，可能收费。结果仅在这里预览。</small>
      <span className="album-options-notice" role="status">{drawing ? "正在等待图片，请勿重复提交…" : busy ? "处理中…" : notice}</span>
      {image && <img className="album-preview-result" src={image} alt="生图来源试画结果" />}
    </fieldset>}
    {!cfg && <div className="album-options-notice" role="status">{busy ? "正在读取图片设置…" : notice}</div>}
  </details>;
}
