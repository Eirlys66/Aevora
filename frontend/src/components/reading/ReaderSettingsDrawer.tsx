import { useState } from "react";
import {
  uploadReadingFont,
  type ReadingColorKey,
  type ReadingCustomFont,
  type ReadingPreferences,
  type ReadingThemeKey,
} from "../../api/reading";
import { errorMessage } from "../../format";
import ReadingModeSettings, { type ReadingModeValue } from "./ReadingModeSettings";
import { FONT_FAMILY_OPTIONS, HIGHLIGHT_COLORS, READING_THEMES } from "../../reading/themes";

export default function ReaderSettingsDrawer({
  spaceId,
  spaceKind,
  modeValue,
  onModeUpdated,
  prefs,
  customFonts,
  onChangePrefs,
  onFontUploaded,
  onError,
}: {
  spaceId?: string;
  spaceKind?: string;
  modeValue?: ReadingModeValue;
  onModeUpdated?: (next: ReadingModeValue) => void;
  prefs: ReadingPreferences;
  customFonts: ReadingCustomFont[];
  onChangePrefs: (patch: Partial<ReadingPreferences>) => void;
  onFontUploaded: (font: ReadingCustomFont) => void;
  onError: (msg: string | null) => void;
}) {
  const [uploadingFont, setUploadingFont] = useState(false);

  return (
          <>
            <div className="rr-field">
              读书灯（仅改变纸面与选区）
              <div className="rr-swatch-grid">
                <button
                  type="button"
                  className={`rr-swatch${prefs.theme_key === "follow" ? " is-active" : ""}`}
                  style={{ background: "linear-gradient(135deg, #F4EFE3 50%, #161D19 50%)", color: "#A28243" }}
                  onClick={() => onChangePrefs({ theme_key: "follow" })}
                >
                  <strong style={{ background: "rgba(255,255,255,0.82)", padding: "0 4px", borderRadius: 4, color: "#233A31" }}>跟随昼夜</strong>
                </button>
                {(Object.keys(READING_THEMES) as Array<Exclude<ReadingThemeKey, "follow">>).map((key) => {
                  const spec = READING_THEMES[key];
                  return (
                    <button
                      key={key}
                      type="button"
                      className={`rr-swatch${prefs.theme_key === key ? " is-active" : ""}`}
                      style={{ background: spec.paper, color: spec.text, borderColor: spec.rule }}
                      onClick={() => onChangePrefs({ theme_key: key })}
                      title={spec.note}
                    >
                      <strong>{spec.label}</strong>
                      <small style={{ color: spec.muted, fontSize: 10 }}>{spec.note}</small>
                    </button>
                  );
                })}
              </div>
            </div>

            <div className="rr-field">
              排版与翻页
              <div className="rr-row">
                <button type="button" className={`rr-btn${prefs.layout_mode === "scroll" ? " is-active" : ""}`} onClick={() => onChangePrefs({ layout_mode: "scroll" })}>滚动</button>
                <button type="button" className={`rr-btn${prefs.layout_mode === "paged" ? " is-active" : ""}`} onClick={() => onChangePrefs({ layout_mode: "paged" })}>翻页</button>
                {prefs.layout_mode === "paged" && (
                  <>
                    <button type="button" className={`rr-btn${prefs.page_columns === 1 ? " is-active" : ""}`} onClick={() => onChangePrefs({ page_columns: 1 })}>单页</button>
                    <button type="button" className={`rr-btn${prefs.page_columns === 2 ? " is-active" : ""}`} onClick={() => onChangePrefs({ page_columns: 2 })}>双页</button>
                  </>
                )}
              </div>
            </div>

            <label className="rr-field">
              字体
              <select
                className="rr-select"
                value={prefs.custom_font_id ? `custom:${prefs.custom_font_id}` : prefs.font_family}
                onChange={(e) => {
                  const v = e.target.value;
                  if (v.startsWith("custom:")) {
                    const id = v.slice(7);
                    const f = customFonts.find((it) => it.id === id);
                    onChangePrefs({ custom_font_id: id, custom_font_name: f?.name ?? "" });
                  } else {
                    onChangePrefs({ font_family: v, custom_font_id: null, custom_font_name: "" });
                  }
                }}
              >
                {FONT_FAMILY_OPTIONS.map((f) => <option key={f.key} value={f.key}>{f.label}</option>)}
                {customFonts.map((f) => <option key={f.id} value={`custom:${f.id}`}>自定义：{f.name}</option>)}
              </select>
            </label>

            <label className="rr-field">
              上传自定义字体（woff2 / ttf / otf）
              <input
                type="file"
                disabled={uploadingFont}
                accept=".woff2,.woff,.ttf,.otf"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (!f) return;
                  setUploadingFont(true);
                  uploadReadingFont(f)
                    .then((res) => {
                      onFontUploaded(res.font);
                      onChangePrefs({ custom_font_id: res.font.id, custom_font_name: res.font.name });
                    })
                    .catch((err) => onError(errorMessage(err)))
                    .finally(() => setUploadingFont(false));
                }}
              />
            </label>

            <label className="rr-field">字号：{prefs.font_size}px<input type="range" min={14} max={32} step={1} value={prefs.font_size} onChange={(e) => onChangePrefs({ font_size: Number(e.target.value) })} /></label>
            <label className="rr-field">行距：{prefs.line_height.toFixed(2)}<input type="range" min={1.3} max={2.6} step={0.05} value={prefs.line_height} onChange={(e) => onChangePrefs({ line_height: Number(e.target.value) })} /></label>
            <label className="rr-field">段距：{prefs.paragraph_spacing}px<input type="range" min={4} max={36} step={2} value={prefs.paragraph_spacing} onChange={(e) => onChangePrefs({ paragraph_spacing: Number(e.target.value) })} /></label>
            <label className="rr-field">边距：{prefs.page_margin}px<input type="range" min={12} max={72} step={4} value={prefs.page_margin} onChange={(e) => onChangePrefs({ page_margin: Number(e.target.value) })} /></label>
            <label className="rr-field">页面亮度：{Math.round(prefs.brightness * 100)}%<input type="range" min={0.55} max={1.1} step={0.05} value={prefs.brightness} onChange={(e) => onChangePrefs({ brightness: Number(e.target.value) })} /></label>

            <div className="rr-field">
              我的标注颜色（辅色，另以实线区分）
              <div className="rr-row">
                {(Object.keys(HIGHLIGHT_COLORS) as ReadingColorKey[]).map((ck) => (
                  <button key={ck} type="button" aria-label={`我的颜色 ${HIGHLIGHT_COLORS[ck].label}`} className={`rr-color-dot${prefs.user_highlight_color === ck ? " is-active" : ""}`} style={{ background: HIGHLIGHT_COLORS[ck].lineLight }} onClick={() => onChangePrefs({ user_highlight_color: ck })} />
                ))}
              </div>
            </div>
            <div className="rr-field">
              对方标注颜色（辅色，另以虚线与署名区分）
              <div className="rr-row">
                {(Object.keys(HIGHLIGHT_COLORS) as ReadingColorKey[]).map((ck) => (
                  <button key={ck} type="button" aria-label={`对方颜色 ${HIGHLIGHT_COLORS[ck].label}`} className={`rr-color-dot${prefs.persona_highlight_color === ck ? " is-active" : ""}`} style={{ background: HIGHLIGHT_COLORS[ck].lineLight }} onClick={() => onChangePrefs({ persona_highlight_color: ck })} />
                ))}
              </div>
            </div>

            <label className="rr-row" style={{ fontSize: 13 }}>
              <input type="checkbox" checked={prefs.hide_annotations} onChange={(e) => onChangePrefs({ hide_annotations: e.target.checked })} />
              隐藏旧批注与划线（适合重读）
            </label>
            {spaceKind === "coread" && spaceId && modeValue && (
              <ReadingModeSettings
                value={modeValue}
                spaceId={spaceId}
                onSpaceUpdated={(sp) => onModeUpdated?.({ boundary_mode: sp.boundary_mode, allow_ahead: sp.allow_ahead, free_reading_enabled: !!sp.free_reading_enabled })}
                onError={onError}
              />
            )}
            <label className="rr-row" style={{ fontSize: 13 }}>
              <input type="checkbox" checked={prefs.hide_partner_position} onChange={(e) => onChangePrefs({ hide_partner_position: e.target.checked })} />
              隐藏对方位置标记
            </label>
    </>
  );
}
