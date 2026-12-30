import { useState } from "react";
import { setPersonaActivity, type DailyPersona } from "../api/personas";

export default function PersonaActivitySetting({ persona, changed }: {
  persona: DailyPersona;
  changed: (id: string, enabled: boolean) => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const active = persona.activity_enabled !== false;

  async function toggle() {
    if (pending) return;
    if (active && !window.confirm(`暂停「${persona.label}」的所有会话和后台活动？\n\n聊天、记忆、文件与设置都会保留。恢复时会跳过已过期的预约。若当前有任务正在进行，本次暂停不会生效。`)) return;
    setPending(true);
    setError("");
    try {
      const result = await setPersonaActivity(persona.id, !active);
      changed(result.persona_id, result.activity_enabled);
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作未确认，请刷新查看人格状态。");
    } finally {
      setPending(false);
    }
  }

  return <section className="chat-setting-group">
    <h3>人格运行状态<small>全部会话</small></h3>
    <div className="chat-setting-panel">
      <button type="button" className="chat-setting-row" disabled={pending} onClick={() => void toggle()}>
        <span>{persona.label}<small>{active ? "运行中" : "已暂停 · 可查看历史记录"}</small></span>
        <small>{pending ? "正在确认…" : active ? "暂停人格" : "恢复运行"}</small>
      </button>
    </div>
    {error && <p role="alert">{error}</p>}
  </section>;
}
