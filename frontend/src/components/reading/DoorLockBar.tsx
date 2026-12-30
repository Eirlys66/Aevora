import { useState } from "react";
import {
  lockReadingDoor,
  openReadingDoor,
  pauseReadingDoor,
  type ReadingDoorState,
} from "../../api/readingCoread";
import { errorMessage } from "../../format";

export default function DoorLockBar({
  door,
  onChange,
  onError,
}: {
  door: ReadingDoorState | null;
  onChange: (next: ReadingDoorState) => void;
  onError: (msg: string | null) => void;
}) {
  const [pauseOpen, setPauseOpen] = useState(false);
  const [hours, setHours] = useState(8);
  const [busy, setBusy] = useState(false);

  async function run(fn: () => Promise<{ door: ReadingDoorState }>) {
    setBusy(true);
    try {
      const res = await fn();
      onChange(res.door);
      setPauseOpen(false);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const locked = Boolean(door?.is_locked);
  const kindLabel = door?.lock_kind === "scheduled_pause" ? "今晚暂停中" : "已暂时关门";

  return (
    <div className="rr-panel-card" style={{ padding: "10px 12px" }}>
      <div className="rr-row" style={{ justifyContent: "space-between" }}>
        <div className="rr-row">
          <span className={`rr-badge${locked ? " is-danger" : " is-brass"}`}>
            {locked ? kindLabel : "共读门开着"}
          </span>
          {locked && door?.resume_at && (
            <span className="rr-muted">将于 {new Date(door.resume_at).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })} 自动恢复</span>
          )}
          {locked && <span className="rr-muted">你仍可正常阅读，所有人格读写已暂停</span>}
        </div>
        <div className="rr-row">
          {!locked ? (
            <>
              <button type="button" className="rr-btn" disabled={busy} onClick={() => setPauseOpen((v) => !v)}>今晚先不读了</button>
              <button type="button" className="rr-btn is-danger" disabled={busy} onClick={() => void run(() => lockReadingDoor("暂时关门"))}>暂时关门</button>
            </>
          ) : (
            <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void run(() => openReadingDoor())}>开门恢复</button>
          )}
        </div>
      </div>
      {pauseOpen && !locked && (
        <div className="rr-row" style={{ marginTop: 6 }}>
          <label className="rr-muted">
            暂停时长：
            <select className="rr-select" style={{ marginLeft: 6 }} value={hours} onChange={(e) => setHours(Number(e.target.value))}>
              <option value={4}>4 小时</option>
              <option value={8}>8 小时</option>
              <option value={12}>12 小时</option>
            </select>
          </label>
          <button
            type="button"
            className="rr-btn is-primary"
            disabled={busy}
            onClick={() => {
              const resumeAt = new Date(Date.now() + hours * 3600 * 1000).toISOString();
              void run(() => pauseReadingDoor(resumeAt, "今晚先不读了"));
            }}
          >确认定时暂停</button>
          <button type="button" className="rr-btn" onClick={() => setPauseOpen(false)}>取消</button>
        </div>
      )}
    </div>
  );
}
