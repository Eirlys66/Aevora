import { useEffect, useRef, useState } from "react";
import * as api from "../api";

/** 日常区共用开关：等服务端确认后才显示新状态。 */
export default function BackgroundActivitySettings() {
  const [settings, setSettings] = useState<api.BackgroundActivitySettings | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const inFlight = useRef(false);
  const mounted = useRef(false);

  useEffect(() => {
    mounted.current = true;
    let current = true;
    setSettings(null); setError("");
    void api.getBackgroundActivitySettings().then(value => {
      if (current) setSettings(value);
    }).catch(() => { if (current) setError("暂时无法读取后台活动设置"); });
    return () => { current = false; mounted.current = false; };
  }, [retry]);

  async function save(key: keyof api.BackgroundActivitySettings, value: boolean) {
    if (inFlight.current) return;
    inFlight.current = true;
    setSaving(true); setError(""); setMessage("");
    try {
      const next = await api.updateBackgroundActivitySettings({ [key]: value });
      if (mounted.current) { setSettings(next); setMessage("已保存"); }
    } catch (failure) {
      if (mounted.current) setError(failure instanceof Error ? failure.message : "保存失败，请重试");
    } finally {
      inFlight.current = false;
      if (mounted.current) setSaving(false);
    }
  }

  const toggle = (key: keyof api.BackgroundActivitySettings, label: string, hint: string) => (
    <div className="chat-setting-row">
      <span>{label}<small>{hint}</small></span>
      <button type="button" className="chat-toggle" role="switch" aria-label={label}
        aria-checked={!!settings?.[key]} disabled={!settings || saving}
        onClick={() => void save(key, !settings?.[key])}><span /></button>
    </div>
  );

  return <section className="chat-setting-group"><h3>后台活动<small>日常区共用</small></h3>
    <div className="chat-setting-panel">
      {toggle("nightly_consolidation_enabled", "是否开启夜间整理", "将原子记忆整理为主题摘要")}
      {toggle("cognition_review_enabled", "是否开启月度认知整理", "每月自动对活跃 T3 自我认知做合并、连线、升格与沉淀")}
      {toggle("cognition_introspect_enabled", "是否开启夜间认知内省", "夜间整理后筛选自我与关系域原话，在活跃窗口唤醒对话模型自主沉淀 T3 认知")}
    </div>
    {!settings && !error && <p className="chat-setting-note">正在读取设置…</p>}
    {error && <p className="chat-setting-note" role="alert">{error} {!settings && <button type="button" onClick={() => setRetry(value => value + 1)}>重试</button>}</p>}
    {message && <p className="chat-setting-note" role="status">{message}</p>}
    <p className="chat-setting-note">保存后从下一次后台检查生效；已经开始的任务会完成。后台进程需保持运行。</p>
  </section>;
}
