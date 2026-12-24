import { useState } from "react";
import { request } from "../api/client";

type Config = {
  album: boolean; generate: boolean; wake: boolean; provider: "codex" | "images";
  daily_limit: number; used_today?: number; base_url: string; model: string;
  has_key: boolean; cli_ready: boolean; cli_issue?: string;
};

export default function AlbumSettings({ personaId }: { personaId: string }) {
  const [cfg, set] = useState<Config | null>(null);
  const [secret, setSecret] = useState("");
  const [clear, setClear] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const path = "/daily/personas/" + encodeURIComponent(personaId) + "/image-settings";

  async function sync(save: boolean) {
    setBusy(true);
    setNotice("");
    try {
      let options: RequestInit | undefined;
      if (save && cfg) {
        const { cli_ready, cli_issue, has_key, used_today, ...values } = cfg;
        options = { method: "PUT", body: JSON.stringify({
          ...values, ...(clear || secret ? { api_key: clear ? "" : secret } : {}),
        }) };
      }
      set(await request<Config>(path, options));
      setSecret("");
      setClear(false);
      if (save) setNotice("已保存，下轮生效");
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "图片设置暂时不可用");
    } finally { setBusy(false); }
  }

  return <details className="album-options" onToggle={e => {
    if (e.currentTarget.open && !cfg && !busy) void sync(false);
  }}>
    <summary>
      <span>人格回看与生图</span>
      {cfg && <span className="album-options-quota">今日 {cfg.used_today ?? 0} / {cfg.daily_limit}</span>}
    </summary>
    {cfg && <fieldset disabled={busy} onChange={() => setNotice("")}>
      <label className="album-check"><input type="checkbox" checked={cfg.album} onChange={e => set({ ...cfg, album: e.target.checked })} />
        <span>允许人格回看自己的相册和随图原文</span></label>
      <small>包括其他未归档会话。选中的照片可随请求发送给支持看图的聊天模型。</small>
      <label className="album-check"><input type="checkbox" checked={cfg.generate} onChange={e => set({ ...cfg, generate: e.target.checked })} />
        <span>允许人格自主生成并发送图片</span></label>
      <label>生图来源<select value={cfg.provider} onChange={e => set({ ...cfg, provider: e.target.value as Config["provider"] })}>
        <option value="codex">Codex CLI</option><option value="images">通用 Images API</option>
      </select></label>
      {cfg.provider === "codex" ? <small className={cfg.cli_ready ? "album-cli-ok" : "album-cli-warn"}>
        {cfg.cli_ready ? "已检测到独立登录文件，实际额度以账户为准。" : (cfg.cli_issue || "服务器尚未配置独立的 Codex CLI 登录，暂时无法开启此来源。")}
      </small> : <>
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
      <small>今日已用 {cfg.used_today ?? 0} / {cfg.daily_limit} 次。生图可能收费，每轮最多一张；失败和超时也计入次数，每天 UTC 零点重置。</small>
      <div className="album-options-foot">
        <button className="daily-primary" onClick={() => void sync(true)} type="button">保存图片设置</button>
        <span className="album-options-notice" role="status">{busy ? "处理中…" : notice}</span>
      </div>
    </fieldset>}
    {!cfg && <div className="album-options-notice" role="status">{busy ? "正在读取图片设置…" : notice}</div>}
  </details>;
}
