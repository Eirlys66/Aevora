import { useSyncExternalStore } from "react";

export type ChatPreferences = {
  fontSize: "small" | "standard" | "large";
  lineHeight: "normal" | "relaxed";
  spacing: "compact" | "comfortable";
  background: number;
  reducedMotion: boolean;
  processDetail: "compact" | "detailed";
  autoCollapse: boolean;
  sendMode: "enter" | "modified";
  preserveDraft: boolean;
};
const KEY = "aevora_chat_preferences";
const EVENT = "aevora:chat-preferences";
const defaults: ChatPreferences = {
  fontSize: "standard", lineHeight: "relaxed", spacing: "comfortable", background: 70,
  reducedMotion: false, processDetail: "compact", autoCollapse: true, sendMode: "enter", preserveDraft: true,
};
let cachedRaw: string | null | undefined;
let cached: ChatPreferences = defaults;

function read(): ChatPreferences {
  let raw: string | null;
  try { raw = localStorage.getItem(KEY); } catch { return cached; }
  if (raw === cachedRaw) return cached;
  cachedRaw = raw;
  let value: Partial<ChatPreferences> = {};
  try { value = raw ? JSON.parse(raw) ?? {} : {}; } catch { /* Use defaults for corrupt storage. */ }
  cached = {
    fontSize: ["small", "standard", "large"].includes(value.fontSize ?? "") ? value.fontSize! : defaults.fontSize,
    lineHeight: value.lineHeight === "normal" ? "normal" : "relaxed",
    spacing: value.spacing === "compact" ? "compact" : "comfortable",
    background: typeof value.background === "number" && Number.isFinite(value.background) ? Math.max(0, Math.min(100, value.background)) : 70,
    reducedMotion: value.reducedMotion === true,
    processDetail: value.processDetail === "detailed" ? "detailed" : "compact",
    autoCollapse: value.autoCollapse !== false,
    sendMode: value.sendMode === "modified" ? "modified" : "enter",
    preserveDraft: value.preserveDraft !== false,
  };
  return cached;
}
function subscribe(listener: () => void) {
  const sync = (event: StorageEvent) => { if (event.key === KEY || event.key === null) listener(); };
  window.addEventListener(EVENT, listener); window.addEventListener("storage", sync);
  return () => { window.removeEventListener(EVENT, listener); window.removeEventListener("storage", sync); };
}
export function updateChatPreferences(patch: Partial<ChatPreferences>) {
  cached = { ...read(), ...patch };
  try { const raw = JSON.stringify(cached); localStorage.setItem(KEY, raw); cachedRaw = raw; }
  catch { /* Keep the preference in this tab when storage is unavailable. */ }
  window.dispatchEvent(new Event(EVENT));
}
export function useChatPreferences() {
  return [useSyncExternalStore(subscribe, read), updateChatPreferences] as const;
}

const draftKey = (id: string) => `aevora_chat_draft:${id}`;
export function readChatDraft(id: string): string {
  try { return sessionStorage.getItem(draftKey(id)) ?? ""; } catch { return ""; }
}
export function saveChatDraft(id: string, content: string) {
  if (!id) return;
  try {
    if (content) sessionStorage.setItem(draftKey(id), content);
    else sessionStorage.removeItem(draftKey(id));
  } catch { /* Storage is optional; do not block composing. */ }
}
