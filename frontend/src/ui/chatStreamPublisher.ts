import type { ChatStreamState } from "../api";

/** 协议状态逐事件推进，只有文字的 React 发布最多每 50ms 一次。 */
export function createStreamPublisher(signal: AbortSignal,
  update: (state: ChatStreamState, reconnecting: boolean) => void) {
  let timer: number | undefined;
  let pending: ChatStreamState | null = null;
  const cancel = () => {
    if (timer !== undefined) window.clearTimeout(timer);
    timer = undefined;
    pending = null;
  };
  const flush = () => {
    const state = pending;
    cancel();
    if (state && !signal.aborted) update(state, false);
  };
  signal.addEventListener("abort", cancel, { once: true });
  return {
    publish(state: ChatStreamState, reconnecting: boolean, textOnly = false) {
      if (signal.aborted) return;
      if (textOnly) {
        pending = state;
        if (timer === undefined) timer = window.setTimeout(flush, 50);
      } else {
        cancel();
        update(state, reconnecting);
      }
    },
    dispose() {
      flush();
      signal.removeEventListener("abort", cancel);
    },
  };
}
