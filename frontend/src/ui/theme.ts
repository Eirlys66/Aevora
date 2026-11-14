/** Explicit application preference, independent of the illustrated cover artwork. */
export type AevoraTheme = "light" | "dark";
export const THEME_STORAGE_KEY = "aevora_theme";
const THEME_EVENT = "aevora:theme";

function validTheme(value: string | null): AevoraTheme {
  return value === "dark" ? "dark" : "light";
}

export function getTheme(): AevoraTheme {
  return validTheme(document.documentElement.getAttribute("data-aevora-theme"));
}

function applyTheme(theme: AevoraTheme) {
  if (getTheme() === theme && document.documentElement.hasAttribute("data-aevora-theme")) return;
  document.documentElement.setAttribute("data-aevora-theme", theme);
  window.dispatchEvent(new Event(THEME_EVENT));
}

export function subscribeTheme(listener: () => void): () => void {
  window.addEventListener(THEME_EVENT, listener);
  return () => window.removeEventListener(THEME_EVENT, listener);
}

export function setTheme(theme: AevoraTheme): void {
  applyTheme(validTheme(theme));
  try { localStorage.setItem(THEME_STORAGE_KEY, validTheme(theme)); }
  catch { /* The current tab still works when browser storage is unavailable. */ }
}

export function initializeTheme(): () => void {
  try { applyTheme(validTheme(localStorage.getItem(THEME_STORAGE_KEY))); }
  catch { applyTheme("light"); }
  const sync = (event: StorageEvent) => {
    try { if (event.storageArea !== localStorage) return; }
    catch { return; }
    if (event.key === THEME_STORAGE_KEY || event.key === null) {
      // A storage-clear event is also a return to the default light theme.
      applyTheme(validTheme(event.newValue));
    }
  };
  window.addEventListener("storage", sync);
  return () => window.removeEventListener("storage", sync);
}
