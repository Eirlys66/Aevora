import type { ReadingColorKey, ReadingThemeKey } from "../api/reading";

export interface ReadingThemeSpec {
  key: ReadingThemeKey;
  label: string;
  note: string;
  paper: string;
  text: string;
  muted: string;
  accent: string;
  rule: string;
  selectionBg: string;
  selectionText: string;
  focusRing: string;
  isDark: boolean;
}

export const READING_THEMES: Record<Exclude<ReadingThemeKey, "follow">, ReadingThemeSpec> = {
  parchment: {
    key: "parchment",
    label: "羊皮纸",
    note: "列车日间暖纸",
    paper: "#F4EFE3",
    text: "#233A31",
    muted: "#5B6559",
    accent: "#A28243",
    rule: "rgba(162, 130, 67, 0.34)",
    selectionBg: "rgba(162, 130, 67, 0.28)",
    selectionText: "#1A2B24",
    focusRing: "#3B634E",
    isDark: false,
  },
  moonlight: {
    key: "moonlight",
    label: "月白",
    note: "清透浅灰纸",
    paper: "#F3F5F4",
    text: "#202A27",
    muted: "#5B6763",
    accent: "#5F786E",
    rule: "rgba(95, 120, 110, 0.30)",
    selectionBg: "rgba(95, 120, 110, 0.24)",
    selectionText: "#161E1C",
    focusRing: "#3F6658",
    isDark: false,
  },
  pine: {
    key: "pine",
    label: "松林",
    note: "列车夜间深绿",
    paper: "#161D19",
    text: "#F0EADC",
    muted: "#A6B0A5",
    accent: "#D2B274",
    rule: "rgba(210, 178, 116, 0.30)",
    selectionBg: "rgba(210, 178, 116, 0.28)",
    selectionText: "#FFFBF2",
    focusRing: "#D2B274",
    isDark: true,
  },
  ember: {
    key: "ember",
    label: "余烬",
    note: "暖褐夜读灯",
    paper: "#211917",
    text: "#E3CDB5",
    muted: "#AE9581",
    accent: "#D2B274",
    rule: "rgba(184, 90, 66, 0.48)",
    selectionBg: "rgba(184, 90, 66, 0.34)",
    selectionText: "#F6E9D8",
    focusRing: "#E0B973",
    isDark: true,
  },
  deep_sea: {
    key: "deep_sea",
    label: "深海",
    note: "沉静蓝夜",
    paper: "#131C24",
    text: "#DFE6EC",
    muted: "#91A3B0",
    accent: "#B8C7D4",
    rule: "rgba(145, 163, 176, 0.30)",
    selectionBg: "rgba(120, 160, 190, 0.30)",
    selectionText: "#F4F8FB",
    focusRing: "#9BBBD3",
    isDark: true,
  },
  ink_night: {
    key: "ink_night",
    label: "墨夜",
    note: "低眩光深墨",
    paper: "#141414",
    text: "#DCD7CD",
    muted: "#9A968E",
    accent: "#C8AF7E",
    rule: "rgba(200, 175, 126, 0.26)",
    selectionBg: "rgba(200, 175, 126, 0.28)",
    selectionText: "#F4EFE6",
    focusRing: "#D2B274",
    isDark: true,
  },
};

export function resolveReadingTheme(themeKey: ReadingThemeKey, appTheme: "light" | "dark"): ReadingThemeSpec {
  if (themeKey === "follow") {
    return appTheme === "dark" ? READING_THEMES.pine : READING_THEMES.parchment;
  }
  return READING_THEMES[themeKey] ?? READING_THEMES.parchment;
}

export const HIGHLIGHT_COLORS: Record<ReadingColorKey, { label: string; bgLight: string; bgDark: string; lineLight: string; lineDark: string }> = {
  brass: { label: "黄铜", bgLight: "rgba(162, 130, 67, 0.20)", bgDark: "rgba(210, 178, 116, 0.22)", lineLight: "#A28243", lineDark: "#D2B274" },
  sage: { label: "松青", bgLight: "rgba(59, 99, 78, 0.18)", bgDark: "rgba(147, 184, 156, 0.22)", lineLight: "#3B634E", lineDark: "#93B89C" },
  clay: { label: "陶红", bgLight: "rgba(168, 78, 56, 0.16)", bgDark: "rgba(196, 108, 84, 0.24)", lineLight: "#A84E38", lineDark: "#D47D64" },
  slate: { label: "雾蓝", bgLight: "rgba(74, 104, 128, 0.16)", bgDark: "rgba(136, 170, 198, 0.22)", lineLight: "#4A6880", lineDark: "#8FAFC9" },
  rose: { label: "旧玫", bgLight: "rgba(148, 86, 100, 0.16)", bgDark: "rgba(196, 130, 144, 0.22)", lineLight: "#945664", lineDark: "#CC8C9A" },
  ink: { label: "墨灰", bgLight: "rgba(50, 58, 54, 0.14)", bgDark: "rgba(210, 210, 200, 0.18)", lineLight: "#3D4A44", lineDark: "#C7C3B8" },
};

export const FONT_FAMILY_OPTIONS: Array<{ key: string; label: string; css: string }> = [
  { key: "serif", label: "列车衬线", css: 'var(--ui-serif, "Noto Serif SC", "Songti SC", "STSong", Georgia, serif)' },
  { key: "sans", label: "清晰无衬线", css: '"AevoraUISans", "Noto Sans SC", "PingFang SC", system-ui, sans-serif' },
  { key: "kaiti", label: "楷书韵味", css: '"LXGW WenKai", "Kaiti SC", "STKaiti", "KaiTi", serif' },
];

export const STATUS_LABELS: Record<string, string> = {
  want_to_read: "想读",
  reading: "在读",
  paused: "搁置",
  finished: "已读完",
};
