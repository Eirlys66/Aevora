import { createStreamPublisher } from "./ui/chatStreamPublisher";
import * as api from "./api";
export const terminal = (state: api.ChatStreamState) => ["completed", "failed", "interrupted"].includes(state.state);
/** 连续失败多少次后停止自动恢复。按 0.5/1/2/4/5s 退避算，约 27 秒。 */
export const RECONNECT_LIMIT = 8;
export function applyEvent(state: api.ChatStreamState, event: api.ChatStreamEvent): api.ChatStreamState {
  if (event.attempt_id !== state.attempt_id || event.turn_id !== state.turn_id) throw new Error("聊天尝试已变化");
  if (event.seq <= state.seq) return state;
  if (event.seq !== state.seq + 1) throw new Error("流事件存在缺口");
  const next = { ...state, seq: event.seq, segments: state.segments.map((s) => ({ ...s })), tools: [...state.tools] };
  const changed = event.payload.display_items as api.ChatDisplayItem[] | undefined;
  if (changed?.length) {
    const prior = state.presentation ?? {items:[],has_more:false,next_after:0};
    const items = new Map(prior.items.map(i=>[i.id,i]));
    let contiguous = prior.items[prior.items.length-1]?.ordinal ?? 0;
    let gap = prior.has_more;
    for(const item of changed) {
      if(items.has(item.id) || item.ordinal<=contiguous+1) { items.set(item.id,item);contiguous=Math.max(contiguous,item.ordinal); }
      else gap=true;
    }
    next.presentation={items:[...items.values()].sort((a,b)=>a.ordinal-b.ordinal),has_more:gap,next_after:contiguous};
  }
  if (event.type === "model_start") {
    next.state = "generating";
    next.segments = [...next.segments, { model_request_id: event.model_request_id!, text: "", phase: "generating" }].slice(-12);
  } else if (event.type === "text_delta") {
    const segment = next.segments.find((s) => s.model_request_id === event.model_request_id);
    if (!segment) throw new Error("缺少输出段");
    segment.text += String(event.payload.text ?? "");
  } else if (event.type === "model_end") {
    const segment = event.payload.segment as unknown as api.ChatSegment;
    next.segments = next.segments.map((s) => s.model_request_id === segment.model_request_id ? segment : s);
  } else if (event.type === "tool_status") {
    const tool = event.payload as unknown as api.ChatTool;
    next.tools = [...next.tools.filter((t) => t.call_id !== tool.call_id), tool].slice(-20);
    if (tool.status === "running") next.state = "tool_running";
  } else if (event.type === "state") next.state = String(event.payload.state);
  else if (event.type === "compatibility") next.display_mode = "buffered";
  else if (event.type === "completed") { next.stop_reason = event.payload.stop_reason as string | null; next.state = "completed"; next.assistant_message_id = String(event.payload.assistant_message_id); }
  else if (event.type === "failed") { next.state = "failed"; next.error = event.payload as unknown as api.ChatStreamState["error"]; }
  return next;
}
export function throwIfFailed(state: api.ChatStreamState) {
  if (state.state === "completed") return;
  const error = state.error ?? { code: "chat_interrupted", message: "回复已中断；草稿与工具记录保留", detail: {} };
  if (error.code === "distillation_required") throw new api.DistillationRequired(error.message, error.detail);
  throw new api.ApiError(502, error.code, error.message, error.detail);
}
export async function follow(state: api.ChatStreamState, signal: AbortSignal,
  update: (state: api.ChatStreamState, reconnecting: boolean) => void): Promise<api.ChatStreamState> {
  let current = state; let delay = 500; let failures = 0;
  // 重连没有上限时，服务端持续 5xx 或返回坏帧会让 busy 永远是 true、
  // 输入框一直禁用，用户只能靠切会话逃出来。累计失败到阈值就抛错，
  // 由调用方显示"状态未知"并放开输入。
  const countFailure = (error: unknown) => {
    if (signal.aborted) return;
    if (error instanceof api.ApiError && [401, 403, 404].includes(error.status)) throw error;
    failures += 1;
    if (failures >= RECONNECT_LIMIT) {
      throw new api.ApiError(503, "chat_stream_unreachable",
        "连接连续中断多次，已停止自动恢复；请刷新页面确认这条回复是否已完成", { attempts: failures });
    }
  };
  const publisher = createStreamPublisher(signal, update);
  const publish = publisher.publish;
  try {
    while (!signal.aborted) {
      publish(current, false);
      if (terminal(current)) return current;
      try {
        await api.streamDailyTurn(current, signal,
          (event) => { current = applyEvent(current, event); publish(current, false, event.type === "text_delta"); },
          (snapshot) => { current = snapshot; publish(current, false); });
        current = await api.getDailyTurnStatus(current.conversation_id, current.turn_id);
        failures = 0;
        if (terminal(current)) { publish(current, false); return current; }
      } catch (error) {
        if (signal.aborted) break;
        countFailure(error);
      }
      publish(current, true);
      await new Promise<void>((resolve) => {
        const finish = () => { window.clearTimeout(timer); signal.removeEventListener("abort", finish); resolve(); };
        const timer = window.setTimeout(finish, delay); signal.addEventListener("abort", finish, { once: true });
      });
      if (signal.aborted) break;
      try { current = await api.getDailyTurnStatus(current.conversation_id, current.turn_id); failures = 0; }
      catch (error) { if (signal.aborted) break; countFailure(error); }
      delay = Math.min(delay * 2, 5000);
    }
    throw new DOMException("订阅已结束", "AbortError");
  } finally { publisher.dispose(); }
}
