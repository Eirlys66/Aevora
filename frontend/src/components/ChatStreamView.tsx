import type { ChatStreamState } from "../api";
import { useEffect, useState, type ReactNode } from "react";
import MarkdownMessage from "./MarkdownMessage";
import {ChatTimeline, ToolAttention} from "./ChatPresentation";
const labels: Record<string, string> = {
  preparing: "正在准备上下文…", generating: "正在回复…", tool_running: "正在使用工具…",
  saving: "正在保存…", stopping: "正在停止，已发生的操作会保留…", completed: "已保存",
  failed: "回复中断，以下内容尚未作为正式回复保存", interrupted: "回复已中断，草稿保留",
};
const toolLabels: Record<string, string> = { running: "进行中", completed: "完成", failed: "失败",
  interrupted: "已中断", waiting_confirmation: "等待确认，本次未执行" };
export default function ChatStreamView({ state, reconnecting, avatar, detail = "compact", autoCollapse = true }: {
  state: ChatStreamState; reconnecting: boolean; avatar?: ReactNode; detail?: "compact" | "detailed"; autoCollapse?: boolean;
}) {
  const finished = ["completed", "failed", "interrupted"].includes(state.state);
  const [expanded, setExpanded] = useState(detail === "detailed");
  useEffect(() => { setExpanded(detail === "detailed"); }, [detail, state.turn_id]);
  useEffect(() => { if (finished && autoCollapse) setExpanded(false); }, [finished, autoCollapse]);
  const processes = state.segments.filter((segment) => segment.phase === "process" && segment.text);
  const hasAnswer = state.segments.some((segment) => segment.phase !== "process" && segment.text);
  const presentationTools = state.presentation?.items.filter(item=>item.kind==='tool') ?? [];
  const attentionTools = [
    ...presentationTools.map(item=>({name:item.tool_name||'工具调用',status:item.status})),
    ...state.tools.filter(tool=>!presentationTools.some(item=>item.call_id===tool.call_id)),
  ];
  const drawing = state.state === "tool_running" &&
    attentionTools.some(tool => tool.name === "generate_and_send_image" && tool.status === "running");
  return <article className="daily-message assistant daily-stream" aria-label="当前回复">
    <div className="daily-avatar">{avatar ?? "✦"}</div><div className="daily-message-body">
      <div className="daily-muted chat-stream-status" role="status">{reconnecting ? "连接中断，正在恢复…" : drawing ? "正在生成图片…" : state.state === "completed" && state.stop_reason ? (state.stop_reason === "approval" ? "等待确认，暂停说明已保存" : "已停止，暂停说明已保存") : state.state === "generating" && state.display_mode === "buffered" ? "正在生成（兼容模式，完成后显示）…" : state.state === "generating" && !hasAnswer ? "思考中…" : labels[state.state] ?? "处理中…"}</div>
      {state.error && <p role="alert">{state.error.message}</p>}
      <ToolAttention tools={attentionTools}/>
      {state.presentation && state.presentation.items.length>0 ? <ChatTimeline key={state.attempt_id} scope={{conversation:state.conversation_id,turn:state.turn_id,attempt:state.attempt_id}} page={state.presentation} finished={finished} detail={detail} autoCollapse={autoCollapse}/> : <>
      {(processes.length > 0 || state.tools.length > 0) && <details className="chat-stream-process" open={expanded} onToggle={(event) => setExpanded(event.currentTarget.open)}>
        <summary>过程与工具 · {state.tools.length} 项{state.tools.length > 0 && <span> · {state.tools.slice(-2).map((tool) => `${tool.name} ${toolLabels[tool.status] ?? tool.status}`).join("、")}</span>}</summary>
        {processes.map((segment) => <div key={segment.model_request_id}><small>过程说明</small><MarkdownMessage content={segment.text} streaming={!finished} /></div>)}
        {state.tools.length > 0 && <ul className="daily-stream-tools">{state.tools.map((tool) =>
          <li key={tool.call_id}>{tool.name} · {toolLabels[tool.status] ?? tool.status}</li>)}</ul>}
      </details>}
      {state.state === "completed" && state.stop_reason && <small>以下是停止前的临时草稿，未作为正式回复保存。</small>}
      {state.segments.filter((s) => s.phase !== "process" && s.text).map((segment) =>
        <MarkdownMessage key={segment.model_request_id} content={segment.text} streaming={!finished} />)}
      </>}
      {!state.retained ? <small>临时流记录已超过保留期；正式消息不受影响。</small>
        : (["failed", "interrupted"].includes(state.state) || state.stop_reason) && <small>已保存的过程可在本轮记录中查看；未完成内容不会作为正式回答。</small>}
    </div>
  </article>;
}
