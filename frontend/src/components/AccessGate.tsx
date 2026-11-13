import { FormEvent, useState } from "react";
import * as api from "../api";

export default function AccessGate({ onAuthenticated }: { onAuthenticated: () => void }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    api.setApiToken(token.trim());
    try {
      await api.getMeta();
      onAuthenticated();
    } catch {
      api.setApiToken("");
      setError("令牌无效或服务器暂不可用");
    } finally { setBusy(false); }
  }

  return <main className="access-gate">
    <form onSubmit={(event) => void submit(event)}>
      <div className="daily-eyebrow">AEVORA</div>
      <h1>登录你的日常区</h1>
      <p>请输入服务器访问令牌。令牌仅保存在当前浏览器会话中。</p>
      <input type="password" autoComplete="current-password" value={token} onChange={(event) => setToken(event.target.value)} autoFocus required />
      {error && <div className="access-error" role="alert">{error}</div>}
      <button className="daily-primary" disabled={busy}>{busy ? "验证中…" : "继续"}</button>
    </form>
  </main>;
}
