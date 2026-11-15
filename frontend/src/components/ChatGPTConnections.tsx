import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { ChatGPTAccount, ChatGPTLogin } from "../api";

const PENDING_KEY = "aevora_chatgpt_login_pending";
const INSTALLED_KEY = "aevora_chatgpt_login_windows";
const active = (login: ChatGPTLogin | null) => !!login && ["waiting", "authorizing", "receiving"].includes(login.state);
function readPending(): string { try { const value = sessionStorage.getItem(PENDING_KEY) ?? ""; return /^[a-f0-9]{32}$/.test(value) ? value : ""; } catch { return ""; } }
function remember(id: string) { try { id ? sessionStorage.setItem(PENDING_KEY, id) : sessionStorage.removeItem(PENDING_KEY); } catch { /* Optional UI recovery only. */ } }
function launch(uri: string) { if (!uri.startsWith("aevora-chatgpt://connect?")) throw new Error("登录入口无效，请重新登录。"); window.location.href = uri; }

export default function ChatGPTConnections({ onAccounts, onCatalog }: {
  onAccounts: (accounts: ChatGPTAccount[]) => void;
  onCatalog?: (accountId: string, models: string[]) => void;
}) {
  const [accounts, setAccounts] = useState<ChatGPTAccount[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [login, setLogin] = useState<ChatGPTLogin | null>(null);
  const [pendingId, setPendingId] = useState(readPending);
  const [downloaded, setDownloaded] = useState(false);
  const [welcome, setWelcome] = useState(false);
  const [catalog, setCatalog] = useState<string[]>([]);
  const mounted = useRef(true);
  const generation = useRef(0);
  const onCatalogRef = useRef(onCatalog); onCatalogRef.current = onCatalog;
  const windows = /Windows/i.test(navigator.userAgent);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; generation.current++; }; }, []);

  const refresh = useCallback(async () => {
    const items = await api.listChatGPTAccounts();
    if (mounted.current) { setAccounts(items); onAccounts(items); }
    return items;
  }, [onAccounts]);
  useEffect(() => { let live = true; refresh().catch(() => { if (live) setNotice("暂时无法读取连接，请点击刷新连接。"); }); return () => { live = false; }; }, [refresh]);

  useEffect(() => {
    if (!pendingId) return;
    const controller = new AbortController(); const current = generation.current; let stopped = false, timer = 0, failures = 0;
    async function poll() {
      try {
        const result = await api.getChatGPTLogin(pendingId, controller.signal);
        if (stopped) return;
        failures = 0; setLogin(previous => previous?.id === result.id ? { ...previous, ...result } : result);
        if (active(result)) { timer = window.setTimeout(poll, 1800); return; }
        remember(""); setPendingId("");
        if (result.state === "connected" && result.account_id) {
          try { localStorage.setItem(INSTALLED_KEY, "1"); } catch { /* UI preference only. */ }
          setWelcome(true); setNotice("");
          try { await refresh(); }
          catch { if (mounted.current && current === generation.current) setNotice("账号已连接，暂时无法刷新账号列表，请点击刷新连接。"); return; }
          if (!mounted.current || current !== generation.current) return;
          try {
            const models = await api.listChatGPTModels(result.account_id);
            if (mounted.current && current === generation.current) { setCatalog(models.map(item => item.id)); onCatalogRef.current?.(result.account_id, models.map(item => item.id)); }
          } catch { if (mounted.current && current === generation.current) setNotice("账号已连接，模型列表暂未读取成功，可在下方重新读取。"); }
        } else { setNotice(result.message); }
      } catch (error) {
        if (stopped || controller.signal.aborted) return;
        failures++;
        if (error instanceof api.ApiError && [403, 404].includes(error.status)) { remember(""); setPendingId(""); setLogin(null); setNotice("未找到这次登录，请重新点击登录。"); return; }
        setNotice("暂时联系不上 Aevora，正在重新连接…");
        timer = window.setTimeout(poll, Math.min(10000, 1800 * 2 ** Math.min(failures, 3)));
      }
    }
    void poll();
    return () => { stopped = true; controller.abort(); window.clearTimeout(timer); };
  }, [pendingId, refresh]);

  async function start(accountId?: string) {
    if (!windows) { setNotice("首次授权请在 Windows 电脑打开 Aevora。电脑连接一次后，手机也能使用这个账号；安卓登录入口将在客户端中接入。"); return; }
    const current = ++generation.current; setBusy(true); setNotice(""); setWelcome(false); setCatalog([]); setDownloaded(false);
    try {
      const result = await api.startChatGPTLogin(accountId);
      if (!mounted.current || current !== generation.current) return;
      setLogin(result); remember(result.id); setPendingId(result.id);
      let installed = false; try { installed = localStorage.getItem(INSTALLED_KEY) === "1"; } catch { /* First download remains available. */ }
      if (installed && result.launch_uri) launch(result.launch_uri);
      else { await api.downloadChatGPTLogin(result.id); if (mounted.current) setDownloaded(true); }
    } catch (error) { if (mounted.current) setNotice(error instanceof Error ? error.message : "登录未开始，请重试。"); }
    finally { if (mounted.current) setBusy(false); }
  }
  async function downloadNative() {
    if (!login) return; setBusy(true); setNotice("");
    try { await api.downloadChatGPTLogin(login.id); if (mounted.current) setDownloaded(true); }
    catch (error) { if (mounted.current) setNotice(error instanceof Error ? error.message : "下载未完成，请重试。"); }
    finally { if (mounted.current) setBusy(false); }
  }
  async function cancel() {
    if (!login) return; setBusy(true);
    try { const result = await api.cancelChatGPTLogin(login.id); if (mounted.current) { setLogin(result); if (!active(result)) { remember(""); setPendingId(""); } setNotice(result.message); } }
    catch { if (mounted.current) setNotice("取消请求尚未确认，请稍后重试。"); }
    finally { if (mounted.current) setBusy(false); }
  }
  async function refreshButton() { setBusy(true); setNotice(""); try { await refresh(); } catch { if (mounted.current) setNotice("读取连接失败，请重试。"); } finally { if (mounted.current) setBusy(false); } }
  async function legacyDownload() {
    setBusy(true); setNotice("");
    try { await api.downloadChatGPTConnector(); if (mounted.current) setNotice("命令行连接助手已下载，其中附有说明。"); }
    catch (error) { if (mounted.current) setNotice(error instanceof Error ? error.message : "下载未完成。"); }
    finally { if (mounted.current) setBusy(false); }
  }
  async function disconnect(account: ChatGPTAccount) {
    if (!window.confirm(`断开 ${account.label} 的 ChatGPT 连接？使用此连接的聊天模型会暂停，API 配置会保留。`)) return;
    setBusy(true); setNotice("");
    try {
      const result = await api.disconnectChatGPT(account.id); await refresh();
      if (mounted.current) setNotice(result.revocation_confirmed ? "已断开连接。" : "本地已断开，但未能确认远端撤销。请在 ChatGPT 设置中断开此应用。");
    } catch (error) { if (mounted.current) setNotice(error instanceof Error ? error.message : "断开连接失败。"); }
    finally { if (mounted.current) setBusy(false); }
  }
  return <section className="aevora-subscription" aria-label="ChatGPT 订阅连接">
    <div className="aevora-subscription-heading"><span aria-hidden="true">✧</span><div><h3>连接你的 ChatGPT</h3><p>登录一次，把订阅用于日常对话</p></div></div>
    <p className="aevora-subscription-description">在 OpenAI 官网登录并允许使用订阅，账号会自动接回这里。Aevora 的人设与记忆继续独立保存。</p>
    {accounts.map(account => <div className="aevora-subscription-account" key={account.id}>
      <div><strong>{account.label}</strong><small>{account.needs_reconnect ? "需要重新登录" : account.plan_enabled ? "已授权使用订阅" : "尚未允许使用订阅"} · {account.id.slice(0, 6)}</small></div>
      {(account.needs_reconnect || !account.plan_enabled) && <button className="aevora-button is-secondary" disabled={busy || !!pendingId} onClick={() => void start(account.id)}>重新登录</button>}
      {account.connected && <button className="aevora-button is-secondary" disabled={busy || !!pendingId} onClick={() => void disconnect(account)}>断开</button>}
    </div>)}
    {!accounts.length && !pendingId && <p className="aevora-subscription-empty">还没有连接账号。</p>}
    {active(login) && <div className="aevora-login-progress" role="status" aria-live="polite">
      <div className="aevora-login-status"><span className="aevora-login-orbit" aria-hidden="true">✧</span><div><strong>{login!.message}</strong><p>{login!.state === "waiting" ? downloaded ? "打开刚下载的 Aevora 登录程序，它会自动前往官网。首次准备一次，之后直接点登录即可。" : "允许浏览器打开 Aevora 登录程序，然后在官网完成授权。" : login!.state === "authorizing" ? "请在打开的 OpenAI 页面登录并允许使用订阅，这里会自动更新。" : "正在验证授权并交给服务器续期，请稍候。"}</p></div></div>
      <div className="aevora-login-controls">
        <button className="aevora-button is-secondary" disabled={busy} onClick={() => void downloadNative()}>{downloaded ? "重新下载登录程序" : "首次使用，下载登录程序"}</button>
        {login!.launch_uri && <button className="aevora-button is-secondary" disabled={busy} onClick={() => { try { launch(login!.launch_uri!); } catch { setNotice("请重新下载并打开登录程序。"); } }}>已准备好，打开登录</button>}
        <button className="aevora-login-cancel" disabled={busy} onClick={() => void cancel()}>取消登录</button>
      </div>
      <small>Windows 登录程序无需 Python、无需命令。仅首次授权时运行。</small>
    </div>}
    {welcome && <div className="aevora-login-welcome" role="status"><strong>ChatGPT 已连接</strong><p>选择下方聊天模型并保存后，相关请求会使用你的 ChatGPT 订阅额度。可以随时在 ChatGPT 中管理用量。</p>{catalog.length > 0 && <p>已同步 {catalog.length} 个可用模型：<span>{catalog.slice(0, 3).join("、")}{catalog.length > 3 ? "…" : ""}</span></p>}<button className="aevora-button is-secondary" onClick={() => setWelcome(false)}>知道了</button></div>}
    <div className="aevora-subscription-actions"><button className="aevora-button is-primary aevora-login-button" disabled={busy || !!pendingId} onClick={() => void start()}>{busy && !pendingId ? "正在准备…" : accounts.length ? "添加 ChatGPT 账号" : "登录 ChatGPT"}</button><button className="aevora-button is-secondary" disabled={busy} onClick={() => void refreshButton()}>刷新连接</button><a href="https://chatgpt.com/settings/usage" target="_blank" rel="noopener noreferrer">管理订阅用量</a></div>
    {!pendingId && <p className="aevora-login-footnote">{windows ? "首次在 Windows 打开一次登录程序；以后可从这里直接登录。" : "首次连接请在 Windows 电脑完成，之后可在当前设备使用。"}</p>}
    <details><summary>其他连接方式</summary><p>已有命令行环境时，也可以使用原连接助手完成本机授权与 SSH 交接。</p><button className="aevora-button is-secondary" disabled={busy} onClick={() => void legacyDownload()}>下载命令行连接助手</button></details>
    {notice && <p className="aevora-notice" role="status">{notice}</p>}
  </section>;
}
