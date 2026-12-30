import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { listDailyMessagePage, type DailyMessage, type DailyMessagePage } from "../api";

/** 保留未变化消息的对象身份，避免空闲刷新重新解析整段 Markdown。 */
function merge(old: DailyMessage[], incoming: DailyMessage[], prepend = false) {
  const existing = new Map(old.map(message => [message.id, message]));
  const fresh = incoming.map(message => {
    const prior = existing.get(message.id);
    return prior && JSON.stringify(prior) === JSON.stringify(message) ? prior : message;
  });
  // 页内顺序由服务器保证；重叠条目只替换原位置。
  const replacements = new Map(fresh.map(message => [message.id, message]));
  const updated = old.map(message => replacements.get(message.id) ?? message);
  const added = fresh.filter(message => !existing.has(message.id));
  const result = prepend ? [...added, ...updated] : [...updated, ...added];
  if (!old.length) return fresh;
  return result.length === old.length && result.every((message, i) => message === old[i]) ? old : result;
}

function empty(id: string) {
  return { id, messages: [] as DailyMessage[], hasOlder: false, hasNewer: false,
    ready: false, loading: false, version: 0, request: 0 };
}

export function useDailyHistory(conversationId: string) {
  const scope = useRef(empty(conversationId));
  const [, render] = useState(0);
  const publish = useCallback(() => render(value => value + 1), []);
  useLayoutEffect(() => {
    scope.current = empty(conversationId);
    publish();
    return () => { scope.current = empty(""); };
  }, [conversationId, publish]);

  const replace = (state: ReturnType<typeof empty>, page: DailyMessagePage) => {
    state.messages = page.messages;
    state.hasOlder = !!page.has_older;
    state.hasNewer = !!page.has_newer;
    state.ready = true;
  };

  const refresh = useCallback((id: string): Promise<void> => {
    const state = scope.current;
    if (state.id !== id || state.loading || state.hasNewer) return Promise.resolve();
    const version = state.version;
    const request = ++state.request;
    const valid = () => scope.current === state && state.version === version && state.request === request;
    return (async () => {
      const page = await listDailyMessagePage(id);
      if (!valid()) return;
      // 相同尾页不触发列表重绘。完整比较保留同 ID 编辑、邀请状态及附件变化。
      if (state.ready && !page.has_newer && page.messages.length &&
          (page.has_older ? state.hasOlder || state.messages.length > page.messages.length
            : page.has_older === false && !state.hasOlder && state.messages.length === page.messages.length) &&
          JSON.stringify(state.messages.slice(-page.messages.length)) === JSON.stringify(page.messages)) return;
      if (!state.ready || !state.messages.length) replace(state, page);
      else {
        // 超过一页的新消息仍逐页接齐，不能在新旧窗口之间留下缺口。
        let edge = state.messages[state.messages.length - 1]?.id;
        const latest = page.messages[page.messages.length - 1]?.id;
        const overlap = page.messages.some(message => state.messages.some(old => old.id === message.id));
        if (edge && latest && !overlap) {
          let more = true;
          while (more && valid()) {
            const next = await listDailyMessagePage(id, { after: edge });
            if (!valid()) return;
            const last = next.messages[next.messages.length - 1]?.id;
            state.messages = merge(state.messages, next.messages);
            more = !!next.has_newer && !!last && last !== edge;
            if (last) edge = last;
          }
        }
        // A latest-page refresh is authoritative for the overlapping tail, including removals.
        if (!page.has_older && !page.has_newer && page.has_older === false) {
          state.messages = page.messages;
          state.hasOlder = false;
        } else {
          const first = page.messages[0];
          const start = first && state.messages.findIndex(m=>m.id===first.id);
          if (overlap && start >= 0) {
            const ids = new Set(page.messages.map(m=>m.id));
            state.messages = state.messages.filter((m,i)=>i<start || ids.has(m.id));
          }
          state.messages = merge(state.messages, page.messages);
        }
        if (!state.messages.length) state.hasOlder = !!page.has_older;
      }
      publish();
    })();
  }, [publish]);

  const load = useCallback(async (direction: "older" | "newer" | "latest" | "around", target?: string) => {
    const state = scope.current;
    if (!state.id || (state.loading && (direction === "older" || direction === "newer"))) return;
    state.loading = true;
    const version = ++state.version;
    publish();
    try {
      const cursor = direction === "older" ? { before: state.messages[0]?.id }
        : direction === "newer" ? { after: state.messages[state.messages.length - 1]?.id }
        : direction === "around" ? { around: target } : {};
      const page = await listDailyMessagePage(state.id, cursor);
      if (scope.current !== state || state.version !== version) return;
      if (direction === "latest" || direction === "around") replace(state, page);
      else {
        state.messages = merge(state.messages, page.messages, direction === "older");
        if (direction === "older") state.hasOlder = !!page.has_older;
        else state.hasNewer = !!page.has_newer;
      }
    } finally {
      if (scope.current === state && state.version === version) { state.loading = false; publish(); }
    }
  }, [publish]);

  const setMessages = useCallback((messages: DailyMessage[]) => {
    const state = scope.current;
    ++state.version;
    state.messages = messages;
    state.ready = false;
    state.hasOlder = state.hasNewer = false;
    publish();
  }, [publish]);

  const remove = useCallback((id:string) => {
    const state = scope.current;
    ++state.version;
    state.loading = false;
    const removed = state.messages.find(m=>m.id===id);
    state.messages = state.messages.filter(m=>m.id!==id).map(m =>
      m.quote && !m.quote.unavailable && m.quote.id===id ? {...m,quote:{unavailable:true as const}} :
      m.turn_id===removed?.turn_id ? {...m,turn_version:undefined,presentation_attempts:[],tool_call_count:0} : m);
    publish();
  },[publish]);
  const visible = scope.current.id === conversationId ? scope.current : empty(conversationId);
  return { ...visible, refresh, load, setMessages, remove };
}
