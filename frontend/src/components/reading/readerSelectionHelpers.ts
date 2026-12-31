import type { ReadingHighlightStyle } from "../../api/reading";

const LAST_PEN_STORAGE_KEY = "aevora_reading_last_pen";
const VALID_STYLES = new Set<ReadingHighlightStyle>(["highlight", "underline", "wavy"]);

export interface SaveFeedbackState {
  message: string;
  undoHighlightId: string | null;
}

export function findParaElement(node: Node | null): HTMLElement | null {
  let cur: Node | null = node;
  while (cur) {
    if (cur instanceof HTMLElement && cur.dataset.paraIndex !== undefined) return cur;
    cur = cur.parentNode;
  }
  return null;
}

/** Only remembers line style; highlight color lives exclusively in ReadingPreferences.user_highlight_color. */
export function loadLastPenStyle(): ReadingHighlightStyle {
  try {
    const raw = window.localStorage.getItem(LAST_PEN_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as { style?: string };
      if (VALID_STYLES.has(parsed.style as ReadingHighlightStyle)) {
        return parsed.style as ReadingHighlightStyle;
      }
    }
  } catch {
    /* ignore storage errors */
  }
  return "highlight";
}

export function saveLastPenStyle(style: ReadingHighlightStyle): void {
  try {
    window.localStorage.setItem(LAST_PEN_STORAGE_KEY, JSON.stringify({ style }));
  } catch {
    /* ignore storage errors */
  }
}

export function buildSaveFeedbackMessage(hasNote: boolean, isExcerpt: boolean): string {
  if (hasNote && isExcerpt) return "✓ 批注已保存并收入摘抄本";
  if (hasNote) return "✓ 批注已保存";
  if (isExcerpt) return "✓ 已收入摘抄本";
  return "✓ 已划线";
}
