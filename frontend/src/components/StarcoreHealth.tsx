import { useCallback, useEffect, useState } from "react";
import * as api from "../api";

const fmtTime = (value: string | null) =>
  value
    ? new Date(value).toLocaleString("zh-CN", {
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "未记录";

const fmtAge = (seconds: number | null) => {
  if (seconds === null || seconds === undefined) return "未记录";
  if (seconds < 60) return `${seconds} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
  return `${Math.floor(seconds / 3600)} 小时前`;
};

export default function StarcoreHealth({ onHealthLoaded }: { onHealthLoaded?: (running: boolean) => void }) {
  const [data, setData] = useState<api.StarcoreRuntimeHealth | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  const load = useCallback(async (signal?: AbortSignal) => {
    setBusy(true);
    setError("");
    try {
      const res = await api.getStarcoreHealth(signal);
      if (!signal?.aborted) {
        setData(res);
        onHealthLoaded?.(res.worker.running);
      }
    } catch {
      if (!signal?.aborted) setError("暂时无法读取运行状态，请重试。");
    } finally {
      if (!signal?.aborted) setBusy(false);
    }
  }, [onHealthLoaded]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void load();
    }, 20000);
    const onRefresh = () => void load();
    window.addEventListener("aevora-notifications-refresh", onRefresh);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener("aevora-notifications-refresh", onRefresh);
    };
  }, [load]);

  return (
    <section className="sc-panel" aria-label="运行状态">
      <div className="sc-panel-bar">
        <div>
          <h2 className="sc-panel-title">运行状态</h2>
          <p className="sc-panel-sub">区分开关是否开启、后台 Worker 是否在线，以及各模块实际任务进度。</p>
        </div>
        {data && <span className="sc-muted-count">最近检查：{fmtTime(data.checked_at)}</span>}
      </div>

      {error && (
        <p role="alert" className="starcore-error">
          {error}
          <button type="button" onClick={() => void load()}>
            重试
          </button>
        </p>
      )}
      {busy && !data && (
        <p className="starcore-loading" role="status">
          正在检查后台心跳与模块进度…
        </p>
      )}

      {data && (
        <>
          <div className={`sc-worker-banner${data.worker.running ? " is-online" : " is-offline"}`}>
            <div className="sc-worker-main">
              <span className={`sc-dot${data.worker.running ? " is-online" : " is-offline"}`} aria-hidden="true" />
              <div>
                <strong>后台 Worker · {data.worker.status_label}</strong>
                <p>
                  最近心跳：{fmtAge(data.worker.age_seconds)}
                  {data.worker.updated_at ? `（${fmtTime(data.worker.updated_at)}）` : ""}
                  {data.worker.pid ? ` · PID ${data.worker.pid}` : ""}
                </p>
              </div>
            </div>
            {!data.worker.running && (
              <span className="sc-worker-warn">API 正常，但后台循环已暂停或心跳过期</span>
            )}
          </div>

          <div className="sc-health-grid">
            {data.modules.map((mod) => (
              <article key={mod.key} className={`sc-health-card${mod.stalled ? " is-stalled" : ""}`}>
                <header className="sc-health-head">
                  <h3>{mod.name}</h3>
                  <div className="sc-health-badges">
                    <span className={`sc-chip${mod.setting_enabled ? " is-on" : " is-off"}`}>
                      {mod.setting_label}
                    </span>
                    <span className={`sc-chip${mod.loop_active ? " is-online" : " is-offline"}`}>
                      {mod.runtime_label}
                    </span>
                  </div>
                </header>

                <div className="sc-health-body">
                  {mod.current_task && (
                    <p className="sc-health-current">
                      <strong>当前：</strong>
                      {mod.current_task}
                    </p>
                  )}
                  <p className="sc-health-stage">{mod.current_stage}</p>
                  {mod.stalled && (
                    <p className="sc-stall-alert" role="status">
                      长时间未更新，状态待确认
                    </p>
                  )}
                  {mod.pending_hint && <p className="sc-health-hint">{mod.pending_hint}</p>}
                </div>

                <footer className="sc-health-foot">
                  <span>最近进展：{fmtTime(mod.last_progress_at)}</span>
                  <span>最近成功：{fmtTime(mod.recent_success_at)}</span>
                  {mod.recent_failure_at && <span>最近异常：{fmtTime(mod.recent_failure_at)}</span>}
                  {mod.pending_count > 0 && <span>排队：{mod.pending_count}</span>}
                  {mod.failed_count > 0 && <span className="sc-health-err">异常：{mod.failed_count}</span>}
                </footer>
              </article>
            ))}
          </div>
        </>
      )}
    </section>
  );
}
