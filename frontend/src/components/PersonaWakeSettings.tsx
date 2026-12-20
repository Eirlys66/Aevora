import { useEffect, useState, type FormEvent } from "react";
import { getAutonomySettings, updateAutonomySettings, type AutonomySettings, type WakePatch } from "../api/chat";

const fields = [
  ["natural_wake_probability", "每次唤醒概率（%）", 0, 100],
  ["natural_check_interval_minutes", "检查间隔（分钟）", 1, 1440],
  ["cooldown_minutes", "唤醒后冷却（分钟）", 0, 1440],
  ["scheduled_wake_limit", "预约唤醒每日上限（次）", 1, 99],
  ["natural_wake_limit", "自然唤醒每日上限（次）", 1, 100],
] as const;

function WakeCard({ initial }: { initial: AutonomySettings }) {
  const [saved, setSaved] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [dirty, setDirty] = useState(false);

  async function save(patch: WakePatch, form = false) {
    if (busy) return;
    setBusy(true); setNote(""); setError("");
    try {
      setSaved(await updateAutonomySettings(saved.persona_id, patch));
      if (form) setDirty(false);
      setNote(form ? "设置已保存" : "开关已保存");
    } catch (e) {
      setError(e instanceof Error ? e.message : "保存失败，请重试");
    } finally { setBusy(false); }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const patch: WakePatch = {};
    for (const [key] of fields) {
      const value = Number(data.get(key)) / (key === "natural_wake_probability" ? 100 : 1);
      if (value !== saved[key]) patch[key] = value;
    }
    for (const key of ["quiet_start", "quiet_end"] as const) {
      const value = String(data.get(key));
      if (value !== saved[key]) patch[key] = value;
    }
    if (Object.keys(patch).length) void save(patch, true);
    else { setDirty(false); setNote(""); setError(""); }
  }

  const toggle = (key: "natural_wake_enabled" | "quiet_hours_enabled", label: string) =>
    <div className="chat-setting-row"><span>{label}</span>
      <button type="button" className="chat-toggle" role="switch" aria-label={label}
        aria-checked={saved[key]} disabled={busy} onClick={() => void save({ [key]: !saved[key] })}><span /></button>
    </div>;

  return <section className="chat-setting-group" aria-label={saved.label}>
    <h3>{saved.label}<small>{saved.timezone}</small></h3>
    <form onSubmit={submit} onChange={() => { setDirty(true); setNote(""); }}>
      <div className="chat-setting-panel">
        {toggle("natural_wake_enabled", "自然唤醒")}
        {fields.map(([key, label, min, max]) => <label key={key} className="chat-setting-row">
          <span>{label}</span>
          <input type="number" name={key} min={min} max={max} required disabled={busy}
            style={{ width: "5em", textAlign: "right", fontSize: 16 }}
            defaultValue={key === "natural_wake_probability" ? Math.round(saved[key] * 100) : saved[key]} />
        </label>)}
        {toggle("quiet_hours_enabled", "安静时段")}
        {(["quiet_start", "quiet_end"] as const).map(key => <label className="chat-setting-row" key={key}>
          <span>{key === "quiet_start" ? "开始时间" : "结束时间"}</span>
          <input type="time" style={{ width: "9em", maxWidth: "60%", fontSize: 16 }} name={key} required disabled={busy} defaultValue={saved[key]} />
        </label>)}
      </div>
      <div className="chat-memory-actions" style={{ marginTop: 10 }}>
        <button type="submit" className="daily-secondary" disabled={busy || !dirty}>{busy ? "保存中…" : "保存参数"}</button>
        <span className="chat-setting-note" role="status">{dirty ? "参数未保存" : note}</span>
      </div>
      {error && <p className="chat-setting-note" role="alert">{error}</p>}
    </form>
  </section>;
}

export default function PersonaWakeSettings() {
  const [items, setItems] = useState<AutonomySettings[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let alive = true;
    setFailed(false);
    void getAutonomySettings().then(value => { if (alive) setItems(value); })
      .catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [retry]);
  if (failed) return <p role="alert">无法读取唤醒设置 <button onClick={() => setRetry(n => n + 1)}>重试</button></p>;
  if (!items) return <p className="chat-setting-note">正在读取设置…</p>;
  if (!items.length) return <p className="chat-setting-note">创建人格后可设置唤醒。</p>;
  return <>
    <p className="chat-setting-note">开关自动保存。按设定间隔和概率检查自然唤醒，冷却期间暂停检查。关闭自然唤醒仍保留预约。安静时段内两种唤醒都暂停，可跨午夜，起止相同表示不静默。</p>
    {items.map(item => <WakeCard key={item.persona_id} initial={item} />)}
  </>;
}
