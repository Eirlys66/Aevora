import { useState } from "react";
import { patchReadingSpace, type ReadingSpace } from "../../api/reading";
import { errorMessage } from "../../format";

export interface ReadingModeValue {
  boundary_mode: "accompany" | "independent";
  allow_ahead: boolean;
  free_reading_enabled: boolean;
}

export default function ReadingModeSettings({
  value,
  onChange,
  spaceId,
  onSpaceUpdated,
  onError,
}: {
  value: ReadingModeValue;
  onChange?: (next: ReadingModeValue) => void;
  spaceId?: string;
  onSpaceUpdated?: (space: ReadingSpace) => void;
  onError?: (msg: string | null) => void;
}) {
  const [busy, setBusy] = useState(false);

  async function apply(patch: Partial<ReadingModeValue>) {
    const next: ReadingModeValue = {
      boundary_mode: patch.boundary_mode ?? value.boundary_mode,
      allow_ahead: (patch.boundary_mode ?? value.boundary_mode) === "accompany"
        ? false
        : (patch.allow_ahead ?? value.allow_ahead),
      free_reading_enabled: patch.free_reading_enabled ?? value.free_reading_enabled,
    };
    if (onChange) {
      onChange(next);
    }
    if (!spaceId) return;
    setBusy(true);
    try {
      const res = await patchReadingSpace(spaceId, {
        boundary_mode: next.boundary_mode,
        allow_ahead: next.allow_ahead,
        free_reading_enabled: next.free_reading_enabled,
      });
      onSpaceUpdated?.(res.space);
    } catch (e) {
      onError?.(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rr-field rr-mode-box">
      <span>共读方式（按章开放）</span>
      <div className="rr-row">
        <button
          type="button"
          disabled={busy}
          className={`rr-btn${value.boundary_mode === "accompany" ? " is-active" : ""}`}
          onClick={() => void apply({ boundary_mode: "accompany", allow_ahead: false })}
        >
          陪我读
        </button>
        <button
          type="button"
          disabled={busy}
          className={`rr-btn${value.boundary_mode === "independent" ? " is-active" : ""}`}
          onClick={() => void apply({ boundary_mode: "independent" })}
        >
          各自读
        </button>
      </div>
      <small className="rr-muted">
        {value.boundary_mode === "accompany"
          ? "默认模式：打开哪一章，他就可以读那一整章，允许回翻，无需逐章确认。"
          : "双方独立推进；未允许超前时仍只读你打开过的章节。"}
      </small>
      {value.boundary_mode === "independent" && (
        <label className="rr-row" style={{ fontSize: 13 }}>
          <input
            type="checkbox"
            disabled={busy}
            checked={value.allow_ahead}
            onChange={(e) => void apply({ allow_ahead: e.target.checked })}
          />
          允许他超前阅读（超前内容仅作个人取材，等你打开对应章节再分享）
        </label>
      )}
      <label className="rr-row" style={{ fontSize: 13 }}>
        <input
          type="checkbox"
          disabled={busy}
          checked={value.free_reading_enabled}
          onChange={(e) => void apply({ free_reading_enabled: e.target.checked })}
        />
        自由阅读许可（可与前两种叠加，不自动扩大书籍权限；他可以自行决定是否在唤醒时阅读）
      </label>
    </div>
  );
}
